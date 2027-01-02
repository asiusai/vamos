//! Leased local-only Wi-Fi AP for authenticated app video sessions (`vamos-local-video`).
//! Replaces `/usr/bin/vamos-local-video`.

use std::fs::{self, File};
use std::io::{BufRead, BufReader, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixDatagram, UnixListener, UnixStream};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

use crate::util::FileLock;

const ROOT: &str = "/run/vamos-local-video";
const SOCKET: &str = "/run/vamos-local-video/control.sock";
const INTERFACE: &str = "wlan0";
const AP_INTERFACE: &str = "asiusap0";
const ADDRESS: &str = "192.168.43.1";
const LEASE_SECONDS: u64 = 120;

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn install_signals() {
    unsafe {
        libc::signal(libc::SIGTERM, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGINT, handle_signal as *const () as libc::sighandler_t);
    }
}

fn random_hex(nbytes: usize) -> String {
    let mut buf = vec![0u8; nbytes];
    let _ = getrandom::getrandom(&mut buf);
    let mut s = String::with_capacity(nbytes * 2);
    for b in buf {
        use std::fmt::Write;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

fn random_urlsafe(nbytes: usize) -> String {
    let mut buf = vec![0u8; nbytes];
    let _ = getrandom::getrandom(&mut buf);
    URL_SAFE_NO_PAD.encode(&buf)
}

fn run_cmd(prog: &str, args: &[&str], check: bool) -> Result<(), String> {
    let out = Command::new(prog)
        .args(args)
        .output()
        .map_err(|_| format!("Local video Wi-Fi: {prog} failed"))?;
    if check && !out.status.success() {
        return Err(format!("Local video Wi-Fi: {prog} failed"));
    }
    Ok(())
}

fn spawn_with_pdeathsig(prog: &str, args: &[&str], log_path: &Path) -> Result<Child, String> {
    let out = File::create(log_path).map_err(|e| format!("create {}: {e}", log_path.display()))?;
    let err = out
        .try_clone()
        .map_err(|e| format!("clone {}: {e}", log_path.display()))?;
    let mut cmd = Command::new(prog);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::from(out))
        .stderr(Stdio::from(err));
    unsafe {
        cmd.pre_exec(|| {
            libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM);
            if libc::getppid() == 1 {
                libc::_exit(1);
            }
            Ok(())
        });
    }
    cmd.spawn()
        .map_err(|e| format!("Local video Wi-Fi: spawn {prog} failed: {e}"))
}

struct AccessPoint {
    children: Vec<Child>,
}

impl AccessPoint {
    fn new() -> Self {
        Self {
            children: Vec::new(),
        }
    }

    fn start(&mut self, ssid: &str, password: &str) -> Result<(), String> {
        if self.start_once(ssid, password).is_ok() {
            return Ok(());
        }
        // AIC8800 sometimes rejects the first beacon setup after an earlier AP interface.
        thread::sleep(Duration::from_millis(500));
        self.start_once(ssid, password)
    }

    fn start_once(&mut self, ssid: &str, password: &str) -> Result<(), String> {
        if !Path::new(&format!("/sys/class/net/{INTERFACE}")).exists() {
            return Err("Device Wi-Fi is unavailable".into());
        }
        if Path::new(&format!("/sys/class/net/{AP_INTERFACE}")).exists() {
            return Err("Local video Wi-Fi is already active".into());
        }
        let res = (|| -> Result<(), String> {
            run_cmd(
                "iw",
                &["dev", INTERFACE, "interface", "add", AP_INTERFACE, "type", "__ap"],
                true,
            )?;
            run_cmd("nmcli", &["device", "set", AP_INTERFACE, "managed", "no"], true)?;
            run_cmd(
                "ip",
                &["address", "add", &format!("{ADDRESS}/24"), "dev", AP_INTERFACE],
                true,
            )?;

            let root = Path::new(ROOT);
            let cfg_path = root.join("hostapd.conf");
            let cfg = format!(
                "interface={AP_INTERFACE}\n\
                 ctrl_interface={ROOT}/hostapd\n\
                 driver=nl80211\n\
                 ssid={ssid}\n\
                 hw_mode=a\n\
                 channel=36\n\
                 ieee80211n=1\n\
                 ieee80211ac=1\n\
                 wmm_enabled=1\n\
                 ht_capab=[HT40+]\n\
                 vht_oper_chwidth=1\n\
                 vht_oper_centr_freq_seg0_idx=42\n\
                 auth_algs=1\n\
                 wpa=2\n\
                 wpa_key_mgmt=WPA-PSK\n\
                 rsn_pairwise=CCMP\n\
                 wpa_passphrase={password}\n"
            );
            fs::write(&cfg_path, cfg).map_err(|e| format!("write hostapd.conf: {e}"))?;
            let _ = fs::set_permissions(&cfg_path, fs::Permissions::from_mode(0o600));

            let cfg_s = cfg_path.to_string_lossy().to_string();
            let hostapd = spawn_with_pdeathsig("hostapd", &[&cfg_s], &root.join("hostapd.log"))?;
            self.children.push(hostapd);

            let iface_arg = format!("--interface={AP_INTERFACE}");
            let lease_arg = format!("--dhcp-leasefile={ROOT}/leases");
            let pid_arg = format!("--pid-file={ROOT}/dnsmasq.pid");
            let dnsmasq = spawn_with_pdeathsig(
                "dnsmasq",
                &[
                    "--keep-in-foreground",
                    "--conf-file=/dev/null",
                    "--port=0",
                    "--no-ping",
                    "--bind-interfaces",
                    &iface_arg,
                    "--dhcp-range=192.168.43.10,192.168.43.50,255.255.255.0,5m",
                    "--dhcp-option=3",
                    "--dhcp-option=6",
                    "--dhcp-authoritative",
                    &lease_arg,
                    &pid_arg,
                ],
                &root.join("dnsmasq.log"),
            )?;
            self.children.push(dnsmasq);

            let deadline = Instant::now() + Duration::from_secs(8);
            while !self.healthy() {
                let any_exited = self
                    .children
                    .iter_mut()
                    .any(|c| c.try_wait().ok().flatten().is_some());
                if any_exited || Instant::now() >= deadline {
                    return Err("The device could not start local video Wi-Fi".into());
                }
                thread::sleep(Duration::from_millis(100));
            }
            Ok(())
        })();
        if res.is_err() {
            self.stop();
        }
        res
    }

    fn healthy(&mut self) -> bool {
        if self.children.len() != 2
            || self
                .children
                .iter_mut()
                .any(|c| c.try_wait().ok().flatten().is_some())
        {
            return false;
        }
        let client_path = Path::new(ROOT).join(format!("status-{}", random_hex(4)));
        let ok = (|| -> bool {
            let Ok(sock) = UnixDatagram::bind(&client_path) else {
                return false;
            };
            let _ = sock.set_read_timeout(Some(Duration::from_millis(500)));
            let ctrl = Path::new(ROOT).join("hostapd").join(AP_INTERFACE);
            if sock.connect(&ctrl).is_err() {
                return false;
            }
            if sock.send(b"STATUS").is_err() {
                return false;
            }
            let mut buf = [0u8; 16384];
            let Ok(n) = sock.recv(&mut buf) else {
                return false;
            };
            buf[..n]
                .split(|&b| b == b'\n')
                .any(|line| line == b"state=ENABLED")
        })();
        let _ = fs::remove_file(&client_path);
        ok
    }

    fn stop(&mut self) {
        for child in &mut self.children {
            if child.try_wait().ok().flatten().is_none() {
                unsafe {
                    libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
                }
                let stop_deadline = Instant::now() + Duration::from_secs(3);
                while Instant::now() < stop_deadline {
                    if child.try_wait().ok().flatten().is_some() {
                        break;
                    }
                    thread::sleep(Duration::from_millis(25));
                }
                if child.try_wait().ok().flatten().is_none() {
                    let _ = child.kill();
                    let _ = child.wait();
                }
            }
        }
        self.children.clear();
        if Path::new(&format!("/sys/class/net/{AP_INTERFACE}")).exists() {
            let _ = run_cmd("iw", &["dev", AP_INTERFACE, "del"], false);
        }
        let root = Path::new(ROOT);
        for name in ["hostapd.conf", "leases", "dnsmasq.pid"] {
            let _ = fs::remove_file(root.join(name));
        }
    }
}

struct Session {
    ap: AccessPoint,
    owner: Option<String>,
    details: Option<Value>,
    lease: Option<String>,
    expires: Option<Instant>,
}

impl Session {
    fn new() -> Self {
        Self {
            ap: AccessPoint::new(),
            owner: None,
            details: None,
            lease: None,
            expires: None,
        }
    }

    fn stop(&mut self) {
        self.ap.stop();
        self.owner = None;
        self.details = None;
        self.lease = None;
        self.expires = None;
    }

    fn expire(&mut self) {
        if self.details.is_some() {
            let expired = self.expires.is_none_or(|e| Instant::now() >= e);
            if expired || !self.ap.healthy() {
                self.stop();
            }
        }
    }

    fn request(&mut self, body: &Value) -> Result<Value, String> {
        self.expire();
        let action = body.get("action").and_then(Value::as_str).unwrap_or("");
        let owner = body.get("owner").and_then(Value::as_str).unwrap_or("");
        if owner.is_empty() || owner.len() > 128 {
            return Err("Invalid local video owner".into());
        }
        if action == "start" {
            if let Some(ref existing) = self.owner {
                if existing != owner {
                    return Err("Another app is using local video Wi-Fi".into());
                }
            }
            if self.details.is_none() {
                let mac_bytes = fs::read(format!("/sys/class/net/{INTERFACE}/address"))
                    .map_err(|_| "Device Wi-Fi is unavailable".to_string())?;
                let digest = Sha256::digest(&mac_bytes);
                let suffix = format!("{:02x}{:02x}{:02x}", digest[0], digest[1], digest[2]);
                let ssid = format!("Asius-Live-{suffix}");
                let password = random_urlsafe(18);
                let lease = random_hex(24);
                self.ap.start(&ssid, &password)?;
                self.owner = Some(owner.to_string());
                self.lease = Some(lease.clone());
                self.details = Some(json!({
                    "ssid": ssid,
                    "password": password,
                    "lease": lease,
                    "address": ADDRESS,
                }));
            }
            self.expires = Some(Instant::now() + Duration::from_secs(LEASE_SECONDS));
            return Ok(self.details.clone().unwrap());
        }

        let provided_lease = body.get("lease").and_then(Value::as_str).unwrap_or("");
        let valid_lease = self.details.is_some()
            && self.owner.as_deref() == Some(owner)
            && self
                .lease
                .as_deref()
                .is_some_and(|l| l.as_bytes().ct_eq(provided_lease.as_bytes()).unwrap_u8() == 1);
        if !valid_lease {
            return Err("Local video session expired. Connect video again.".into());
        }
        match action {
            "stop" => self.stop(),
            "renew" | "check" => {
                self.expires = Some(Instant::now() + Duration::from_secs(LEASE_SECONDS));
            }
            _ => return Err("Unknown local video command".into()),
        }
        Ok(json!({ "address": ADDRESS }))
    }
}

fn leave_main_cgroup() {
    let pid = format!("{}\n", std::process::id());
    for procs in [
        "/sys/fs/cgroup/workload/cgroup.procs",
        "/sys/fs/cgroup/cgroup.procs",
    ] {
        if fs::write(procs, &pid).is_ok() {
            return;
        }
    }
}

fn serve() -> Result<(), String> {
    leave_main_cgroup();
    let lock_path = Path::new(ROOT).join("daemon.lock");
    let _daemon_lock = match FileLock::lock(&lock_path, true) {
        Ok(l) => l,
        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return Ok(()),
        Err(e) => return Err(format!("daemon lock: {e}")),
    };

    install_signals();
    let mut session = Session::new();
    session.ap.stop();

    let sock_path = Path::new(SOCKET);
    let _ = fs::remove_file(sock_path);
    let listener = UnixListener::bind(sock_path).map_err(|e| format!("bind {SOCKET}: {e}"))?;
    let _ = fs::set_permissions(sock_path, fs::Permissions::from_mode(0o600));
    let _ = listener.set_nonblocking(true);

    let mut idle_until = Instant::now() + Duration::from_secs(LEASE_SECONDS);
    let mut pfd = libc::pollfd {
        fd: listener.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };

    while !STOP.load(Ordering::Relaxed)
        && (session.details.is_some() || Instant::now() < idle_until)
    {
        session.expire();
        let rc = unsafe { libc::poll(&mut pfd, 1, 1000) };
        if rc <= 0 {
            continue;
        }
        let Ok((mut stream, _)) = listener.accept() else {
            continue;
        };
        let _ = stream.set_nonblocking(false);
        let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(3)));

        let reply = (|| -> Result<Value, String> {
            let mut line = String::new();
            let mut reader = BufReader::new(&stream);
            let _ = reader.read_line(&mut line);
            if line.len() > 4096 {
                return Err("Request too large".into());
            }
            let body: Value =
                serde_json::from_str(line.trim()).map_err(|e| format!("Invalid JSON: {e}"))?;
            let r = session.request(&body)?;
            idle_until = Instant::now() + Duration::from_secs(5);
            Ok(r)
        })();

        let out = match reply {
            Ok(v) => v,
            Err(e) => json!({ "error": e }),
        };
        let _ = writeln!(stream, "{out}");
    }

    session.stop();
    let _ = fs::remove_file(sock_path);
    Ok(())
}

fn spawn_serve_daemon() -> Result<(), String> {
    let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("/usr/bin/vamos-local-video"));
    let is_multicall = exe
        .file_name()
        .and_then(|s| s.to_str())
        .is_some_and(|n| n == "vamos-sys");
    let mut cmd = Command::new(&exe);
    if is_multicall {
        cmd.arg("vamos-local-video");
    }
    cmd.arg("serve")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    unsafe {
        cmd.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    cmd.spawn()
        .map_err(|e| format!("Local video Wi-Fi spawn failed: {e}"))?;
    Ok(())
}

fn client_main() -> Result<(), String> {
    let mut line = String::new();
    std::io::stdin()
        .read_line(&mut line)
        .map_err(|e| format!("read stdin: {e}"))?;
    let body: Value =
        serde_json::from_str(line.trim()).map_err(|e| format!("Invalid JSON: {e}"))?;

    let _lock = FileLock::lock(&Path::new(ROOT).join("lock"), false)
        .map_err(|e| format!("lock: {e}"))?;

    let mut stream = match UnixStream::connect(SOCKET) {
        Ok(s) => s,
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::ConnectionRefused
            ) =>
        {
            if body.get("action").and_then(Value::as_str) != Some("start") {
                return Err("Local video session expired".into());
            }
            spawn_serve_daemon()?;
            let mut connected = None;
            for _ in 0..50 {
                thread::sleep(Duration::from_millis(100));
                if let Ok(s) = UnixStream::connect(SOCKET) {
                    connected = Some(s);
                    break;
                }
            }
            connected.ok_or_else(|| "Local video Wi-Fi did not start".to_string())?
        }
        Err(e) => return Err(format!("connect {SOCKET}: {e}")),
    };

    let _ = stream.set_read_timeout(Some(Duration::from_secs(40)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(40)));
    writeln!(stream, "{body}").map_err(|e| format!("write: {e}"))?;
    let mut resp = String::new();
    let mut reader = BufReader::new(&stream);
    reader
        .read_line(&mut resp)
        .map_err(|e| format!("read: {e}"))?;
    println!("{}", resp.trim());
    Ok(())
}

pub fn run(args: &[String]) -> i32 {
    unsafe {
        libc::umask(0o077);
    }
    if let Err(e) = fs::create_dir_all(ROOT) {
        println!("{}", json!({ "error": format!("mkdir {ROOT}: {e}") }));
        return 1;
    }
    let _ = fs::set_permissions(ROOT, fs::Permissions::from_mode(0o700));

    let res = if args.len() == 1 && args[0] == "serve" {
        serve()
    } else {
        client_main()
    };
    match res {
        Ok(()) => 0,
        Err(e) => {
            println!("{}", json!({ "error": e }));
            1
        }
    }
}
