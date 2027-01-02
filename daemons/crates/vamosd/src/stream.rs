//! Flow-controlled byte streams (`terminal` over PTY and `ssh` over `127.0.0.1:22`).

use std::collections::{HashMap, HashSet, VecDeque};
use std::fs;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::STANDARD as B64_STD;
use base64::Engine;
use serde_json::{json, Value};
use vamos_ipc::clock::monotonic_ms;

use crate::auth::app_permissions;
use crate::pqc::{hex_encode, sha256};
use crate::program::ProgramBridge;
use crate::settings::{get_bool, get_str, put_setting};

const TERMINAL_CHUNK: usize = 4 * 1024;
const TERMINAL_WINDOW: usize = 64 * 1024;
const SSH_CHUNK: usize = 32 * 1024;
const SSH_WINDOW: usize = 384 * 1024;
const SSH_RATE_BPS: f64 = 2.0 * 1024.0 * 1024.0;
const TERMINAL_TIMEOUT_S: u64 = 30 * 60;

pub type StreamSendFn = Arc<dyn Fn(Value) + Send + Sync>;

struct FlowState {
    in_flight: usize,
    unacked: usize,
    write_q: VecDeque<Option<Vec<u8>>>,
    closed: bool,
}

pub struct ByteStream {
    pub session_id: String,
    chunk: usize,
    window: usize,
    send: StreamSendFn,
    flow: Arc<(Mutex<FlowState>, Condvar)>,
    on_close_io: Mutex<Option<Box<dyn FnOnce() -> Option<i32> + Send>>>,
}

impl ByteStream {
    pub fn start(
        session_id: String,
        chunk: usize,
        window: usize,
        send: StreamSendFn,
        mut read_fn: Box<dyn FnMut(usize) -> Option<Vec<u8>> + Send>,
        mut write_fn: Box<dyn FnMut(&[u8]) -> bool + Send>,
        close_io: Box<dyn FnOnce() -> Option<i32> + Send>,
        keep_open: Box<dyn Fn() -> bool + Send>,
        rate_bps: Option<f64>,
        on_done: Box<dyn FnOnce() + Send>,
    ) -> Arc<Self> {
        let flow = Arc::new((
            Mutex::new(FlowState {
                in_flight: 0,
                unacked: 0,
                write_q: VecDeque::new(),
                closed: false,
            }),
            Condvar::new(),
        ));
        let st = Arc::new(Self {
            session_id: session_id.clone(),
            chunk,
            window,
            send: Arc::clone(&send),
            flow: Arc::clone(&flow),
            on_close_io: Mutex::new(Some(close_io)),
        });

        // Writer thread
        let w_st = Arc::clone(&st);
        let w_flow = Arc::clone(&flow);
        thread::spawn(move || {
            loop {
                let mut batch = Vec::new();
                {
                    let mut g = w_flow.0.lock().unwrap();
                    while g.write_q.is_empty() && !g.closed {
                        g = w_flow.1.wait(g).unwrap();
                    }
                    while let Some(item) = g.write_q.pop_front() {
                        match item {
                            Some(bytes) => batch.push(bytes),
                            None => {
                                g.closed = true;
                                break;
                            }
                        }
                    }
                }
                if !batch.is_empty() {
                    let mut acked = 0usize;
                    let mut ok = true;
                    for chunk in batch {
                        if !write_fn(&chunk) {
                            ok = false;
                            break;
                        }
                        acked += chunk.len();
                    }
                    if !ok {
                        w_st.close(true);
                        break;
                    }
                    if acked > 0 {
                        let closed = {
                            let mut g = w_flow.0.lock().unwrap();
                            g.unacked = g.unacked.saturating_sub(acked);
                            g.closed
                        };
                        if !closed {
                            w_st.emit("ack", json!({ "bytes": acked }));
                        }
                    }
                }
                if w_flow.0.lock().unwrap().closed {
                    break;
                }
            }
        });

        // Reader thread
        let r_st = Arc::clone(&st);
        let r_flow = Arc::clone(&flow);
        thread::spawn(move || {
            let mut tokens = window as f64;
            let mut last_t = Instant::now();
            while keep_open() {
                let room = {
                    let mut g = r_flow.0.lock().unwrap();
                    while !g.closed && g.in_flight >= window {
                        let (ng, _) = r_flow.1.wait_timeout(g, Duration::from_secs(1)).unwrap();
                        g = ng;
                    }
                    if g.closed {
                        break;
                    }
                    chunk.min(window - g.in_flight)
                };
                match read_fn(room) {
                    None => continue, // timeout, re-check keep_open
                    Some(data) if data.is_empty() => break, // EOF
                    Some(data) => {
                        if let Some(rate) = rate_bps {
                            loop {
                                let now = Instant::now();
                                tokens = (tokens + now.duration_since(last_t).as_secs_f64() * rate)
                                    .min(window as f64);
                                last_t = now;
                                if tokens >= data.len() as f64 {
                                    tokens -= data.len() as f64;
                                    break;
                                }
                                let wait = (data.len() as f64 - tokens) / rate;
                                thread::sleep(Duration::from_secs_f64(wait.min(0.2)));
                            }
                        }
                        {
                            let mut g = r_flow.0.lock().unwrap();
                            if g.closed {
                                break;
                            }
                            g.in_flight += data.len();
                        }
                        r_st.emit("data", json!({ "data": B64_STD.encode(&data) }));
                    }
                }
            }
            r_st.close(true);
            on_done();
        });

        st
    }

    pub fn emit(&self, action: &str, extra: Value) {
        let mut map = extra.as_object().cloned().unwrap_or_default();
        map.insert("action".into(), json!(action));
        map.insert("sessionId".into(), json!(self.session_id));
        (self.send)(Value::Object(map));
    }

    pub fn push_data(&self, b64_str: &str) -> Result<(), String> {
        if b64_str.len() > ((self.chunk + 2) / 3) * 4 {
            return Err("Invalid stream data".into());
        }
        let data = B64_STD.decode(b64_str.as_bytes()).map_err(|_| "Invalid stream data")?;
        if data.is_empty() || data.len() > self.chunk {
            return Err("Invalid stream data".into());
        }
        let mut g = self.flow.0.lock().unwrap();
        if g.closed {
            return Ok(());
        }
        if g.unacked + data.len() > self.window {
            return Err("Stream window exceeded".into());
        }
        g.unacked += data.len();
        g.write_q.push_back(Some(data));
        self.flow.1.notify_all();
        Ok(())
    }

    pub fn ack(&self, bytes: usize) -> Result<(), String> {
        let mut g = self.flow.0.lock().unwrap();
        if bytes == 0 || bytes > g.in_flight {
            return Err("Invalid stream acknowledgement".into());
        }
        g.in_flight -= bytes;
        self.flow.1.notify_all();
        Ok(())
    }

    pub fn close(&self, notify: bool) {
        {
            let mut g = self.flow.0.lock().unwrap();
            if g.closed {
                return;
            }
            g.closed = true;
            g.write_q.push_back(None);
            self.flow.1.notify_all();
        }
        let exit_code = self.on_close_io.lock().unwrap().take().and_then(|f| f());
        if notify {
            let mut extra = serde_json::Map::new();
            if let Some(c) = exit_code {
                extra.insert("exitCode".into(), json!(c));
            }
            self.emit("close", Value::Object(extra));
        }
    }
}

// ---- Terminal Manager (PTY owner shell as `vamos`) ----

static OPEN_TERMINAL_COUNT: AtomicUsize = AtomicUsize::new(0);

struct TermEntry {
    stream: Arc<ByteStream>,
    identity: String,
    master_fd: i32,
    closed_flag: Arc<AtomicBool>,
}

pub struct TerminalManager {
    program: Arc<ProgramBridge>,
    send_peer: Arc<dyn Fn(&str, Value) + Send + Sync>,
    sessions: Arc<Mutex<HashMap<String, TermEntry>>>,
}

impl TerminalManager {
    pub fn new(program: Arc<ProgramBridge>, send_peer: Arc<dyn Fn(&str, Value) + Send + Sync>) -> Self {
        Self {
            program,
            send_peer,
            sessions: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    fn send_term(&self, peer: &str, payload: Value) {
        (self.send_peer)(peer, json!({ "type": "event", "name": "terminal", "payload": payload }));
    }

    pub fn handle(&self, peer: &str, payload: &Value, identity: &str) {
        let Some(obj) = payload.as_object() else {
            return;
        };
        let action = obj.get("action").and_then(Value::as_str).unwrap_or("");
        let sid = obj.get("sessionId").and_then(Value::as_str).unwrap_or("");
        if sid.is_empty()
            || sid.len() > 64
            || !sid.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return;
        }
        if let Err(err) = self.handle_inner(peer, action, sid, obj, identity) {
            self.send_term(peer, json!({ "action": "error", "sessionId": sid, "error": err }));
        }
    }

    fn handle_inner(
        &self,
        peer: &str,
        action: &str,
        sid: &str,
        obj: &serde_json::Map<String, Value>,
        identity: &str,
    ) -> Result<(), String> {
        if action == "open" {
            if !app_permissions(identity).is_some_and(|p| p.write) {
                return Err("This app's role does not allow terminal access".into());
            }
            if let Some(reason) = self.program.busy() {
                return Err(format!("Device is busy: {reason}"));
            }
            let mut guard = self.sessions.lock().unwrap();
            if guard.contains_key(peer) {
                return Err("terminal session limit reached".into());
            }
            let cols = obj.get("cols").and_then(Value::as_u64).unwrap_or(80).clamp(1, 500) as u16;
            let rows = obj.get("rows").and_then(Value::as_u64).unwrap_or(24).clamp(1, 500) as u16;
            let (master, mut child) = spawn_owner_pty(cols, rows)?;
            let master_raw = master.as_raw_fd();
            let master_arc = Arc::new(Mutex::new(Some(master)));
            let closed_flag = Arc::new(AtomicBool::new(false));
            let deadline = Instant::now() + Duration::from_secs(TERMINAL_TIMEOUT_S);

            let prev = OPEN_TERMINAL_COUNT.fetch_add(1, Ordering::SeqCst);
            if prev == 0 {
                let _ = put_setting("AppTerminalEnabled", &Value::Bool(true));
            }

            let r_master = Arc::clone(&master_arc);
            let r_closed = Arc::clone(&closed_flag);
            let read_fn = Box::new(move |size: usize| -> Option<Vec<u8>> {
                if r_closed.load(Ordering::Relaxed) {
                    return Some(Vec::new());
                }
                let mut pfd = libc::pollfd { fd: master_raw, events: libc::POLLIN, revents: 0 };
                let r = unsafe { libc::poll(&mut pfd, 1, 250) };
                if r <= 0 {
                    return None;
                }
                let g = r_master.lock().unwrap();
                let Some(ref fd) = *g else { return Some(Vec::new()) };
                let mut buf = vec![0u8; size];
                let n = unsafe { libc::read(fd.as_raw_fd(), buf.as_mut_ptr() as *mut libc::c_void, buf.len()) };
                if n > 0 {
                    buf.truncate(n as usize);
                    Some(buf)
                } else if n < 0 && std::io::Error::last_os_error().kind() == std::io::ErrorKind::WouldBlock {
                    None
                } else {
                    Some(Vec::new())
                }
            });

            let w_master = Arc::clone(&master_arc);
            let w_closed = Arc::clone(&closed_flag);
            let write_fn = Box::new(move |data: &[u8]| -> bool {
                let mut off = 0;
                while off < data.len() {
                    if w_closed.load(Ordering::Relaxed) {
                        return false;
                    }
                    let n = {
                        let g = w_master.lock().unwrap();
                        let Some(ref fd) = *g else { return false };
                        unsafe {
                            libc::write(
                                fd.as_raw_fd(),
                                data[off..].as_ptr() as *const libc::c_void,
                                data.len() - off,
                            )
                        }
                    };
                    if n > 0 {
                        off += n as usize;
                    } else if n < 0 && std::io::Error::last_os_error().kind() == std::io::ErrorKind::WouldBlock {
                        let mut pfd = libc::pollfd { fd: master_raw, events: libc::POLLOUT, revents: 0 };
                        unsafe { libc::poll(&mut pfd, 1, 500); }
                    } else {
                        return false;
                    }
                }
                true
            });

            let c_master = Arc::clone(&master_arc);
            let c_closed = Arc::clone(&closed_flag);
            let close_io = Box::new(move || -> Option<i32> {
                c_closed.store(true, Ordering::SeqCst);
                *c_master.lock().unwrap() = None;
                let pid = child.id() as libc::pid_t;
                if child.try_wait().ok().flatten().is_none() {
                    unsafe { libc::kill(-pid, libc::SIGTERM); }
                    thread::sleep(Duration::from_millis(200));
                    if child.try_wait().ok().flatten().is_none() {
                        unsafe { libc::kill(-pid, libc::SIGKILL); }
                        let _ = child.wait();
                    }
                }
                child.try_wait().ok().flatten().and_then(|s| s.code())
            });

            let k_prog = Arc::clone(&self.program);
            let k_id = identity.to_string();
            let keep_open = Box::new(move || -> bool {
                Instant::now() < deadline
                    && get_bool("AppTerminalEnabled")
                    && k_prog.busy().is_none()
                    && app_permissions(&k_id).is_some_and(|p| p.write)
            });

            let peer_s = peer.to_string();
            let sp = Arc::clone(&self.send_peer);
            let send_fn: StreamSendFn = Arc::new(move |pl| {
                sp(&peer_s, json!({ "type": "event", "name": "terminal", "payload": pl }));
            });

            let done_sessions = Arc::clone(&self.sessions);
            let done_peer = peer.to_string();
            let on_done = Box::new(move || {
                done_sessions.lock().unwrap().remove(&done_peer);
                if OPEN_TERMINAL_COUNT.fetch_sub(1, Ordering::SeqCst) == 1 {
                    let _ = put_setting("AppTerminalEnabled", &Value::Bool(false));
                }
            });

            let stream = ByteStream::start(
                sid.to_string(),
                TERMINAL_CHUNK,
                TERMINAL_WINDOW,
                send_fn,
                read_fn,
                write_fn,
                close_io,
                keep_open,
                None,
                on_done,
            );
            stream.emit("opened", json!({}));
            guard.insert(
                peer.to_string(),
                TermEntry {
                    stream,
                    identity: identity.to_string(),
                    master_fd: master_raw,
                    closed_flag,
                },
            );
            return Ok(());
        }

        let entry_opt = {
            let g = self.sessions.lock().unwrap();
            g.get(peer).map(|e| {
                (Arc::clone(&e.stream), e.identity.clone(), e.master_fd, Arc::clone(&e.closed_flag))
            })
        };
        let Some((stream, eid, mfd, cflag)) = entry_opt else {
            return Err("terminal session not found".into());
        };
        if stream.session_id != sid {
            return Err("terminal session not found".into());
        }
        if action == "close" {
            stream.close(false);
            return Ok(());
        }
        if !app_permissions(&eid).is_some_and(|p| p.write) {
            stream.close(false);
            return Err("This app's role does not allow terminal access".into());
        }
        if let Some(reason) = self.program.busy() {
            stream.close(false);
            return Err(format!("Device is busy: {reason}. The terminal session was closed."));
        }
        match action {
            "data" => {
                let d = obj.get("data").and_then(Value::as_str).ok_or("Invalid stream data")?;
                if let Err(e) = stream.push_data(d) {
                    stream.close(true);
                    return Err(e);
                }
            }
            "ack" => {
                let b = obj.get("bytes").and_then(Value::as_u64).ok_or("Invalid ack")? as usize;
                if let Err(e) = stream.ack(b) {
                    stream.close(true);
                    return Err(e);
                }
            }
            "resize" => {
                if !cflag.load(Ordering::Relaxed) {
                    let cols = obj.get("cols").and_then(Value::as_u64).unwrap_or(80).clamp(1, 500) as u16;
                    let rows = obj.get("rows").and_then(Value::as_u64).unwrap_or(24).clamp(1, 500) as u16;
                    let ws = libc::winsize { ws_row: rows, ws_col: cols, ws_xpixel: 0, ws_ypixel: 0 };
                    unsafe { libc::ioctl(mfd, libc::TIOCSWINSZ as _, &ws); }
                }
            }
            "ping" => {}
            _ => return Err("unknown terminal action".into()),
        }
        Ok(())
    }

    pub fn close_peer(&self, peer: &str) {
        if let Some(e) = self.sessions.lock().unwrap().remove(peer) {
            e.stream.close(false);
        }
    }

    pub fn close_identity(&self, identity: &str) {
        let matches: Vec<Arc<ByteStream>> = self
            .sessions
            .lock()
            .unwrap()
            .values()
            .filter(|e| e.identity == identity)
            .map(|e| Arc::clone(&e.stream))
            .collect();
        for s in matches {
            s.close(false);
        }
    }

    pub fn close_all(&self) {
        let all: Vec<Arc<ByteStream>> = self
            .sessions
            .lock()
            .unwrap()
            .values()
            .map(|e| Arc::clone(&e.stream))
            .collect();
        for s in all {
            s.close(false);
        }
    }
}

fn spawn_owner_pty(cols: u16, rows: u16) -> Result<(OwnedFd, Child), String> {
    let mut master: libc::c_int = -1;
    let mut slave: libc::c_int = -1;
    let ws = libc::winsize { ws_row: rows, ws_col: cols, ws_xpixel: 0, ws_ypixel: 0 };
    if unsafe { libc::openpty(&mut master, &mut slave, std::ptr::null_mut(), std::ptr::null_mut(), &ws) } != 0 {
        return Err(format!("openpty failed: {}", std::io::Error::last_os_error()));
    }
    let master_fd = unsafe { OwnedFd::from_raw_fd(master) };
    let slave_fd = unsafe { OwnedFd::from_raw_fd(slave) };
    unsafe {
        let fl = libc::fcntl(master_fd.as_raw_fd(), libc::F_GETFL);
        libc::fcntl(master_fd.as_raw_fd(), libc::F_SETFL, fl | libc::O_NONBLOCK);
    }
    let s1 = unsafe { libc::dup(slave_fd.as_raw_fd()) };
    let s2 = unsafe { libc::dup(slave_fd.as_raw_fd()) };
    let child = Command::new("/usr/bin/setsid")
        .args(["-c", "sudo", "-n", "-u", "vamos", "-i"])
        .current_dir("/")
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("TERM", "xterm-256color")
        .env("LANG", "C.UTF-8")
        .stdin(unsafe { Stdio::from_raw_fd(slave_fd.as_raw_fd()) })
        .stdout(unsafe { Stdio::from_raw_fd(s1) })
        .stderr(unsafe { Stdio::from_raw_fd(s2) })
        .spawn()
        .map_err(|e| format!("spawn shell failed: {e}"))?;
    std::mem::forget(slave_fd); // ownership transferred to Stdio::from_raw_fd
    Ok((master_fd, child))
}

// ---- Remote SSH over Relay (`remote_ssh.py` parity) ----

pub fn ssh_key_id(line: &str) -> Option<String> {
    let mut parts = line.split_whitespace();
    let t = parts.next()?;
    let b = parts.next()?;
    Some(format!("{t} {b}"))
}

pub fn ssh_admission(key: &str) -> String {
    hex_encode(&sha256(format!("asius-ssh-v1\n{key}").as_bytes()))
}

pub fn current_ssh_keys() -> HashMap<String, String> {
    let mut map = HashMap::new();
    if !get_bool("SshEnabled") {
        return map;
    }
    if let Some(raw) = get_str("GithubSshKeys") {
        for line in raw.lines() {
            if let Some(kid) = ssh_key_id(line) {
                if map.len() < 32 {
                    map.insert(ssh_admission(&kid), kid);
                }
            }
        }
    }
    map
}

pub fn ssh_admissions() -> HashSet<String> {
    current_ssh_keys().into_keys().collect()
}

pub fn ssh_allows(key: &str) -> bool {
    current_ssh_keys().values().any(|k| k == key)
}

pub fn verify_ssh_sig(key: &str, device: &str, sid: &str, signature: &str) -> bool {
    if signature.is_empty() || signature.len() > 16_384 || !ssh_allows(key) {
        return false;
    }
    let dir = std::env::temp_dir().join(format!(
        "vamosd-ssh-{}-{}",
        std::process::id(),
        monotonic_ms() as u64
    ));
    if fs::create_dir_all(&dir).is_err() {
        return false;
    }
    let signers = dir.join("allowed_signers");
    let sig_file = dir.join("signature");
    let ok = (|| -> bool {
        if fs::write(&signers, format!("asius namespaces=\"asius-ssh\" {key}\n")).is_err() {
            return false;
        }
        if fs::write(&sig_file, signature).is_err() {
            return false;
        }
        let Ok(mut child) = Command::new("ssh-keygen")
            .args([
                "-Y",
                "verify",
                "-f",
                &signers.to_string_lossy(),
                "-I",
                "asius",
                "-n",
                "asius-ssh",
                "-s",
                &sig_file.to_string_lossy(),
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        else {
            return false;
        };
        if let Some(mut stdin) = child.stdin.take() {
            let msg = format!("asius-ssh-v1\n{device}\n{sid}");
            let _ = stdin.write_all(msg.as_bytes());
        }
        child.wait().is_ok_and(|s| s.success())
    })();
    let _ = fs::remove_dir_all(&dir);
    ok
}

pub struct RemoteSshManager {
    streams: Arc<Mutex<HashMap<String, (Arc<ByteStream>, String)>>>,
}

impl RemoteSshManager {
    pub fn new() -> Self {
        Self {
            streams: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn open_tunnel(
        &self,
        connection: &str,
        sid: &str,
        session_id: &str,
        key: String,
        send_fn: StreamSendFn,
    ) -> Result<(), String> {
        let mut g = self.streams.lock().unwrap();
        if g.contains_key(connection) {
            return Err("SSH stream already open".into());
        }
        let sock = TcpStream::connect_timeout(
            &"127.0.0.1:22".parse().unwrap(),
            Duration::from_secs(5),
        )
        .map_err(|e| format!("sshd unavailable: {e}"))?;
        let _ = sock.set_read_timeout(Some(Duration::from_secs(1)));
        let mut r_sock = sock.try_clone().map_err(|e| format!("{e}"))?;
        let mut w_sock = sock.try_clone().map_err(|e| format!("{e}"))?;

        let read_fn = Box::new(move |size: usize| -> Option<Vec<u8>> {
            let mut buf = vec![0u8; size];
            match r_sock.read(&mut buf) {
                Ok(n) => {
                    buf.truncate(n);
                    Some(buf)
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock || e.kind() == std::io::ErrorKind::TimedOut => None,
                Err(_) => Some(Vec::new()),
            }
        });
        let write_fn = Box::new(move |data: &[u8]| -> bool { w_sock.write_all(data).is_ok() });
        let close_io = Box::new(move || -> Option<i32> {
            let _ = sock.shutdown(std::net::Shutdown::Both);
            None
        });
        let keep_open = Box::new(move || -> bool { ssh_allows(&key) });
        let d_streams = Arc::clone(&self.streams);
        let d_conn = connection.to_string();
        let on_done = Box::new(move || {
            d_streams.lock().unwrap().remove(&d_conn);
        });

        let stream = ByteStream::start(
            session_id.to_string(),
            SSH_CHUNK,
            SSH_WINDOW,
            send_fn,
            read_fn,
            write_fn,
            close_io,
            keep_open,
            Some(SSH_RATE_BPS),
            on_done,
        );
        stream.emit("opened", json!({}));
        g.insert(connection.to_string(), (stream, sid.to_string()));
        Ok(())
    }

    pub fn handle_existing(&self, connection: &str, sid: &str, payload: &Value) -> Result<bool, String> {
        let Some(obj) = payload.as_object() else {
            return Err("bad payload".into());
        };
        let action = obj.get("action").and_then(Value::as_str).unwrap_or("");
        let (stream, stream_sid) = {
            let g = self.streams.lock().unwrap();
            let Some((s, ss)) = g.get(connection) else {
                return Err("no stream".into());
            };
            (Arc::clone(s), ss.clone())
        };
        if stream_sid != sid || obj.get("sessionId").and_then(Value::as_str) != Some(&stream.session_id) {
            return Err("session mismatch".into());
        }
        match action {
            "data" => {
                let d = obj.get("data").and_then(Value::as_str).ok_or("bad data")?;
                stream.push_data(d)?;
            }
            "ack" => {
                let b = obj.get("bytes").and_then(Value::as_u64).ok_or("bad ack")? as usize;
                stream.ack(b)?;
            }
            "ping" => {}
            "close" => {
                stream.close(false);
                return Ok(true);
            }
            _ => return Err("unknown ssh action".into()),
        }
        Ok(false)
    }

    pub fn close(&self, connection: &str) {
        if let Some((s, _)) = self.streams.lock().unwrap().remove(connection) {
            s.close(false);
        }
    }

    #[cfg(test)]
    pub fn insert_for_test(&self, connection: &str, sid: &str, stream: Arc<ByteStream>) {
        self.streams
            .lock()
            .unwrap()
            .insert(connection.to_string(), (stream, sid.to_string()));
    }

    pub fn close_all(&self) {
        let all: Vec<Arc<ByteStream>> = self
            .streams
            .lock()
            .unwrap()
            .values()
            .map(|(s, _)| Arc::clone(s))
            .collect();
        self.streams.lock().unwrap().clear();
        for s in all {
            s.close(false);
        }
    }
}
