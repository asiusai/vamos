//! Stack Socket v1 (`/run/vamos/vamosd/vamosd.sock`): connects installed user programs
//! (such as openpilot `appd.py`) for app RPC forwarding, live state merge, busy lock,
//! LED colors (forwarded to `lightd`), button events, and purpose-bound device key operations.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use vamos_ipc::socket::bind_unix_listener;

use crate::auth::handle_key_request;
use crate::hardware_bridge::{clear_lightd_program_rgb, set_lightd_program_rgb};
use crate::pqc::{b64, is_identity, RootIdentity};
use crate::settings::{atomic_write, run_root};

pub const PROTOCOL: u64 = 1;
const CALL_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_LINE_BYTES: usize = 8 * 1024 * 1024;
const MAX_CONNECTIONS: usize = 16;

const RESERVED_SEND_TYPES: &[&str] = &[
    "hello", "pair-response", "status-key", "ble-error", "ble-session", "ble-pong",
];
const RESERVED_EVENTS: &[&str] = &["terminal", "ssh", "liveState"];

#[derive(Debug, Clone)]
pub struct RpcError {
    pub code: i32,
    pub message: String,
    pub data: Option<Value>,
}

impl RpcError {
    pub fn new(code: i32, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            data: None,
        }
    }

    pub fn busy(reason: &str) -> Self {
        Self {
            code: -32001,
            message: format!("Device is busy: {reason}"),
            data: Some(json!({ "reason": reason })),
        }
    }

    pub fn to_value(&self) -> Value {
        let mut m = Map::new();
        m.insert("code".into(), json!(self.code));
        m.insert("message".into(), json!(self.message));
        if let Some(ref d) = self.data {
            m.insert("data".into(), d.clone());
        }
        Value::Object(m)
    }
}

struct PendingCall {
    reply: Mutex<Option<Value>>,
    cv: Condvar,
}

struct Conn {
    id: u64,
    writer: Mutex<UnixStream>,
    closed: AtomicBool,
    ready: Mutex<bool>,
    name: Mutex<Option<String>>,
    version: Mutex<String>,
    methods: Mutex<HashSet<String>>,
    read_methods: Mutex<HashSet<String>>,
    state: Mutex<Map<String, Value>>,
    busy: Mutex<Option<String>>,
    leds: Mutex<Option<[[u8; 3]; 8]>>,
    events: Mutex<HashSet<String>>,
    pending: Mutex<HashMap<u64, Arc<PendingCall>>>,
}

impl Conn {
    fn send(&self, msg: &Value) -> bool {
        if self.closed.load(Ordering::Relaxed) {
            return false;
        }
        let mut line = serde_json::to_vec(msg).unwrap();
        line.push(b'\n');
        let Ok(mut w) = self.writer.lock() else {
            return false;
        };
        w.write_all(&line).is_ok()
    }

    fn close(&self) {
        if self.closed.swap(true, Ordering::SeqCst) {
            return;
        }
        if let Ok(w) = self.writer.lock() {
            let _ = w.shutdown(std::net::Shutdown::Both);
        }
        if let Ok(pend) = self.pending.lock() {
            for p in pend.values() {
                p.cv.notify_all();
            }
        }
    }
}

pub type PeerSenderFn = Arc<dyn Fn(&str, Value) + Send + Sync>;
pub type OnBusyFn = Arc<dyn Fn() + Send + Sync>;

pub struct ProgramBridge {
    identity: Arc<RootIdentity>,
    conns: Mutex<Vec<Arc<Conn>>>,
    next_id: AtomicU64,
    led_owner_id: AtomicU64,
    peer_sender: Mutex<Option<PeerSenderFn>>,
    on_busy_change: Mutex<Option<OnBusyFn>>,
}

fn valid_manifest_chars(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= 512
        && path.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'/' | b'-'))
}

fn validate_manifest_under(raw: &str, allowed_root: &Path) -> Result<String, (i32, String)> {
    if !valid_manifest_chars(raw) || !raw.ends_with("/vamos.json") {
        return Err((-32602, "Invalid manifest path".into()));
    }
    let p = Path::new(raw);
    if !p.is_absolute()
        || p.components()
            .any(|c| matches!(c, Component::ParentDir | Component::CurDir))
    {
        return Err((-32602, "Invalid manifest path".into()));
    }
    let canonical_root = fs::canonicalize(allowed_root)
        .map_err(|_| (-32000, "Data directory is unavailable".to_string()))?;
    let canonical = fs::canonicalize(p)
        .map_err(|_| (-32602, "Manifest file not found".to_string()))?;
    if !canonical.starts_with(&canonical_root)
        || canonical.file_name().and_then(|n| n.to_str()) != Some("vamos.json")
        || !canonical.is_file()
    {
        return Err((-32602, "Manifest must reside under /data and be named vamos.json".into()));
    }
    let out = canonical
        .to_str()
        .ok_or_else(|| (-32602, "Invalid UTF-8 manifest path".to_string()))?
        .to_string();
    if !valid_manifest_chars(&out) {
        return Err((-32602, "Invalid manifest path".into()));
    }
    Ok(out)
}

fn parse_local_video_params(params: &Value) -> Result<(String, String, String), (i32, String)> {
    let Some(obj) = params.as_object() else {
        return Err((-32602, "localVideo params must be an object".into()));
    };
    let owner = obj
        .get("owner")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let action = obj
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let lease = obj
        .get("lease")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let safe_str = |s: &str, max_len: usize| {
        s.len() <= max_len && s.bytes().all(|b| (0x20..=0x7e).contains(&b))
    };
    if owner.is_empty() || !safe_str(&owner, 128) {
        return Err((-32602, "Invalid localVideo owner".into()));
    }
    if !matches!(action.as_str(), "start" | "renew" | "stop" | "check") {
        return Err((-32602, "Invalid localVideo action".into()));
    }
    if !safe_str(&lease, 128) {
        return Err((-32602, "Invalid localVideo lease".into()));
    }
    Ok((owner, action, lease))
}

impl ProgramBridge {
    pub fn new(identity: Arc<RootIdentity>) -> Self {
        Self {
            identity,
            conns: Mutex::new(Vec::new()),
            next_id: AtomicU64::new(1),
            led_owner_id: AtomicU64::new(0),
            peer_sender: Mutex::new(None),
            on_busy_change: Mutex::new(None),
        }
    }

    pub fn set_peer_sender(&self, f: PeerSenderFn) {
        *self.peer_sender.lock().unwrap() = Some(f);
    }

    pub fn set_on_busy_change(&self, f: OnBusyFn) {
        *self.on_busy_change.lock().unwrap() = Some(f);
    }

    fn active_conns(&self) -> Vec<Arc<Conn>> {
        self.conns
            .lock()
            .unwrap()
            .iter()
            .filter(|c| !c.closed.load(Ordering::Relaxed))
            .cloned()
            .collect()
    }

    pub fn info(&self, role: Option<&str>) -> Option<(String, String, Vec<String>)> {
        let named: Vec<Arc<Conn>> = self
            .active_conns()
            .into_iter()
            .filter(|c| c.name.lock().unwrap().is_some())
            .collect();
        if named.is_empty() {
            return None;
        }
        let mut all_methods: HashSet<String> = HashSet::new();
        for c in &named {
            let src = if role == Some("read") {
                c.read_methods.lock().unwrap().clone()
            } else {
                c.methods.lock().unwrap().clone()
            };
            all_methods.extend(src);
        }
        let primary = named
            .iter()
            .find(|c| !c.methods.lock().unwrap().is_empty())
            .unwrap_or(&named[0]);
        let name = primary.name.lock().unwrap().clone().unwrap_or_default();
        let ver = primary.version.lock().unwrap().clone();
        let mut mlist: Vec<String> = all_methods.into_iter().collect();
        mlist.sort();
        Some((name, ver, mlist))
    }

    pub fn provides(&self, method: &str) -> bool {
        self.active_conns()
            .iter()
            .any(|c| c.methods.lock().unwrap().contains(method))
    }

    pub fn call(
        &self,
        sender: &str,
        role: &str,
        transport: &str,
        method: &str,
        params: Value,
    ) -> Result<Value, RpcError> {
        let provider = self
            .active_conns()
            .into_iter()
            .find(|c| c.methods.lock().unwrap().contains(method))
            .ok_or_else(|| RpcError::new(-32601, "Method not available: no program provides it"))?;

        if role != "write" && !provider.read_methods.lock().unwrap().contains(method) {
            return Err(RpcError::new(-32005, "This app's role does not allow this method"));
        }

        let call_id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let pending = Arc::new(PendingCall {
            reply: Mutex::new(None),
            cv: Condvar::new(),
        });
        provider.pending.lock().unwrap().insert(call_id, Arc::clone(&pending));

        let ok = provider.send(&json!({
            "type": "call",
            "id": call_id,
            "sender": sender,
            "role": role,
            "transport": transport,
            "method": method,
            "params": params,
        }));
        if !ok {
            provider.pending.lock().unwrap().remove(&call_id);
            return Err(RpcError::new(-32000, "The program did not answer"));
        }

        let deadline = Instant::now() + CALL_TIMEOUT;
        let mut guard = pending.reply.lock().unwrap();
        while guard.is_none() && !provider.closed.load(Ordering::Relaxed) {
            let rem = deadline.saturating_duration_since(Instant::now());
            if rem.is_zero() {
                break;
            }
            let (g, _) = pending.cv.wait_timeout(guard, rem).unwrap();
            guard = g;
        }
        let reply = guard.take();
        drop(guard);
        provider.pending.lock().unwrap().remove(&call_id);

        let Some(rep) = reply else {
            return Err(RpcError::new(-32000, "The program did not answer"));
        };
        if let Some(err) = rep.get("error") {
            let code = err.get("code").and_then(Value::as_i64).unwrap_or(-32000) as i32;
            let message = err
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("Program error")
                .to_string();
            return Err(RpcError {
                code,
                message,
                data: err.get("data").cloned(),
            });
        }
        Ok(rep.get("result").cloned().unwrap_or(Value::Null))
    }

    pub fn merged_state(&self) -> Map<String, Value> {
        let mut out = Map::new();
        for c in self.active_conns() {
            for (k, v) in c.state.lock().unwrap().iter() {
                out.insert(k.clone(), v.clone());
            }
        }
        out
    }

    pub fn busy(&self) -> Option<String> {
        for c in self.active_conns() {
            if let Some(ref r) = *c.busy.lock().unwrap() {
                return Some(r.clone());
            }
        }
        None
    }

    pub fn require_idle(&self) -> Result<(), RpcError> {
        if let Some(reason) = self.busy() {
            return Err(RpcError::busy(&reason));
        }
        Ok(())
    }

    pub fn emit_button(&self, action: &str, started: f64) {
        let msg = json!({ "type": "button", "action": action, "started": started });
        for c in self.active_conns() {
            if c.events.lock().unwrap().contains("button") {
                if !c.send(&msg) {
                    c.close();
                }
            }
        }
    }

    fn sync_leds_to_lightd(&self) {
        let active = self.active_conns();
        let owner_id = self.led_owner_id.load(Ordering::Relaxed);
        let chosen = active
            .iter()
            .find(|c| c.id == owner_id && c.leds.lock().unwrap().is_some())
            .or_else(|| active.iter().find(|c| c.leds.lock().unwrap().is_some()));
        if let Some(c) = chosen {
            if let Some(colors) = *c.leds.lock().unwrap() {
                set_lightd_program_rgb(&colors);
                return;
            }
        }
        clear_lightd_program_rgb();
    }

    fn update_busy_file(&self) {
        let busy_path = run_root().join("busy");
        match self.busy() {
            None => {
                let _ = fs::remove_file(&busy_path);
            }
            Some(reason) => {
                let _ = atomic_write(&busy_path, reason.as_bytes(), 0o644);
            }
        }
        if let Some(cb) = self.on_busy_change.lock().unwrap().clone() {
            cb();
        }
    }

    fn handle_system_request(
        &self,
        conn: &Arc<Conn>,
        req_id: i64,
        method: &str,
        params: &Value,
    ) -> Option<Result<Value, (i32, String)>> {
        match method {
            "reboot" | "poweroff" => {
                if let Some(reason) = self.busy() {
                    return Some(Err((-32001, format!("Device is busy: {reason}"))));
                }
                let bin = if method == "reboot" {
                    "/usr/local/sbin/reboot"
                } else {
                    "/usr/local/sbin/poweroff"
                };
                match Command::new("sudo")
                    .args(["-n", bin])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
                {
                    Ok(_) => Some(Ok(json!({ "ok": true }))),
                    Err(e) => Some(Err((-32000, format!("{method} failed: {e}")))),
                }
            }
            "localVideo" => {
                let (owner, action, lease) = match parse_local_video_params(params) {
                    Ok(v) => v,
                    Err(e) => return Some(Err(e)),
                };
                let mut child = match Command::new("sudo")
                    .args(["-n", "/usr/bin/vamos-local-video"])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::piped())
                    .spawn()
                {
                    Ok(c) => c,
                    Err(e) => return Some(Err((-32000, format!("The device hotspot failed: {e}")))),
                };
                if let Some(mut stdin) = child.stdin.take() {
                    let payload = json!({ "owner": owner, "action": action, "lease": lease });
                    let _ = writeln!(stdin, "{payload}");
                }
                let out = match child.wait_with_output() {
                    Ok(o) => o,
                    Err(e) => return Some(Err((-32000, format!("The device hotspot failed: {e}")))),
                };
                let parsed: Value = match serde_json::from_slice(&out.stdout) {
                    Ok(v) => v,
                    Err(_) => {
                        let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
                        let msg = if stderr.is_empty() {
                            "The device hotspot did not respond".to_string()
                        } else {
                            stderr
                        };
                        return Some(Err((-32000, msg)));
                    }
                };
                if !out.status.success() || parsed.get("error").is_some() {
                    let msg = parsed
                        .get("error")
                        .and_then(Value::as_str)
                        .unwrap_or("The device hotspot failed")
                        .to_string();
                    return Some(Err((-32000, msg)));
                }
                Some(Ok(parsed))
            }
            "osUpdate" => {
                if let Some(reason) = self.busy() {
                    return Some(Err((-32001, format!("Device is busy: {reason}"))));
                }
                let Some(obj) = params.as_object() else {
                    return Some(Err((-32602, "osUpdate params must be an object".into())));
                };
                let action = obj.get("action").and_then(Value::as_str).unwrap_or("");
                match action {
                    "activate" => {
                        let out = match Command::new("sudo")
                            .args(["-n", "/usr/bin/vamos-update", "activate"])
                            .output()
                        {
                            Ok(o) => o,
                            Err(e) => return Some(Err((-32000, format!("vamos-update activate failed: {e}")))),
                        };
                        let mut combined = String::from_utf8_lossy(&out.stdout).into_owned();
                        let err_s = String::from_utf8_lossy(&out.stderr);
                        if !err_s.is_empty() {
                            combined.push_str(&err_s);
                        }
                        if !out.status.success() {
                            let msg = combined.trim().to_string();
                            return Some(Err((
                                -32000,
                                if msg.is_empty() {
                                    "vamos-update activate failed".into()
                                } else {
                                    msg
                                },
                            )));
                        }
                        Some(Ok(json!({ "output": combined })))
                    }
                    "install" => {
                        let raw_manifest = obj.get("manifest").and_then(Value::as_str).unwrap_or("");
                        let manifest = match validate_manifest_under(raw_manifest, Path::new("/data")) {
                            Ok(m) => m,
                            Err(e) => return Some(Err(e)),
                        };
                        let mut child = match Command::new("sudo")
                            .args([
                                "-n",
                                "/usr/bin/vamos-update",
                                "install",
                                &manifest,
                                "--defer-activation",
                            ])
                            .stdin(Stdio::null())
                            .stdout(Stdio::piped())
                            .stderr(Stdio::piped())
                            .spawn()
                        {
                            Ok(c) => c,
                            Err(e) => return Some(Err((-32000, format!("vamos-update install failed: {e}")))),
                        };
                        let stdout = child.stdout.take();
                        let stderr = child.stderr.take();
                        let output_buf = Arc::new(Mutex::new(String::new()));

                        let err_thread = stderr.map(|se| {
                            let conn_c = Arc::clone(conn);
                            let buf_c = Arc::clone(&output_buf);
                            thread::spawn(move || {
                                let mut r = BufReader::new(se);
                                let mut line = String::new();
                                while r.read_line(&mut line).unwrap_or(0) > 0 {
                                    buf_c.lock().unwrap().push_str(&line);
                                    let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                                    conn_c.send(&json!({
                                        "type": "progress",
                                        "id": req_id,
                                        "line": trimmed,
                                    }));
                                    line.clear();
                                }
                            })
                        });

                        if let Some(so) = stdout {
                            let mut r = BufReader::new(so);
                            let mut line = String::new();
                            while r.read_line(&mut line).unwrap_or(0) > 0 {
                                output_buf.lock().unwrap().push_str(&line);
                                let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                                conn.send(&json!({
                                    "type": "progress",
                                    "id": req_id,
                                    "line": trimmed,
                                }));
                                line.clear();
                            }
                        }
                        if let Some(h) = err_thread {
                            let _ = h.join();
                        }
                        let status = match child.wait() {
                            Ok(s) => s,
                            Err(e) => return Some(Err((-32000, format!("vamos-update install failed: {e}")))),
                        };
                        let combined = output_buf.lock().unwrap().clone();
                        if !status.success() {
                            let msg = combined.trim().to_string();
                            return Some(Err((
                                -32000,
                                if msg.is_empty() {
                                    "vamos-update install failed".into()
                                } else {
                                    msg
                                },
                            )));
                        }
                        Some(Ok(json!({ "output": combined })))
                    }
                    _ => Some(Err((-32602, "Invalid osUpdate action".into()))),
                }
            }
            _ => None,
        }
    }

    fn handle_message(&self, conn: &Arc<Conn>, msg: Value) -> Result<(), String> {
        let obj = msg.as_object().ok_or("A message must be a JSON object")?;
        let kind = obj.get("type").and_then(Value::as_str).unwrap_or("");
        if kind == "hello" {
            if obj.get("protocol").and_then(Value::as_u64) != Some(PROTOCOL) {
                return Err(format!("Unsupported program protocol; VamOS speaks protocol {PROTOCOL}"));
            }
            let methods: HashSet<String> = obj
                .get("methods")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|v| v.as_str().map(ToString::to_string)).collect())
                .unwrap_or_default();
            let read_methods: HashSet<String> = obj
                .get("readMethods")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|v| v.as_str().map(ToString::to_string)).collect())
                .unwrap_or_default();
            if !read_methods.is_subset(&methods) {
                return Err("readMethods must be a subset of methods".into());
            }
            let name = obj
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("program")
                .chars()
                .take(64)
                .collect::<String>();
            let version = obj
                .get("version")
                .and_then(Value::as_str)
                .unwrap_or("")
                .chars()
                .take(128)
                .collect::<String>();
            *conn.name.lock().unwrap() = Some(name);
            *conn.version.lock().unwrap() = version;
            *conn.methods.lock().unwrap() = methods;
            *conn.read_methods.lock().unwrap() = read_methods;
            *conn.ready.lock().unwrap() = true;
            conn.send(&json!({
                "type": "hello",
                "protocol": PROTOCOL,
                "device": {
                    "identity": self.identity.identity(),
                    "signingKey": b64(self.identity.signing_public_bytes()),
                    "storageKey": b64(&self.identity.storage_public_bytes()),
                }
            }));
            return Ok(());
        }
        if !*conn.ready.lock().unwrap() {
            return Err("Send hello first".into());
        }
        match kind {
            "request" => {
                let req_id = obj.get("id").and_then(Value::as_i64).ok_or("A request needs an integer id")?;
                let method = obj.get("method").and_then(Value::as_str).unwrap_or("");
                let params = obj.get("params").cloned().unwrap_or(Value::Null);
                let result = self
                    .handle_system_request(conn, req_id, method, &params)
                    .unwrap_or_else(|| handle_key_request(&self.identity, method, &params));
                let reply = match result {
                    Ok(res) => json!({ "type": "reply", "id": req_id, "result": res }),
                    Err((code, message)) => json!({ "type": "reply", "id": req_id, "error": { "code": code, "message": message } }),
                };
                conn.send(&reply);
            }
            "result" => {
                if let Some(id) = obj.get("id").and_then(Value::as_u64) {
                    if let Some(p) = conn.pending.lock().unwrap().get(&id).cloned() {
                        *p.reply.lock().unwrap() = Some(msg);
                        p.cv.notify_all();
                    }
                }
            }
            "state" => {
                if let Some(st) = obj.get("state").and_then(Value::as_object) {
                    *conn.state.lock().unwrap() = st.clone();
                }
            }
            "send" => {
                let to = obj.get("to").and_then(Value::as_str).unwrap_or("");
                let body = obj.get("body").cloned().unwrap_or(Value::Null);
                if is_identity(to) && body.is_object() {
                    let btype = body.get("type").and_then(Value::as_str).unwrap_or("");
                    let ename = body.get("name").and_then(Value::as_str).unwrap_or("");
                    if !RESERVED_SEND_TYPES.contains(&btype)
                        && !(btype == "event" && RESERVED_EVENTS.contains(&ename))
                    {
                        if let Some(sender) = self.peer_sender.lock().unwrap().clone() {
                            sender(to, body);
                        }
                    }
                }
            }
            "busy" => {
                let is_busy = obj.get("busy").and_then(Value::as_bool).unwrap_or(false);
                let reason = if is_busy {
                    Some(
                        obj.get("reason")
                            .and_then(Value::as_str)
                            .unwrap_or("busy")
                            .chars()
                            .take(80)
                            .collect::<String>(),
                    )
                } else {
                    None
                };
                *conn.busy.lock().unwrap() = reason;
                self.update_busy_file();
            }
            "leds" => {
                let colors = obj.get("colors");
                if colors.is_none() || colors == Some(&Value::Null) {
                    *conn.leds.lock().unwrap() = None;
                } else if let Some(arr) = colors.and_then(Value::as_array) {
                    if arr.len() == 8 {
                        let mut parsed = [[0u8; 3]; 8];
                        let mut ok = true;
                        for (i, item) in arr.iter().enumerate() {
                            if let Some(rgb) = item.as_array() {
                                if rgb.len() == 3 {
                                    for c in 0..3 {
                                        if let Some(v) = rgb[c].as_f64() {
                                            parsed[i][c] = v.clamp(0.0, 255.0).round() as u8;
                                        } else {
                                            ok = false;
                                        }
                                    }
                                    continue;
                                }
                            }
                            ok = false;
                        }
                        if ok {
                            *conn.leds.lock().unwrap() = Some(parsed);
                            self.led_owner_id.store(conn.id, Ordering::Relaxed);
                        }
                    }
                }
                self.sync_leds_to_lightd();
            }
            "subscribe" => {
                if let Some(evs) = obj.get("events").and_then(Value::as_array) {
                    let set: HashSet<String> = evs
                        .iter()
                        .filter_map(|v| v.as_str().map(ToString::to_string))
                        .collect();
                    *conn.events.lock().unwrap() = set;
                }
            }
            _ => {}
        }
        Ok(())
    }

    pub fn serve(self: Arc<Self>, stop: Arc<AtomicBool>) {
        let sock_path: PathBuf = run_root().join("vamosd.sock");
        let listener = match bind_unix_listener(&sock_path, 0o660, Some("vamos")) {
            Ok(l) => l,
            Err(e) => {
                eprintln!("vamosd: program socket bind failed: {e}");
                return;
            }
        };
        let _ = listener.set_nonblocking(true);
        self.update_busy_file();

        let mut pfd = libc::pollfd {
            fd: listener.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        while !stop.load(Ordering::Relaxed) {
            let ready = unsafe { libc::poll(&mut pfd, 1, 250) };
            if ready <= 0 {
                continue;
            }
            loop {
                match listener.accept() {
                    Ok((stream, _)) => {
                        let _ = stream.set_nonblocking(false);
                        let Ok(w_clone) = stream.try_clone() else {
                            continue;
                        };
                        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
                        let conn = Arc::new(Conn {
                            id,
                            writer: Mutex::new(w_clone),
                            closed: AtomicBool::new(false),
                            ready: Mutex::new(false),
                            name: Mutex::new(None),
                            version: Mutex::new(String::new()),
                            methods: Mutex::new(HashSet::new()),
                            read_methods: Mutex::new(HashSet::new()),
                            state: Mutex::new(Map::new()),
                            busy: Mutex::new(None),
                            leds: Mutex::new(None),
                            events: Mutex::new(HashSet::new()),
                            pending: Mutex::new(HashMap::new()),
                        });
                        {
                            let mut guard = self.conns.lock().unwrap();
                            guard.retain(|c| !c.closed.load(Ordering::Relaxed));
                            if guard.len() >= MAX_CONNECTIONS {
                                conn.close();
                                continue;
                            }
                            guard.push(Arc::clone(&conn));
                        }
                        let bridge = Arc::clone(&self);
                        thread::spawn(move || {
                            let mut reader = BufReader::new(stream);
                            let mut line = String::new();
                            loop {
                                line.clear();
                                match reader.read_line(&mut line) {
                                    Ok(0) | Err(_) => break,
                                    Ok(n) => {
                                        if n > MAX_LINE_BYTES {
                                            break;
                                        }
                                        let trimmed = line.trim();
                                        if trimmed.is_empty() {
                                            continue;
                                        }
                                        if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
                                            if let Err(err_msg) = bridge.handle_message(&conn, val) {
                                                conn.send(&json!({
                                                    "type": "error",
                                                    "error": { "code": -32600, "message": err_msg }
                                                }));
                                                break;
                                            }
                                        }
                                    }
                                }
                            }
                            let had_leds = conn.leds.lock().unwrap().is_some();
                            conn.close();
                            bridge.conns.lock().unwrap().retain(|c| c.id != conn.id);
                            bridge.update_busy_file();
                            if had_leds {
                                bridge.sync_leds_to_lightd();
                            }
                        });
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                    Err(_) => break,
                }
            }
        }
        let _ = fs::remove_file(&sock_path);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manifest_path_validation() {
        let dir = std::env::temp_dir().join(format!("vamosd-manifest-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let nested = dir.join("safe_staging/staging/openpilot/system/hardware/v0");
        fs::create_dir_all(&nested).unwrap();
        let manifest = nested.join("vamos.json");
        fs::write(&manifest, "{}").unwrap();
        let outside = std::env::temp_dir().join(format!("vamosd-outside-{}.json", std::process::id()));
        fs::write(&outside, "{}").unwrap();
        let link = nested.join("link");
        let _ = fs::create_dir_all(&link);
        let escaped = link.join("vamos.json");
        std::os::unix::fs::symlink(&outside, &escaped).unwrap();

        let ok = validate_manifest_under(manifest.to_str().unwrap(), &dir).unwrap();
        assert!(ok.ends_with("/vamos.json"));

        // Reject traversal, wrong filename, spaces, and symlinks escaping root
        assert!(validate_manifest_under("/data/../etc/vamos.json", &dir).is_err());
        assert!(validate_manifest_under(nested.join("other.json").to_str().unwrap(), &dir).is_err());
        assert!(validate_manifest_under("/data/has space/vamos.json", &dir).is_err());
        assert!(validate_manifest_under(escaped.to_str().unwrap(), &dir).is_err());

        let _ = fs::remove_dir_all(&dir);
        let _ = fs::remove_file(&outside);
    }

    #[test]
    fn local_video_param_validation() {
        assert!(parse_local_video_params(&json!({
            "owner": "peer1",
            "action": "start",
            "lease": ""
        }))
        .is_ok());
        assert!(parse_local_video_params(&json!({
            "owner": "peer1",
            "action": "check",
            "lease": "0123456789abcdef"
        }))
        .is_ok());
        assert!(parse_local_video_params(&json!({
            "owner": "",
            "action": "start"
        }))
        .is_err());
        assert!(parse_local_video_params(&json!({
            "owner": "peer1\n",
            "action": "start"
        }))
        .is_err());
        assert!(parse_local_video_params(&json!({
            "owner": "peer1",
            "action": "exec"
        }))
        .is_err());
    }
}
