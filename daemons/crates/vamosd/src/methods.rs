//! All `vamosd` JSON-RPC 2.0 agent methods, network/stack/command/file helpers, and `live_snapshot()`.

use std::collections::{HashMap, HashSet, VecDeque};
use std::fs;
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use base64::engine::general_purpose::STANDARD as B64_STD;
use base64::Engine;
use serde_json::{json, Map, Value};
use subtle::ConstantTimeEq;
use vamos_ipc::clock::monotonic_ms;

use crate::auth::{
    app_permissions, authorize_app, forget_app, load_authorized_apps, pairing_url,
    set_app_permissions, Permissions,
};
use crate::pqc::{random_hex, RootIdentity};
use crate::program::{ProgramBridge, RpcError};
use crate::settings::{
    get_device_name, get_setting, put_setting, remove_setting, service_host, sync_device_hostname,
    LIVE_SETTINGS, READABLE_SETTINGS, WRITABLE_SETTINGS,
};

pub const READ_METHODS: &[&str] = &["echo", "getCapabilities", "getSettings", "getNetworkState"];
pub const BLOCKING_METHODS: &[&str] = &[
    "installStack", "getStackBranches", "uninstallStack", "connectNetwork", "setGithubUsername",
    "factoryReset", "getNetworkState", "execCommand", "startCommand", "pollCommand", "stopCommand",
    "listFiles", "readFile", "writeFile", "editFile", "searchFiles",
];
const ALL_AGENT_METHODS: &[&str] = &[
    "connectNetwork", "disconnectNetwork", "echo", "editFile", "execCommand", "factoryReset",
    "forgetNetwork", "getAuthorizedPeers", "getCapabilities", "getNetworkState", "getPairingUrl",
    "getSettings", "getStackBranches", "getTimeChallenge", "installStack", "listFiles",
    "pollCommand", "readFile", "removeAuthorizedPeer", "searchFiles", "setAuthorizedPeer",
    "setDeviceName", "setGithubUsername", "setNetworkMetered", "setSettings", "startCommand",
    "stopCommand", "syncTime", "uninstallStack", "writeFile",
];
const SSH_KEY_TYPES: &[&str] = &[
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
    "ssh-rsa",
    "ssh-mldsa44-ed25519",
];

fn wall_s() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn mono_s() -> f64 {
    monotonic_ms() / 1000.0
}

fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

struct BgCmd {
    owner: String,
    child: Child,
    started: Instant,
    stdout: Arc<Mutex<(VecDeque<Vec<u8>>, usize, bool)>>,
    stderr: Arc<Mutex<(VecDeque<Vec<u8>>, usize, bool)>>,
}

pub struct AgentContext {
    pub identity: Arc<RootIdentity>,
    pub program: Arc<ProgramBridge>,
    boot_id: String,
    clock_challenges: Mutex<HashMap<String, (String, f64)>>,
    net_op: Arc<Mutex<Value>>,
    stack_install: Arc<Mutex<Value>>,
    bg_cmds: Mutex<HashMap<String, BgCmd>>,
    on_wake_relay: Mutex<Option<Arc<dyn Fn() + Send + Sync>>>,
    on_wake_ble: Mutex<Option<Arc<dyn Fn() + Send + Sync>>>,
    on_close_peer: Mutex<Option<Arc<dyn Fn(&str) + Send + Sync>>>,
}

impl AgentContext {
    pub fn new(identity: Arc<RootIdentity>, program: Arc<ProgramBridge>) -> Self {
        let boot_id = fs::read_to_string("/proc/sys/kernel/random/boot_id")
            .unwrap_or_default()
            .trim()
            .to_string();
        Self {
            identity,
            program,
            boot_id,
            clock_challenges: Mutex::new(HashMap::new()),
            net_op: Arc::new(Mutex::new(json!({
                "action": "", "ssid": "", "state": "idle", "error": "", "updatedAt": 0.0
            }))),
            stack_install: Arc::new(Mutex::new(json!({ "state": "idle" }))),
            bg_cmds: Mutex::new(HashMap::new()),
            on_wake_relay: Mutex::new(None),
            on_wake_ble: Mutex::new(None),
            on_close_peer: Mutex::new(None),
        }
    }

    pub fn set_callbacks(
        &self,
        wake_relay: Arc<dyn Fn() + Send + Sync>,
        wake_ble: Arc<dyn Fn() + Send + Sync>,
        close_peer: Arc<dyn Fn(&str) + Send + Sync>,
    ) {
        *self.on_wake_relay.lock().unwrap() = Some(wake_relay);
        *self.on_wake_ble.lock().unwrap() = Some(wake_ble);
        *self.on_close_peer.lock().unwrap() = Some(close_peer);
    }

    pub fn wake_relay(&self) {
        if let Some(cb) = self.on_wake_relay.lock().unwrap().clone() {
            cb();
        }
    }

    pub fn wake_ble(&self) {
        if let Some(cb) = self.on_wake_ble.lock().unwrap().clone() {
            cb();
        }
    }

    fn close_peer(&self, pk: &str) {
        self.close_owner_commands(pk);
        if let Some(cb) = self.on_close_peer.lock().unwrap().clone() {
            cb(pk);
        }
    }

    pub fn close_owner_commands(&self, owner: &str) {
        let mut g = self.bg_cmds.lock().unwrap();
        let keys: Vec<String> = g
            .iter()
            .filter(|(_, c)| c.owner == owner)
            .map(|(k, _)| k.clone())
            .collect();
        for k in keys {
            if let Some(mut c) = g.remove(&k) {
                let _ = c.child.kill();
                let _ = c.child.wait();
            }
        }
    }

    pub fn close_all_commands(&self) {
        let mut g = self.bg_cmds.lock().unwrap();
        for (_, mut c) in g.drain() {
            let _ = c.child.kill();
            let _ = c.child.wait();
        }
    }

    pub fn reap_commands(&self) {
        let busy = self.program.busy().is_some();
        let mut g = self.bg_cmds.lock().unwrap();
        let expired: Vec<String> = g
            .iter_mut()
            .filter_map(|(k, c)| {
                let running = c.child.try_wait().ok().flatten().is_none();
                if (busy && running)
                    || c.started.elapsed() > Duration::from_secs(30 * 60)
                    || !app_permissions(&c.owner).is_some_and(|p| p.write)
                {
                    Some(k.clone())
                } else {
                    None
                }
            })
            .collect();
        for k in expired {
            if let Some(mut c) = g.remove(&k) {
                let _ = c.child.kill();
                let _ = c.child.wait();
            }
        }
    }

    pub fn os_version(&self) -> String {
        fs::read_to_string("/VERSION").unwrap_or_default().trim().to_string()
    }

    pub fn os_update_state(&self) -> Value {
        let Ok(raw) = fs::read_to_string("/data/vamos/update/state.json") else {
            return Value::Null;
        };
        let Ok(v) = serde_json::from_str::<Value>(&raw) else {
            return Value::Null;
        };
        let Some(state) = v.get("state").and_then(Value::as_str) else {
            return Value::Null;
        };
        json!({
            "state": state,
            "phase": v.get("phase").and_then(Value::as_str),
            "progress": v.get("progress").filter(|p| p.is_number()),
            "version": v.get("version").and_then(Value::as_str),
            "error": v.get("error").and_then(Value::as_str).map(|s| {
                if s.len() > 4096 { &s[s.len() - 4096..] } else { s }
            }),
        })
    }

    pub fn stack_info(&self, role: Option<&str>, include_methods: bool) -> Value {
        let inst = installed_stack();
        let prog = self.program.info(role);
        if inst.is_none() && prog.is_none() {
            return Value::Null;
        }
        let mut out = inst
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        if let Some((name, ver, methods)) = prog {
            out.insert("name".into(), json!(name));
            out.insert("version".into(), json!(ver));
            if include_methods {
                out.insert("methods".into(), json!(methods));
            }
        } else {
            out.insert("name".into(), Value::Null);
            out.insert("version".into(), Value::Null);
            if include_methods {
                out.insert("methods".into(), json!([]));
            }
        }
        Value::Object(out)
    }

    pub fn live_snapshot(&self) -> Value {
        let mut out = self.program.merged_state();
        out.insert("bootId".into(), json!(self.boot_id));
        out.insert("ts".into(), json!(wall_s()));
        out.insert("sampledAt".into(), json!(mono_s()));
        out.insert("deviceName".into(), json!(get_device_name()));
        out.insert("os".into(), json!({ "version": self.os_version() }));
        out.insert("osUpdate".into(), self.os_update_state());
        let mut settings_map = Map::new();
        for &k in LIVE_SETTINGS {
            settings_map.insert(k.into(), get_setting(k, true));
        }
        out.insert("settings".into(), Value::Object(settings_map));
        out.insert("stack".into(), self.stack_info(None, false));
        out.insert("stackInstall".into(), self.stack_install.lock().unwrap().clone());
        out.insert("busy".into(), self.program.busy().map(Value::String).unwrap_or(Value::Null));
        Value::Object(out)
    }

    /// Route one JSON-RPC 2.0 request from an authenticated peer.
    pub fn route(&self, sender: &str, transport: &str, body: &Value) -> Value {
        let req_id = body.get("id").cloned().unwrap_or(Value::Null);
        let Some(method) = body.get("method").and_then(Value::as_str) else {
            return json!({ "jsonrpc": "2.0", "id": req_id, "error": { "code": -32600, "message": "Invalid request" } });
        };
        let Some(perms) = app_permissions(sender) else {
            return json!({ "jsonrpc": "2.0", "id": req_id, "error": { "code": -32002, "message": "App is not authorized" } });
        };
        if !perms.read {
            return json!({ "jsonrpc": "2.0", "id": req_id, "error": { "code": -32002, "message": "App is not authorized" } });
        }
        let role = if perms.write { "write" } else { "read" };

        if !ALL_AGENT_METHODS.contains(&method) {
            if self.program.provides(method) {
                let params = body.get("params").cloned().unwrap_or_else(|| json!({}));
                if !params.is_object() {
                    return json!({ "jsonrpc": "2.0", "id": req_id, "error": { "code": -32602, "message": "Invalid params" } });
                }
                return match self.program.call(sender, role, transport, method, params) {
                    Ok(res) => json!({ "jsonrpc": "2.0", "id": req_id, "result": res }),
                    Err(e) => json!({ "jsonrpc": "2.0", "id": req_id, "error": e.to_value() }),
                };
            }
            return json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": { "code": -32601, "message": "Method not available: no program provides it" }
            });
        }

        if !perms.write && !READ_METHODS.contains(&method) {
            return json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": { "code": -32005, "message": "This app's permissions do not allow this method" }
            });
        }

        let params = body.get("params").cloned().unwrap_or_else(|| json!({}));
        let res = self.dispatch_agent_method(sender, perms, method, &params);
        match res {
            Ok(v) => json!({ "jsonrpc": "2.0", "id": req_id, "result": v }),
            Err(e) => json!({ "jsonrpc": "2.0", "id": req_id, "error": e.to_value() }),
        }
    }

    fn dispatch_agent_method(
        &self,
        sender: &str,
        perms: Permissions,
        method: &str,
        params: &Value,
    ) -> Result<Value, RpcError> {
        let p = params.as_object();
        let req_str = |k: &str| -> Result<&str, RpcError> {
            p.and_then(|m| m.get(k))
                .and_then(Value::as_str)
                .ok_or_else(|| RpcError::new(-32602, format!("Missing or invalid {k}")))
        };

        match method {
            "echo" => Ok(p.and_then(|m| m.get("message")).cloned().unwrap_or(Value::Null)),
            "getCapabilities" => {
                let role = if perms.write { "write" } else { "read" };
                let mut os_methods: Vec<&str> = ALL_AGENT_METHODS
                    .iter()
                    .copied()
                    .filter(|m| perms.write || READ_METHODS.contains(m))
                    .collect();
                os_methods.sort();
                Ok(json!({
                    "permissions": perms.to_value(),
                    "os": { "version": self.os_version(), "methods": os_methods },
                    "stack": self.stack_info(Some(role), true),
                }))
            }
            "setDeviceName" => {
                let name = req_str("name")?.trim();
                if name.is_empty() || name.len() > 40 || name.chars().any(|c| c.is_control()) {
                    return Err(RpcError::new(-32000, "device name must be 1-40 printable characters"));
                }
                put_setting("DeviceName", &json!(name)).map_err(|e| RpcError::new(-32000, e))?;
                sync_device_hostname(name);
                self.wake_ble();
                Ok(json!({ "name": name }))
            }
            "getSettings" => {
                let names: Vec<&str> = match p.and_then(|m| m.get("names")) {
                    None | Some(Value::Null) => READABLE_SETTINGS.to_vec(),
                    Some(Value::Array(arr)) => {
                        let mut v = Vec::new();
                        for item in arr {
                            let s = item.as_str().ok_or_else(|| RpcError::new(-32602, "Invalid setting name"))?;
                            if !READABLE_SETTINGS.contains(&s) {
                                return Err(RpcError::new(-32602, format!("Unknown setting: {s}")));
                            }
                            v.push(s);
                        }
                        v
                    }
                    _ => return Err(RpcError::new(-32602, "names must be an array")),
                };
                let mut out = Map::new();
                for k in names {
                    out.insert(k.into(), get_setting(k, true));
                }
                Ok(Value::Object(out))
            }
            "setSettings" => {
                let map = p
                    .and_then(|m| m.get("settings"))
                    .and_then(Value::as_object)
                    .ok_or_else(|| RpcError::new(-32602, "settings must be an object"))?;
                if map.is_empty() {
                    return Err(RpcError::new(-32000, "No settings given"));
                }
                for k in map.keys() {
                    if !WRITABLE_SETTINGS.contains(&k.as_str()) {
                        return Err(RpcError::new(-32602, format!("Unknown setting: {k}")));
                    }
                }
                self.program.require_idle()?;
                let mut normalized: Vec<(String, Option<Value>)> = Vec::new();
                for (k, v) in map {
                    if v.is_null() {
                        normalized.push((k.clone(), None));
                    } else if k == "ApiHost" {
                        let s = v.as_str().ok_or_else(|| RpcError::new(-32000, "ApiHost must be a str"))?;
                        let h = service_host(s, "https").map_err(|e| RpcError::new(-32000, e))?;
                        normalized.push((k.clone(), Some(Value::String(h))));
                    } else {
                        if !v.is_boolean() {
                            return Err(RpcError::new(-32000, format!("{k} must be a bool")));
                        }
                        normalized.push((k.clone(), Some(v.clone())));
                    }
                }
                let mut api_changed = false;
                for (k, v) in normalized {
                    if k == "ApiHost" {
                        api_changed = true;
                    }
                    match v {
                        None => remove_setting(&k),
                        Some(val) => put_setting(&k, &val).map_err(|e| RpcError::new(-32000, e))?,
                    }
                }
                if api_changed {
                    self.wake_relay();
                }
                let mut out = Map::new();
                for k in map.keys() {
                    out.insert(k.clone(), get_setting(k, true));
                }
                Ok(Value::Object(out))
            }
            "getAuthorizedPeers" => {
                let apps = load_authorized_apps(false).unwrap_or_default();
                let peers: Vec<Value> = apps.values().map(|a| a.to_public_value()).collect();
                Ok(json!({ "peers": peers }))
            }
            "removeAuthorizedPeer" => {
                let pk = req_str("publicKey")?;
                let removed = forget_app(pk).map_err(|e| RpcError::new(-32000, e))?;
                if removed {
                    self.close_peer(pk);
                    self.wake_relay();
                }
                Ok(json!({ "removed": removed }))
            }
            "setAuthorizedPeer" => {
                let pk = req_str("publicKey")?;
                let pval = p.and_then(|m| m.get("permissions")).ok_or_else(|| RpcError::new(-32602, "Missing permissions"))?;
                let new_perms = Permissions::from_value(pval).map_err(|e| RpcError::new(-32000, e))?;
                let spk = p.and_then(|m| m.get("storagePublicKey")).and_then(Value::as_str);
                let label = p.and_then(|m| m.get("label")).and_then(Value::as_str);
                let has_exp = p.is_some_and(|m| m.contains_key("expiresAt"));
                let exp_val = p.and_then(|m| m.get("expiresAt")).and_then(Value::as_i64);
                let rec = if spk.is_some() || label.is_some() {
                    let (Some(s), Some(l)) = (spk, label) else {
                        return Err(RpcError::new(-32000, "Adding a peer requires storagePublicKey and label"));
                    };
                    if new_perms.read {
                        self.program.require_idle()?;
                    }
                    authorize_app(pk, s, new_perms, Some(l.to_string()), exp_val)
                        .map_err(|e| RpcError::new(-32000, e))?
                } else {
                    self.program.require_idle()?;
                    set_app_permissions(pk, new_perms, if has_exp { Some(exp_val) } else { None })
                        .map_err(|e| RpcError::new(-32000, e))?
                };
                if !new_perms.write {
                    self.close_peer(pk);
                }
                self.wake_relay();
                Ok(rec.to_public_value())
            }
            "getPairingUrl" => {
                self.program.require_idle()?;
                let pval = p.and_then(|m| m.get("permissions")).ok_or_else(|| RpcError::new(-32602, "Missing permissions"))?;
                let new_perms = Permissions::from_value(pval).map_err(|e| RpcError::new(-32000, e))?;
                let exp = p.and_then(|m| m.get("expiresAt")).and_then(Value::as_i64);
                let url = pairing_url(&self.identity, new_perms, exp).map_err(|e| RpcError::new(-32000, e))?;
                self.wake_relay();
                Ok(Value::String(url))
            }
            "setGithubUsername" => {
                self.program.require_idle()?;
                let uname = req_str("username")?.trim();
                if uname.is_empty() {
                    remove_setting("GithubUsername");
                    remove_setting("GithubSshKeys");
                    self.wake_relay();
                    return Ok(json!({ "username": Value::Null }));
                }
                if uname.len() > 39 || !uname.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
                    return Err(RpcError::new(-32602, "Invalid GitHub username"));
                }
                let out = Command::new("curl")
                    .args(["-fsS", "--max-time", "15", "--max-filesize", "65536", &format!("https://github.com/{uname}.keys")])
                    .output()
                    .map_err(|e| RpcError::new(-32000, format!("Failed to fetch GitHub keys: {e}")))?;
                if !out.status.success() {
                    return Err(RpcError::new(-32000, format!("Failed to fetch keys for '{uname}'")));
                }
                let text = String::from_utf8(out.stdout).map_err(|_| RpcError::new(-32000, "Keys not valid UTF-8"))?;
                let validated = validate_ssh_keys(&text).map_err(|e| RpcError::new(-32000, e))?;
                self.program.require_idle()?;
                put_setting("GithubUsername", &json!(uname)).map_err(|e| RpcError::new(-32000, e))?;
                put_setting("GithubSshKeys", &json!(validated)).map_err(|e| RpcError::new(-32000, e))?;
                self.wake_relay();
                Ok(json!({ "username": uname }))
            }
            "getTimeChallenge" => {
                let now = mono_s();
                let mut g = self.clock_challenges.lock().unwrap();
                g.retain(|_, (_, ts)| now - *ts < 5.0);
                let token = random_hex(24);
                g.insert(sender.to_string(), (token.clone(), now));
                Ok(json!({ "challenge": token }))
            }
            "syncTime" => {
                let ch = req_str("challenge")?;
                let unix_ms = p
                    .and_then(|m| m.get("unixTimeMs"))
                    .and_then(Value::as_f64)
                    .filter(|v| v.is_finite() && *v >= 0.0)
                    .ok_or_else(|| RpcError::new(-32602, "Invalid time sample"))?
                    .round() as i64;
                {
                    let mut g = self.clock_challenges.lock().unwrap();
                    let Some((expected, ts)) = g.remove(sender) else {
                        return Err(RpcError::new(-32000, "Invalid clock challenge"));
                    };
                    if expected.as_bytes().ct_eq(ch.as_bytes()).unwrap_u8() != 1 {
                        return Err(RpcError::new(-32000, "Invalid clock challenge"));
                    }
                    let age = mono_s() - ts;
                    if !(0.0..=5.0).contains(&age) {
                        return Err(RpcError::new(-32000, "Clock challenge expired"));
                    }
                }
                let out = Command::new("sudo")
                    .args(["-n", "/usr/bin/vamos-clock", "sync", "--source", "app", "--unix-ms", &unix_ms.to_string()])
                    .output()
                    .map_err(|e| RpcError::new(-32000, format!("vamos-clock failed: {e}")))?;
                if !out.status.success() {
                    return Err(RpcError::new(-32000, String::from_utf8_lossy(&out.stderr).trim()));
                }
                serde_json::from_slice(&out.stdout).map_err(|e| RpcError::new(-32000, format!("{e}")))
            }
            "factoryReset" => {
                self.program.require_idle()?;
                if Path::new("/run/vamos-trial-boot").exists() {
                    return Err(RpcError::new(-32000, "Wait for the VamOS update to finish before resetting"));
                }
                let _ = Command::new("sudo").args(["-n", "-u", "vamos", "rm", "-f", "--", "/data/__system_reset__"]).status();
                let st = Command::new("sudo")
                    .args(["-n", "/usr/bin/touch", "/data/__system_reset__"])
                    .status()
                    .map_err(|e| RpcError::new(-32000, format!("{e}")))?;
                if !st.success() {
                    return Err(RpcError::new(-32000, "Cannot write the factory reset marker"));
                }
                let _ = Command::new("sync").status();
                let _ = Command::new("sudo").args(["-n", "/usr/local/sbin/reboot"]).spawn();
                Ok(Value::Null)
            }
            "getNetworkState" => {
                let scan = p.and_then(|m| m.get("scan")).and_then(Value::as_bool).unwrap_or(false);
                self.get_network_state(scan).map_err(|e| RpcError::new(-32000, e))
            }
            "connectNetwork" => {
                let ssid = req_str("ssid")?.to_string();
                let password = p.and_then(|m| m.get("password")).and_then(Value::as_str).unwrap_or("").to_string();
                let hidden = p.and_then(|m| m.get("hidden")).and_then(Value::as_bool).unwrap_or(false);
                self.connect_network(ssid, password, hidden).map_err(|e| RpcError::new(-32000, e))?;
                Ok(Value::Null)
            }
            "disconnectNetwork" => {
                let ssid = p.and_then(|m| m.get("ssid")).and_then(Value::as_str).unwrap_or("").to_string();
                self.disconnect_network(ssid).map_err(|e| RpcError::new(-32000, e))?;
                Ok(Value::Null)
            }
            "forgetNetwork" => {
                let ssid = req_str("ssid")?.to_string();
                self.forget_network(ssid).map_err(|e| RpcError::new(-32000, e))?;
                Ok(Value::Null)
            }
            "setNetworkMetered" => {
                let metered = req_str("metered")?;
                let nm_val = match metered {
                    "metered" => "yes",
                    "unmetered" => "no",
                    "default" => "unknown",
                    _ => return Err(RpcError::new(-32602, "Invalid metered value")),
                };
                let conn = active_wifi_connection().map_err(|e| RpcError::new(-32000, e))?;
                if conn.is_empty() {
                    return Err(RpcError::new(-32000, "No Wi-Fi network is connected"));
                }
                nmcli(&["connection", "modify", &conn, "connection.metered", nm_val], None)
                    .map_err(|e| RpcError::new(-32000, e))?;
                Ok(Value::Null)
            }
            "getStackBranches" => {
                let url = req_str("url")?;
                stack_branches(url).map_err(|e| RpcError::new(-32000, e))
            }
            "installStack" => {
                self.program.require_idle()?;
                let url = req_str("url")?;
                let branch = p.and_then(|m| m.get("branch")).and_then(Value::as_str);
                self.install_stack(url, branch).map_err(|e| RpcError::new(-32000, e))
            }
            "uninstallStack" => {
                self.program.require_idle()?;
                self.uninstall_stack().map_err(|e| RpcError::new(-32000, e))
            }
            "execCommand" => {
                self.program.require_idle()?;
                let cmd = req_str("command")?;
                let cwd = p.and_then(|m| m.get("cwd")).and_then(Value::as_str);
                let timeout_ms = p.and_then(|m| m.get("timeoutMs")).and_then(Value::as_u64);
                let max_bytes = p.and_then(|m| m.get("maxOutputBytes")).and_then(Value::as_u64);
                self.exec_command(cmd, cwd, timeout_ms, max_bytes)
            }
            "startCommand" => {
                self.program.require_idle()?;
                let cmd = req_str("command")?;
                let cwd = p.and_then(|m| m.get("cwd")).and_then(Value::as_str);
                self.start_command(sender, cmd, cwd).map_err(|e| RpcError::new(-32000, e))
            }
            "pollCommand" => {
                let sid = req_str("sessionId")?;
                let max_bytes = p.and_then(|m| m.get("maxBytes")).and_then(Value::as_u64);
                self.poll_command(sender, sid, max_bytes).map_err(|e| RpcError::new(-32000, e))
            }
            "stopCommand" => {
                let sid = req_str("sessionId")?;
                self.stop_command(sender, sid).map_err(|e| RpcError::new(-32000, e))
            }
            "listFiles" => {
                let path = req_str("path")?;
                let max_entries = p.and_then(|m| m.get("maxEntries")).and_then(Value::as_u64).unwrap_or(200).clamp(1, 1000) as usize;
                let offset = p.and_then(|m| m.get("offset")).and_then(Value::as_u64).unwrap_or(0) as usize;
                owner_list_files(path, max_entries, offset).map_err(|e| RpcError::new(-32000, e))
            }
            "readFile" => {
                let path = req_str("path")?;
                let start_line = p.and_then(|m| m.get("startLine")).and_then(Value::as_u64).unwrap_or(1).max(1) as usize;
                let end_line = p.and_then(|m| m.get("endLine")).and_then(Value::as_u64).map(|v| v as usize);
                let max_bytes = p.and_then(|m| m.get("maxBytes")).and_then(Value::as_u64).unwrap_or(65536).clamp(1024, 131072) as usize;
                owner_read_file(path, start_line, end_line, max_bytes).map_err(|e| RpcError::new(-32000, e))
            }
            "writeFile" => {
                self.program.require_idle()?;
                let path = req_str("path")?;
                let content = req_str("content")?;
                owner_write_file(path, content).map_err(|e| RpcError::new(-32000, e))
            }
            "editFile" => {
                self.program.require_idle()?;
                let path = req_str("path")?;
                let old_text = req_str("oldText")?;
                let new_text = req_str("newText")?;
                let replace_all = p.and_then(|m| m.get("replaceAll")).and_then(Value::as_bool).unwrap_or(false);
                owner_edit_file(path, old_text, new_text, replace_all).map_err(|e| RpcError::new(-32000, e))
            }
            "searchFiles" => {
                let path = req_str("path")?;
                let query = req_str("query")?;
                let max_matches = p.and_then(|m| m.get("maxMatches")).and_then(Value::as_u64).unwrap_or(100).clamp(1, 200) as usize;
                owner_search_files(path, query, max_matches).map_err(|e| RpcError::new(-32000, e))
            }
            _ => Err(RpcError::new(-32601, "Method not found")),
        }
    }

    // ---- Command Execution (as `vamos`) ----

    fn exec_command(
        &self,
        command: &str,
        cwd: Option<&str>,
        timeout_ms: Option<u64>,
        max_output_bytes: Option<u64>,
    ) -> Result<Value, RpcError> {
        if command.trim().is_empty() || command.contains('\0') {
            return Err(RpcError::new(-32000, "Invalid command"));
        }
        let workdir = cwd.unwrap_or("/data");
        if workdir.contains('\0') {
            return Err(RpcError::new(-32000, "Invalid cwd"));
        }
        let timeout = Duration::from_millis(timeout_ms.unwrap_or(30_000).clamp(100, 120_000));
        let cap = max_output_bytes.unwrap_or(32_768).clamp(1024, 131_072) as usize;

        let mut child = Command::new("sudo")
            .args([
                "-n", "-H", "-u", "vamos", "--", "setsid", "-w", "bash", "-lc",
                &format!("cd -- {} && {command}", sh_quote(workdir)),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| RpcError::new(-32000, format!("spawn failed: {e}")))?;

        let out_buf = Arc::new(Mutex::new((Vec::<u8>::new(), false)));
        let err_buf = Arc::new(Mutex::new((Vec::<u8>::new(), false)));
        let budget = Arc::new(Mutex::new(cap));
        let t_out = spawn_bounded_pump(child.stdout.take().unwrap(), Arc::clone(&out_buf), Arc::clone(&budget));
        let t_err = spawn_bounded_pump(child.stderr.take().unwrap(), Arc::clone(&err_buf), Arc::clone(&budget));

        let deadline = Instant::now() + timeout;
        let mut timed_out = false;
        let mut busy_killed = false;
        let exit_code = loop {
            if let Ok(Some(status)) = child.try_wait() {
                break status.code();
            }
            if self.program.busy().is_some() {
                busy_killed = true;
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
            if Instant::now() >= deadline {
                timed_out = true;
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
            thread::sleep(Duration::from_millis(50));
        };
        let _ = t_out.join();
        let _ = t_err.join();
        if busy_killed {
            self.program.require_idle()?;
        }
        let (ob, ot) = out_buf.lock().unwrap().clone();
        let (eb, et) = err_buf.lock().unwrap().clone();
        Ok(json!({
            "exitCode": exit_code,
            "stdout": String::from_utf8_lossy(&ob),
            "stderr": String::from_utf8_lossy(&eb),
            "timedOut": timed_out,
            "truncated": ot || et,
        }))
    }

    fn start_command(&self, owner: &str, command: &str, cwd: Option<&str>) -> Result<Value, String> {
        if command.trim().is_empty() || command.contains('\0') {
            return Err("command must not be empty".into());
        }
        let workdir = cwd.unwrap_or("/data");
        self.reap_commands();
        let mut g = self.bg_cmds.lock().unwrap();
        if g.len() >= 8 {
            return Err("Too many running background commands".into());
        }
        let mut child = Command::new("sudo")
            .args([
                "-n", "-H", "-u", "vamos", "--", "setsid", "-w", "bash", "-lc",
                &format!("cd -- {} && {command}", sh_quote(workdir)),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| format!("spawn failed: {e}"))?;

        let stdout = Arc::new(Mutex::new((VecDeque::new(), 0usize, false)));
        let stderr = Arc::new(Mutex::new((VecDeque::new(), 0usize, false)));
        spawn_queue_pump(child.stdout.take().unwrap(), Arc::clone(&stdout));
        spawn_queue_pump(child.stderr.take().unwrap(), Arc::clone(&stderr));
        let sid = random_hex(12);
        g.insert(
            sid.clone(),
            BgCmd {
                owner: owner.to_string(),
                child,
                started: Instant::now(),
                stdout,
                stderr,
            },
        );
        Ok(json!({ "sessionId": sid }))
    }

    fn poll_command(&self, owner: &str, sid: &str, max_bytes: Option<u64>) -> Result<Value, String> {
        let cap = max_bytes.unwrap_or(32_768).clamp(1024, 131_072) as usize;
        self.reap_commands();
        let mut g = self.bg_cmds.lock().unwrap();
        let Some(cmd) = g.get_mut(sid) else {
            return Err("Unknown command session".into());
        };
        if cmd.owner != owner {
            return Err("Unknown command session".into());
        }
        let code = cmd.child.try_wait().ok().flatten().and_then(|s| s.code());
        let running = code.is_none();
        let (ob, om) = drain_q(&cmd.stdout, cap);
        let (eb, em) = drain_q(&cmd.stderr, cap.saturating_sub(ob.len()));
        let done = !running && cmd.stdout.lock().unwrap().0.is_empty() && cmd.stderr.lock().unwrap().0.is_empty();
        if done {
            g.remove(sid);
        }
        Ok(json!({
            "sessionId": sid,
            "running": running,
            "exitCode": code,
            "stdout": String::from_utf8_lossy(&ob),
            "stderr": String::from_utf8_lossy(&eb),
            "truncated": om || em,
        }))
    }

    fn stop_command(&self, owner: &str, sid: &str) -> Result<Value, String> {
        let mut cmd = {
            let mut g = self.bg_cmds.lock().unwrap();
            if g.get(sid).is_none_or(|c| c.owner != owner) {
                return Err("Unknown command session".into());
            }
            g.remove(sid).unwrap()
        };
        let was_running = cmd.child.try_wait().ok().flatten().is_none();
        if was_running {
            let _ = cmd.child.kill();
            let _ = cmd.child.wait();
        }
        let code = cmd.child.try_wait().ok().flatten().and_then(|s| s.code());
        let (ob, om) = drain_q(&cmd.stdout, 32_768);
        let (eb, em) = drain_q(&cmd.stderr, 32_768usize.saturating_sub(ob.len()));
        Ok(json!({
            "sessionId": sid,
            "stopped": was_running,
            "exitCode": code,
            "stdout": String::from_utf8_lossy(&ob),
            "stderr": String::from_utf8_lossy(&eb),
            "truncated": om || em,
        }))
    }

    // ---- Network methods (`network.py` parity) ----

    fn get_network_state(&self, scan: bool) -> Result<Value, String> {
        if scan && !run_vamos_wifi(&["scan"], "") {
            let _ = nmcli(&["device", "wifi", "rescan", "ifname", "wlan0"], None);
        }
        let local_ips = local_ipv4_addrs();
        let saved: HashSet<String> = wifi_profiles(true).into_iter().map(|(s, _)| s).collect();
        let wifi_list_raw = nmcli(&["-t", "--escape", "yes", "-f", "ACTIVE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", "wlan0"], None).unwrap_or_default();
        let dev_status_raw = nmcli(&["-t", "--escape", "yes", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"], None).unwrap_or_default();
        let op_snap = self.net_op.lock().unwrap().clone();
        let networks = parse_wifi_networks(&wifi_list_raw, &saved, &op_snap);
        let wifi_state = parse_wifi_state(&dev_status_raw, &networks);
        let eth_iface = active_eth_iface(&dev_status_raw);
        let wifi_ip = local_ips.iter().find(|i| i["interface"] == "wlan0").and_then(|i| i["address"].as_str()).unwrap_or("");
        let eth_ip = if !eth_iface.is_empty() {
            local_ips.iter().find(|i| i["interface"] == eth_iface).and_then(|i| i["address"].as_str()).unwrap_or("")
        } else {
            ""
        };
        let local_ip = if !wifi_ip.is_empty() { wifi_ip } else { eth_ip };
        let net_type = if wifi_state["status"] == "connected" {
            "wifi"
        } else if !eth_iface.is_empty() {
            "ethernet"
        } else {
            "none"
        };
        let metered = if net_type == "wifi" {
            connection_metered(&active_wifi_from_status(&dev_status_raw))
        } else {
            "default"
        };
        Ok(json!({
            "networkType": net_type,
            "metered": metered,
            "wifi": wifi_state,
            "networks": networks,
            "operation": op_snap,
            "localIp": local_ip,
            "localIps": local_ips,
        }))
    }

    fn start_net_op<F>(&self, action: &'static str, ssid: String, f: F) -> Result<(), String>
    where
        F: FnOnce() -> Result<(), String> + Send + 'static,
    {
        {
            let mut op = self.net_op.lock().unwrap();
            if op["state"] == "running" {
                return Err(format!("Network {} is already in progress", op["action"].as_str().unwrap_or("")));
            }
            *op = json!({ "action": action, "ssid": ssid, "state": "running", "error": "", "updatedAt": wall_s() });
        }
        let op_arc = Arc::clone(&self.net_op);
        let wake = self.on_wake_relay.lock().unwrap().clone();
        thread::spawn(move || {
            thread::sleep(Duration::from_millis(500));
            let res = f();
            let (state, err) = match res {
                Ok(()) => {
                    if action == "connect" {
                        if let Some(cb) = wake {
                            cb();
                        }
                    }
                    ("succeeded", String::new())
                }
                Err(e) => ("failed", e),
            };
            *op_arc.lock().unwrap() = json!({
                "action": action, "ssid": ssid, "state": state, "error": err, "updatedAt": wall_s()
            });
        });
        Ok(())
    }

    fn connect_network(&self, ssid: String, password: String, hidden: bool) -> Result<(), String> {
        validate_ssid(&ssid)?;
        if password.bytes().any(|b| matches!(b, b'\n' | b'\r' | 0)) {
            return Err("Wi-Fi passwords cannot contain line breaks".into());
        }
        let s2 = ssid.clone();
        self.start_net_op("connect", ssid, move || {
            if password.is_empty() {
                for (pssid, uuid) in wifi_profiles(true) {
                    if pssid == s2 {
                        nmcli(&["--wait", "45", "connection", "up", "uuid", &uuid, "ifname", "wlan0"], None)?;
                        return Ok(());
                    }
                }
            }
            let mut vw_args = vec!["connect", s2.as_str()];
            if hidden {
                vw_args.push("--hidden");
            }
            if run_vamos_wifi(&vw_args, &password) {
                return Ok(());
            }
            delete_wifi_connections(&s2);
            let cname = format!("vamos connection {s2}");
            let mut args: Vec<&str> = Vec::new();
            if !password.is_empty() {
                args.push("--ask");
            }
            args.extend(["--wait", "45", "device", "wifi", "connect", &s2, "ifname", "wlan0", "name", &cname]);
            if hidden {
                args.extend(["hidden", "yes"]);
            }
            let input = if password.is_empty() { None } else { Some(format!("{password}\n")) };
            nmcli(&args, input.as_deref()).map_err(|_| {
                delete_wifi_connections(&s2);
                format!("Could not connect to {s2}. Check the password and hotspot settings.")
            })?;
            Ok(())
        })
    }

    fn disconnect_network(&self, ssid: String) -> Result<(), String> {
        let dev_status = nmcli(&["-t", "--escape", "yes", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"], None).unwrap_or_default();
        let active = active_wifi_from_status(&dev_status);
        let active_ssid = active.strip_prefix("vamos connection ").unwrap_or(&active).to_string();
        if !ssid.is_empty() && active_ssid != ssid {
            return Err(format!("{ssid} is not connected"));
        }
        if active_ssid.is_empty() {
            return Ok(());
        }
        self.start_net_op("disconnect", active_ssid, move || {
            if !run_vamos_wifi(&["disconnect"], "") {
                nmcli(&["device", "disconnect", "wlan0"], None)?;
            }
            Ok(())
        })
    }

    fn forget_network(&self, ssid: String) -> Result<(), String> {
        validate_ssid(&ssid)?;
        let s2 = ssid.clone();
        self.start_net_op("forget", ssid, move || {
            if !run_vamos_wifi(&["forget", &s2], "") {
                delete_wifi_connections(&s2);
            }
            Ok(())
        })
    }

    // ---- Stack install / uninstall (`stack.py` parity) ----

    fn install_stack(&self, raw_url: &str, branch: Option<&str>) -> Result<Value, String> {
        let url = normalize_git_url(raw_url)?;
        let name = repo_name(&url)?;
        let branch = branch.map(str::trim).filter(|s| !s.is_empty());
        if let Some(b) = branch {
            if b.len() > 200 || b.contains("..") || !b.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'/' | b'-')) {
                return Err("Invalid branch name".into());
            }
        }
        if Path::new("/data/launch.sh").exists() {
            return Err("A stack is already installed. Uninstall it first.".into());
        }
        {
            let mut st = self.stack_install.lock().unwrap();
            if st["state"] == "installing" {
                return Err("An installation is already running".into());
            }
            *st = json!({ "state": "installing", "url": url, "branch": branch, "startedAt": wall_s() as i64 });
        }
        let target = format!("/data/{name}");
        let staging = format!("/data/.install-{name}");
        let res = (|| -> Result<Value, String> {
            let _ = as_vamos(&["rm", "-rf", "--one-file-system", "--", &staging]);
            let mut clone_args = vec![
                "env", "GIT_TERMINAL_PROMPT=0", "git", "clone", "--depth", "1",
                "--recurse-submodules", "--shallow-submodules",
            ];
            if let Some(b) = branch {
                clone_args.extend(["--branch", b]);
            }
            clone_args.extend(["--", &url, &staging]);
            let out = as_vamos(&clone_args)?;
            if !out.status.success() {
                let msg = String::from_utf8_lossy(&out.stderr);
                return Err(format!("git clone failed: {}", msg.lines().last().unwrap_or("unknown error")));
            }
            let launch_staged = Path::new(&staging).join("launch.sh");
            if !launch_staged.is_file() || launch_staged.is_symlink() {
                return Err("The repository has no launch.sh in its root folder".into());
            }
            if Path::new(&target).exists() || Path::new(&target).is_symlink() {
                remove_stack_dir(&target, &name)?;
            }
            for step in [
                vec!["mv", "-T", "--", &staging, &target],
                vec!["chmod", "0755", "--", &format!("{target}/launch.sh")],
                vec!["ln", "-sfn", "--", &format!("{name}/launch.sh"), "/data/launch.sh"],
            ] {
                let r = as_vamos(&step)?;
                if !r.status.success() {
                    return Err("Cannot install the stack".into());
                }
            }
            let (gurl, gbr) = read_git_info(Path::new(&target));
            let mtime = fs::symlink_metadata("/data/launch.sh").map(|m| m.mtime()).unwrap_or(0);
            let record = json!({
                "url": gurl.unwrap_or(url.clone()),
                "branch": gbr.or_else(|| branch.map(ToString::to_string)),
                "path": target,
                "installedAt": mtime,
            });
            let _ = Command::new("sudo").args(["-n", "/usr/bin/sv", "up", "stack"]).status();
            Ok(record)
        })();
        match res {
            Ok(rec) => {
                *self.stack_install.lock().unwrap() = json!({
                    "state": "installed",
                    "url": rec["url"],
                    "branch": rec["branch"],
                });
                Ok(rec)
            }
            Err(e) => {
                let _ = as_vamos(&["rm", "-rf", "--one-file-system", "--", &staging]);
                *self.stack_install.lock().unwrap() = json!({
                    "state": "failed",
                    "url": url,
                    "branch": branch,
                    "error": e,
                });
                Err(e)
            }
        }
    }

    fn uninstall_stack(&self) -> Result<Value, String> {
        let target = fs::canonicalize("/data/launch.sh").ok().and_then(|p| p.parent().map(Path::to_path_buf));
        *self.stack_install.lock().unwrap() = json!({ "state": "uninstalling" });
        let _ = Command::new("sudo").args(["-n", "/usr/bin/sv", "down", "stack"]).status();
        let _ = as_vamos(&["rm", "-f", "--", "/data/launch.sh"]);
        let mut removed = Value::Null;
        if let Some(t) = target {
            if t.parent() == Some(Path::new("/data")) {
                if let Some(name) = t.file_name().and_then(|n| n.to_str()) {
                    if is_valid_stack_name(name) && (t.exists() || t.is_symlink()) {
                        let ts = t.to_string_lossy().to_string();
                        remove_stack_dir(&ts, name)?;
                        removed = Value::String(ts);
                    }
                }
            }
        }
        *self.stack_install.lock().unwrap() = json!({ "state": "idle" });
        let _ = Command::new("sudo").args(["-n", "/usr/bin/sv", "up", "stack"]).status();
        Ok(json!({ "removed": removed }))
    }
}

// ---- Helpers ----

fn spawn_bounded_pump(
    mut r: impl Read + Send + 'static,
    sink: Arc<Mutex<(Vec<u8>, bool)>>,
    budget: Arc<Mutex<usize>>,
) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let mut buf = [0u8; 4096];
        while let Ok(n) = r.read(&mut buf) {
            if n == 0 {
                break;
            }
            let mut b = budget.lock().unwrap();
            let mut s = sink.lock().unwrap();
            let take = n.min(*b);
            if take > 0 {
                s.0.extend_from_slice(&buf[..take]);
                *b -= take;
            }
            if n > take {
                s.1 = true;
            }
        }
    })
}

fn spawn_queue_pump(
    mut r: impl Read + Send + 'static,
    sink: Arc<Mutex<(VecDeque<Vec<u8>>, usize, bool)>>,
) {
    thread::spawn(move || {
        let mut buf = [0u8; 4096];
        while let Ok(n) = r.read(&mut buf) {
            if n == 0 {
                break;
            }
            let mut g = sink.lock().unwrap();
            if g.1 + n <= 256 * 1024 {
                g.0.push_back(buf[..n].to_vec());
                g.1 += n;
            } else {
                g.2 = true;
            }
        }
    });
}

fn drain_q(q: &Arc<Mutex<(VecDeque<Vec<u8>>, usize, bool)>>, cap: usize) -> (Vec<u8>, bool) {
    let mut g = q.lock().unwrap();
    let mut out = Vec::new();
    let mut more = g.2;
    g.2 = false;
    while let Some(front) = g.0.front_mut() {
        if out.len() + front.len() <= cap {
            let chunk = g.0.pop_front().unwrap();
            g.1 = g.1.saturating_sub(chunk.len());
            out.extend_from_slice(&chunk);
        } else {
            let rem = cap - out.len();
            if rem > 0 {
                out.extend_from_slice(&front[..rem]);
                front.drain(..rem);
                g.1 = g.1.saturating_sub(rem);
            }
            more = true;
            break;
        }
    }
    (out, more)
}

fn validate_ssh_keys(text: &str) -> Result<String, String> {
    let mut out = Vec::new();
    for raw in text.split('\n') {
        let line = raw.strip_suffix('\r').unwrap_or(raw);
        if line.is_empty() {
            continue;
        }
        if line.starts_with(char::is_whitespace) || line.chars().any(|c| c.is_control()) {
            return Err("Invalid SSH key line".into());
        }
        let mut parts = line.splitn(3, ' ');
        let (Some(ktype), Some(blob)) = (parts.next(), parts.next()) else {
            return Err("Invalid SSH key line".into());
        };
        if !SSH_KEY_TYPES.contains(&ktype) || blob.is_empty() {
            return Err("Invalid or unsupported SSH key type".into());
        }
        let decoded = B64_STD.decode(blob.as_bytes()).map_err(|_| "Invalid SSH key encoding")?;
        if decoded.is_empty() {
            return Err("Invalid SSH key blob".into());
        }
        out.push(line);
    }
    if out.is_empty() {
        return Err("No valid SSH keys found".into());
    }
    Ok(out.join("\n"))
}

fn as_vamos(args: &[&str]) -> Result<std::process::Output, String> {
    Command::new("sudo")
        .args(["-n", "-H", "-u", "vamos", "--"])
        .args(args)
        .output()
        .map_err(|e| format!("sudo failed: {e}"))
}

fn is_valid_stack_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 100
        && !name.starts_with('.')
        && !name.starts_with('-')
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
        && !matches!(name, "vamos" | "params" | "media" | "gnss" | "lost+found" | "launch.sh")
}

fn normalize_git_url(url: &str) -> Result<String, String> {
    let u = url.trim();
    let parts: Vec<&str> = u.split('/').collect();
    if parts.len() == 2
        && !parts[0].is_empty()
        && parts[0].len() <= 39
        && parts[0].bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        && !parts[1].is_empty()
        && parts[1].len() <= 100
        && parts[1].bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    {
        return Ok(format!("https://github.com/{u}"));
    }
    if !u.starts_with("https://") || u.contains("..") || u.bytes().any(|b| b.is_ascii_whitespace() || b < 0x20) {
        return Err("Use an https:// Git repository URL or owner/repository".into());
    }
    Ok(u.to_string())
}

fn repo_name(url: &str) -> Result<String, String> {
    let name = url
        .trim_end_matches('/')
        .rsplit('/')
        .next()
        .unwrap_or("")
        .strip_suffix(".git")
        .unwrap_or_else(|| url.trim_end_matches('/').rsplit('/').next().unwrap_or(""));
    if !is_valid_stack_name(name) {
        return Err(format!("The repository name '{name}' cannot be used as a folder in /data"));
    }
    Ok(name.to_string())
}

fn read_git_info(dir: &Path) -> (Option<String>, Option<String>) {
    let branch = fs::read_to_string(dir.join(".git/HEAD"))
        .ok()
        .and_then(|s| s.trim().strip_prefix("ref: refs/heads/").map(|b| b.trim().to_string()))
        .filter(|s| !s.is_empty());
    let mut url = None;
    if let Ok(cfg) = fs::read_to_string(dir.join(".git/config")) {
        let mut in_origin = false;
        for line in cfg.lines() {
            let t = line.trim();
            if t.starts_with('[') && t.ends_with(']') {
                in_origin = t == "[remote \"origin\"]";
            } else if in_origin {
                if let Some((k, v)) = t.split_once('=') {
                    if k.trim().eq_ignore_ascii_case("url") {
                        let val = v.trim();
                        if !val.is_empty() {
                            url = Some(val.to_string());
                        }
                        break;
                    }
                }
            }
        }
    }
    (url, branch)
}

pub fn installed_stack() -> Option<Value> {
    let launch = Path::new("/data/launch.sh");
    let meta = fs::symlink_metadata(launch).ok()?;
    let resolved = fs::canonicalize(launch).ok()?;
    if !resolved.is_file() {
        return None;
    }
    let dir = resolved.parent()?;
    let (url, branch) = if dir != Path::new("/data") {
        read_git_info(dir)
    } else {
        (None, None)
    };
    Some(json!({
        "url": url,
        "branch": branch,
        "path": dir.to_string_lossy(),
        "installedAt": meta.mtime(),
    }))
}

fn remove_stack_dir(path: &str, name: &str) -> Result<(), String> {
    let r = as_vamos(&["rm", "-rf", "--one-file-system", "--", path])?;
    if r.status.success() && !Path::new(path).exists() && !Path::new(path).is_symlink() {
        return Ok(());
    }
    let fb = Command::new("sudo")
        .args(["-n", "/usr/lib/vamos/stack-remove", name])
        .output()
        .map_err(|e| format!("{e}"))?;
    if fb.status.success() {
        Ok(())
    } else {
        Err("Cannot remove the old stack folder".into())
    }
}

fn stack_branches(raw_url: &str) -> Result<Value, String> {
    let url = normalize_git_url(raw_url)?;
    repo_name(&url)?;
    let out = as_vamos(&["env", "GIT_TERMINAL_PROMPT=0", "git", "ls-remote", "--symref", "--", &url, "HEAD", "refs/heads/*"])?;
    if !out.status.success() {
        return Err("Cannot read the repository".into());
    }
    let stdout = String::from_utf8_lossy(&out.stdout);
    let mut default: Option<String> = None;
    let mut names: HashSet<String> = HashSet::new();
    for line in stdout.lines() {
        if default.is_none() {
            if let Some(rest) = line.strip_prefix("ref: refs/heads/") {
                if let Some(b) = rest.strip_suffix("\tHEAD") {
                    default = Some(b.to_string());
                }
            }
        } else if let Some((_, b)) = line.split_once("\trefs/heads/") {
            names.insert(b.to_string());
        }
    }
    let mut list: Vec<String> = names.into_iter().collect();
    list.sort_by_key(|a| a.to_ascii_lowercase());
    if let Some(ref d) = default {
        if let Some(pos) = list.iter().position(|x| x == d) {
            list.remove(pos);
            list.insert(0, d.clone());
        }
    }
    list.truncate(500);
    Ok(json!({ "url": url, "default": default, "branches": list }))
}

// ---- Network helpers ----

fn validate_ssid(ssid: &str) -> Result<(), String> {
    if ssid.is_empty() || ssid.len() > 32 || ssid.starts_with('-') || ssid.bytes().any(|b| matches!(b, b'\n' | b'\r' | 0)) {
        return Err("Invalid Wi-Fi network name".into());
    }
    Ok(())
}

fn nmcli(args: &[&str], input: Option<&str>) -> Result<String, String> {
    let mut cmd = Command::new("sudo");
    cmd.args(["-n", "/usr/bin/nmcli"]).args(args);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    if input.is_some() {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }
    let mut child = cmd.spawn().map_err(|e| format!("nmcli spawn failed: {e}"))?;
    if let Some(inp) = input {
        if let Some(mut si) = child.stdin.take() {
            let _ = si.write_all(inp.as_bytes());
        }
    }
    let out = child.wait_with_output().map_err(|e| format!("nmcli failed: {e}"))?;
    if !out.status.success() {
        return Err(format!("nmcli failed: {}", String::from_utf8_lossy(&out.stderr).trim()));
    }
    Ok(String::from_utf8_lossy(&out.stdout).to_string())
}

fn run_vamos_wifi(args: &[&str], password: &str) -> bool {
    if !Path::new("/usr/bin/vamos-wifi").is_file() {
        return false;
    }
    let Ok(mut child) = Command::new("sudo")
        .args(["-n", "/usr/bin/vamos-wifi"])
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    else {
        return false;
    };
    if let Some(mut si) = child.stdin.take() {
        let _ = writeln!(si, "{password}");
    }
    child.wait().is_ok_and(|s| s.success())
}

fn nmcli_fields(line: &str) -> Vec<String> {
    let mut fields = Vec::new();
    let mut cur = String::new();
    let mut esc = false;
    for ch in line.chars() {
        if esc {
            cur.push(ch);
            esc = false;
        } else if ch == '\\' {
            esc = true;
        } else if ch == ':' {
            fields.push(std::mem::take(&mut cur));
        } else {
            cur.push(ch);
        }
    }
    fields.push(cur);
    fields
}

fn wifi_profiles(saved_only: bool) -> Vec<(String, String)> {
    let Ok(raw) = nmcli(&["-t", "-f", "UUID,TYPE,TIMESTAMP", "connection", "show"], None) else {
        return Vec::new();
    };
    let mut ts_map: HashMap<String, i64> = HashMap::new();
    for line in raw.lines() {
        let f = nmcli_fields(line);
        if f.len() == 3 && f[1] == "802-11-wireless" {
            let ts = f[2].parse::<i64>().unwrap_or(0);
            if ts > 0 || !saved_only {
                ts_map.insert(f[0].clone(), ts);
            }
        }
    }
    if ts_map.is_empty() {
        return Vec::new();
    }
    let mut args = vec!["-t", "-m", "multiline", "--escape", "yes", "-f", "connection.uuid,802-11-wireless.ssid", "connection", "show"];
    let uuids: Vec<String> = ts_map.keys().cloned().collect();
    for u in &uuids {
        args.push("uuid");
        args.push(u.as_str());
    }
    let Ok(det) = nmcli(&args, None) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    let mut cur_uuid = String::new();
    for line in det.lines() {
        let f = nmcli_fields(line);
        if f.len() == 2 {
            if f[0] == "connection.uuid" {
                cur_uuid = f[1].clone();
            } else if f[0] == "802-11-wireless.ssid" && ts_map.contains_key(&cur_uuid) && !f[1].is_empty() {
                out.push((f[1].clone(), cur_uuid.clone()));
            }
        }
    }
    out.sort_by(|a, b| ts_map.get(&b.1).cmp(&ts_map.get(&a.1)));
    out
}

fn delete_wifi_connections(ssid: &str) {
    for (s, uuid) in wifi_profiles(false) {
        if s == ssid {
            let _ = nmcli(&["connection", "delete", "uuid", &uuid], None);
        }
    }
}

fn local_ipv4_addrs() -> Vec<Value> {
    let Ok(out) = Command::new("ip").args(["-j", "addr", "show"]).output() else {
        return Vec::new();
    };
    let Ok(arr) = serde_json::from_slice::<Vec<Value>>(&out.stdout) else {
        return Vec::new();
    };
    let mut res = Vec::new();
    for iface in arr {
        let name = iface["ifname"].as_str().unwrap_or("");
        if name == "lo" || name.is_empty() {
            continue;
        }
        let flags: Vec<&str> = iface["flags"]
            .as_array()
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        let has_link = !flags.contains(&"NO-CARRIER")
            && (flags.contains(&"LOWER_UP") || iface["operstate"].as_str() == Some("UP"));
        if !has_link {
            continue;
        }
        if let Some(addrs) = iface["addr_info"].as_array() {
            for a in addrs {
                if a["family"] == "inet" {
                    if let Some(loc) = a["local"].as_str() {
                        res.push(json!({ "interface": name, "address": loc }));
                    }
                }
            }
        }
    }
    res
}

fn parse_wifi_networks(raw: &str, saved: &HashSet<String>, op: &Value) -> Vec<Value> {
    let mut by_ssid: HashMap<String, (bool, i64, Value)> = HashMap::new();
    for line in raw.lines() {
        let f = nmcli_fields(line);
        if f.len() < 4 || f[1].is_empty() {
            continue;
        }
        let active = f[0] == "yes";
        let ssid = f[1].clone();
        let strength = f[2].parse::<i64>().unwrap_or(0);
        let secured = !f[3..].join(":").is_empty();
        let is_saved = saved.contains(&ssid);
        let connecting = op["state"] == "running" && op["action"] == "connect" && op["ssid"] == ssid;
        let obj = json!({
            "ssid": ssid,
            "strength": strength,
            "secured": secured,
            "saved": is_saved,
            "connected": active,
            "connecting": connecting,
            "passwordRequired": secured && !is_saved,
        });
        let replace = by_ssid
            .get(&ssid)
            .is_none_or(|(oa, os, _)| (active, strength) > (*oa, *os));
        if replace {
            by_ssid.insert(ssid, (active, strength, obj));
        }
    }
    let mut list: Vec<Value> = by_ssid.into_values().map(|(_, _, v)| v).collect();
    list.sort_by(|a, b| {
        let key = |v: &Value| {
            (
                !v["connected"].as_bool().unwrap_or(false),
                !v["saved"].as_bool().unwrap_or(false),
                -v["strength"].as_i64().unwrap_or(0),
                v["ssid"].as_str().unwrap_or("").to_ascii_lowercase(),
            )
        };
        key(a).cmp(&key(b))
    });
    list
}

fn parse_wifi_state(status_raw: &str, networks: &[Value]) -> Value {
    for line in status_raw.lines() {
        let f = nmcli_fields(line);
        if f.len() >= 4 && f[0] == "wlan0" && f[1] == "wifi" {
            let status = if f[2].starts_with("connected") {
                "connected"
            } else if f[2] == "connecting" {
                "connecting"
            } else {
                "disconnected"
            };
            let mut conn: Option<String> = if status != "disconnected" {
                let s = f[3].strip_prefix("vamos connection ").unwrap_or(&f[3]);
                if s.is_empty() || s.eq_ignore_ascii_case("--") || s.eq_ignore_ascii_case("none") {
                    None
                } else {
                    Some(s.to_string())
                }
            } else {
                None
            };
            if status == "connected" {
                if let Some(n) = networks.iter().find(|n| n["connected"] == true) {
                    if let Some(s) = n["ssid"].as_str() {
                        conn = Some(s.to_string());
                    }
                }
            }
            return json!({ "ssid": conn, "status": status });
        }
    }
    json!({ "ssid": Value::Null, "status": "disconnected" })
}

fn active_wifi_from_status(status_raw: &str) -> String {
    for line in status_raw.lines() {
        let f = nmcli_fields(line);
        if f.len() >= 4 && f[0] == "wlan0" && f[1] == "wifi" && f[2].starts_with("connected") {
            let c = &f[3];
            if !c.is_empty() && !c.eq_ignore_ascii_case("--") && !c.eq_ignore_ascii_case("none") {
                return c.clone();
            }
        }
    }
    String::new()
}

fn active_wifi_connection() -> Result<String, String> {
    let out = nmcli(&["-t", "--escape", "yes", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"], None)?;
    for line in out.lines() {
        let f = nmcli_fields(line);
        if f.len() >= 3 && f[1] == "802-11-wireless" && f[2] == "wlan0" {
            return Ok(f[0].clone());
        }
    }
    Ok(String::new())
}

fn active_eth_iface(status_raw: &str) -> String {
    for line in status_raw.lines() {
        let f = nmcli_fields(line);
        if f.len() >= 3 && f[1] == "ethernet" && f[2].starts_with("connected") {
            return f[0].clone();
        }
    }
    String::new()
}

fn connection_metered(conn: &str) -> &'static str {
    if conn.is_empty() {
        return "default";
    }
    let Ok(val) = nmcli(&["-t", "--escape", "yes", "-g", "connection.metered", "connection", "show", conn], None) else {
        return "default";
    };
    match val.trim().to_ascii_lowercase().as_str() {
        "yes" => "metered",
        "no" => "unmetered",
        _ => "default",
    }
}

// ---- Owner file RPCs (execute natively for readable ops, atomic sudo for writes as `vamos`) ----

fn resolve_owner_path(raw: &str) -> Result<PathBuf, String> {
    if raw.is_empty() || raw.contains('\0') {
        return Err("Invalid path".into());
    }
    let expanded = if let Some(rest) = raw.strip_prefix("~/") {
        PathBuf::from("/home/vamos").join(rest)
    } else if raw == "~" {
        PathBuf::from("/home/vamos")
    } else {
        PathBuf::from(raw)
    };
    if expanded.is_absolute() {
        Ok(expanded)
    } else {
        Ok(PathBuf::from("/data").join(expanded))
    }
}

fn owner_list_files(raw: &str, max_entries: usize, offset: usize) -> Result<Value, String> {
    let p = resolve_owner_path(raw)?;
    let mut names: Vec<String> = fs::read_dir(&p)
        .map_err(|e| format!("Cannot read directory {}: {e}", p.display()))?
        .flatten()
        .map(|e| e.file_name().to_string_lossy().to_string())
        .collect();
    names.sort();
    let total = names.len();
    let page: Vec<String> = names.into_iter().skip(offset).take(max_entries).collect();
    let truncated = offset + page.len() < total;
    let mut entries = Vec::with_capacity(page.len());
    for name in page {
        let child = p.join(&name);
        if let Ok(st) = fs::symlink_metadata(&child) {
            let kind = if st.file_type().is_symlink() {
                "symlink"
            } else if st.is_dir() {
                "dir"
            } else if st.is_file() {
                "file"
            } else {
                "other"
            };
            entries.push(json!({ "name": name, "type": kind, "size": st.len(), "mtime": st.mtime() }));
        } else {
            entries.push(json!({ "name": name, "type": "other", "size": 0, "mtime": 0 }));
        }
    }
    Ok(json!({ "path": p.to_string_lossy(), "offset": offset, "totalEntries": total, "entries": entries, "truncated": truncated }))
}

fn owner_read_file(raw: &str, start_line: usize, end_line: Option<usize>, max_bytes: usize) -> Result<Value, String> {
    let p = resolve_owner_path(raw)?;
    let meta = fs::metadata(&p).map_err(|e| format!("File not found {}: {e}", p.display()))?;
    if !meta.is_file() {
        return Err(format!("Not a file: {}", p.display()));
    }
    if meta.len() > 10 * 1024 * 1024 {
        return Err("File exceeds 10 MiB read limit".into());
    }
    let bytes = fs::read(&p).map_err(|e| format!("{e}"))?;
    if bytes.iter().take(8192).any(|&b| b == 0) {
        return Err("File appears to be binary".into());
    }
    let text = String::from_utf8_lossy(&bytes);
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    let total_lines = lines.len();
    if total_lines == 0 || start_line > total_lines {
        return Ok(json!({
            "path": p.to_string_lossy(), "content": "", "totalLines": total_lines,
            "startLine": 0, "endLine": 0, "size": meta.len(), "truncated": false
        }));
    }
    let slice_end = end_line.map(|e| e.min(total_lines)).unwrap_or(total_lines);
    if slice_end < start_line {
        return Err("endLine must be >= startLine".into());
    }
    let mut out = String::new();
    let mut truncated = false;
    let mut actual_end = start_line - 1;
    for (idx, line) in lines[start_line - 1..slice_end].iter().enumerate() {
        if out.len() + line.len() > max_bytes {
            if out.is_empty() {
                let mut take = max_bytes;
                while take > 0 && !line.is_char_boundary(take) {
                    take -= 1;
                }
                out.push_str(&line[..take]);
                actual_end = start_line + idx;
            }
            truncated = true;
            break;
        }
        out.push_str(line);
        actual_end = start_line + idx;
    }
    Ok(json!({
        "path": p.to_string_lossy(), "content": out, "totalLines": total_lines,
        "startLine": start_line, "endLine": actual_end, "size": meta.len(), "truncated": truncated
    }))
}

fn owner_write_bytes(p: &Path, data: &[u8], mode: u32) -> Result<(), String> {
    let ps = p.to_string_lossy();
    let parent = p.parent().unwrap_or(Path::new("/")).to_string_lossy();
    let script = format!(
        "mkdir -p -- {} && tmp=$(mktemp {}/.asius-write-XXXXXX) && cat > \"$tmp\" && chmod {:o} \"$tmp\" && mv -f \"$tmp\" {}",
        sh_quote(&parent),
        sh_quote(&parent),
        mode & 0o777,
        sh_quote(&ps)
    );
    let mut child = Command::new("sudo")
        .args(["-n", "-H", "-u", "vamos", "--", "sh", "-c", &script])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("{e}"))?;
    if let Some(mut si) = child.stdin.take() {
        si.write_all(data).map_err(|e| format!("{e}"))?;
    }
    let out = child.wait_with_output().map_err(|e| format!("{e}"))?;
    if !out.status.success() {
        return Err(format!("Permission denied writing {}: {}", ps, String::from_utf8_lossy(&out.stderr).trim()));
    }
    Ok(())
}

fn owner_write_file(raw: &str, content: &str) -> Result<Value, String> {
    let p = resolve_owner_path(raw)?;
    if content.len() > 131_072 {
        return Err("File content exceeds 128 KiB single-call limit".into());
    }
    let mode = fs::metadata(&p).map(|m| m.permissions().mode() & 0o777).unwrap_or(0o644);
    owner_write_bytes(&p, content.as_bytes(), mode)?;
    Ok(json!({ "path": p.to_string_lossy(), "bytes": content.len() }))
}

fn owner_edit_file(raw: &str, old_text: &str, new_text: &str, replace_all: bool) -> Result<Value, String> {
    let p = resolve_owner_path(raw)?;
    if old_text.is_empty() {
        return Err("old_text must not be empty".into());
    }
    let meta = fs::metadata(&p).map_err(|_| format!("File not found: {}", p.display()))?;
    if meta.len() > 1024 * 1024 {
        return Err("File exceeds 1 MiB edit limit".into());
    }
    let bytes = fs::read(&p).map_err(|e| format!("{e}"))?;
    if bytes.iter().take(8192).any(|&b| b == 0) {
        return Err("Cannot edit a binary file".into());
    }
    let text = String::from_utf8(bytes).map_err(|_| "File is not valid UTF-8")?;
    let count = text.matches(old_text).count();
    if count == 0 {
        return Err("old_text not found in file".into());
    }
    if count > 1 && !replace_all {
        return Err(format!("old_text matches {count} times; provide more context or set replace_all=true"));
    }
    let updated = if replace_all {
        text.replace(old_text, new_text)
    } else {
        text.replacen(old_text, new_text, 1)
    };
    if updated.len() > 1024 * 1024 {
        return Err("Edited file exceeds 1 MiB limit".into());
    }
    owner_write_bytes(&p, updated.as_bytes(), meta.permissions().mode() & 0o777)?;
    Ok(json!({ "path": p.to_string_lossy(), "replacements": if replace_all { count } else { 1 } }))
}

fn owner_search_files(raw: &str, query: &str, max_matches: usize) -> Result<Value, String> {
    if query.is_empty() {
        return Err("query must not be empty".into());
    }
    let p = resolve_owner_path(raw)?;
    if !p.exists() {
        return Err(format!("Path not found: {}", p.display()));
    }
    const SKIP: &[&str] = &[".git", "node_modules", ".venv", "__pycache__", ".cache"];
    let mut stack = vec![p.clone()];
    let mut matches = Vec::new();
    let mut truncated = false;
    while let Some(cur) = stack.pop() {
        if matches.len() >= max_matches {
            truncated = true;
            break;
        }
        let Ok(st) = fs::symlink_metadata(&cur) else { continue };
        if st.file_type().is_symlink() {
            continue;
        }
        if st.is_dir() {
            if let Ok(rd) = fs::read_dir(&cur) {
                let mut kids: Vec<PathBuf> = rd
                    .flatten()
                    .map(|e| e.path())
                    .filter(|kp| !kp.file_name().and_then(|n| n.to_str()).is_some_and(|n| SKIP.contains(&n)))
                    .collect();
                kids.sort();
                for k in kids.into_iter().rev() {
                    stack.push(k);
                }
            }
        } else if st.is_file() && st.len() <= 2 * 1024 * 1024 {
            let Ok(bytes) = fs::read(&cur) else { continue };
            if bytes.iter().take(4096).any(|&b| b == 0) {
                continue;
            }
            for (idx, line) in String::from_utf8_lossy(&bytes).lines().enumerate() {
                if line.contains(query) {
                    let clip: String = line.chars().take(400).collect();
                    matches.push(json!({ "path": cur.to_string_lossy(), "line": idx + 1, "text": clip }));
                    if matches.len() >= max_matches {
                        truncated = true;
                        break;
                    }
                }
            }
        }
    }
    Ok(json!({ "path": p.to_string_lossy(), "matches": matches, "truncated": truncated }))
}
