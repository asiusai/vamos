//! Stack Socket v1 (`/run/vamos/vamosd/vamosd.sock`): connects installed user programs
//! (such as openpilot `appd.py`) for app RPC forwarding, live state merge, busy lock,
//! LED colors (forwarded to `lightd`), button events, and purpose-bound device key operations.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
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
                let reply = match handle_key_request(&self.identity, method, &params) {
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
