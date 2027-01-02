//! Boot hardware watchdog supervision (`vamos-boot-watchdog`: `early`, `watchdog`).
//! Replaces the `early` and `watchdog` subcommands in `/usr/lib/vamos/boot.py`.

use std::ffi::CString;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::Path;
use std::thread;
use std::time::{Duration, Instant};

use crate::util::touch_file;

const HEALTHY_MARKER: &str = "/run/vamos-boot-healthy";
const TRIAL_MARKER: &str = "/run/vamos-trial-boot";
const WATCHDOG_DEVICE: &str = "/dev/watchdog0";
const WATCHDOG_DISARMED_MARKER: &str = "/run/vamos-watchdog-disarmed";
const WATCHDOG_LOG: &str = "/run/vamos-watchdog.log";
const WATCHDOG_PID_FILE: &str = "/run/vamos-watchdog.pid";
const WATCHDOG_READY_MARKER: &str = "/run/vamos-watchdog-ready";
const BOOTSTATUS_FILE: &str = "/run/vamos-watchdog-bootstatus";

// Linux watchdog ioctl request codes:
// _IOWR('W', 6, int) = 0xC0045706
// _IOR('W', 2, int)  = 0x80045702
const WDIOC_SETTIMEOUT: u64 = (3u64 << 30) | (4u64 << 16) | ((b'W' as u64) << 8) | 6;
const WDIOC_GETBOOTSTATUS: u64 = (2u64 << 30) | (4u64 << 16) | ((b'W' as u64) << 8) | 2;

const WATCHDOG_TIMEOUT_S: i32 = 30;
const BOOT_HEALTH_DEADLINE_S: u64 = 180;
const WATCHDOG_START_DEADLINE_S: u64 = 30;
const WATCHDOG_PET_INTERVAL: Duration = Duration::from_secs(5);
const WATCHDOG_POLL_INTERVAL: Duration = Duration::from_millis(200);

fn cmdline_tokens() -> Vec<String> {
    fs::read_to_string("/proc/cmdline")
        .unwrap_or_default()
        .split_whitespace()
        .map(String::from)
        .collect()
}

fn append_log(line: &str) {
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(WATCHDOG_LOG) {
        let _ = writeln!(f, "{line}");
    }
}

fn reset_all_cpus_affinity() {
    let ncpus = unsafe { libc::sysconf(libc::_SC_NPROCESSORS_CONF) };
    let count = if ncpus > 0 { (ncpus as usize).min(1024) } else { 8 };
    unsafe {
        let mut set: libc::cpu_set_t = std::mem::zeroed();
        libc::CPU_ZERO(&mut set);
        for cpu in 0..count {
            libc::CPU_SET(cpu, &mut set);
        }
        libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
    }
}

fn close_fds_above_stderr() {
    let Ok(rd) = fs::read_dir("/proc/self/fd") else {
        return;
    };
    let mut fds = Vec::new();
    for entry in rd.flatten() {
        if let Some(s) = entry.file_name().to_str() {
            if let Ok(fd) = s.parse::<i32>() {
                if fd > 2 {
                    fds.push(fd);
                }
            }
        }
    }
    for fd in fds {
        unsafe {
            libc::close(fd);
        }
    }
}

struct WatchdogCleanup(i32);
impl Drop for WatchdogCleanup {
    fn drop(&mut self) {
        if self.0 >= 0 {
            unsafe {
                libc::close(self.0);
            }
        }
        let _ = fs::remove_file(WATCHDOG_READY_MARKER);
        let _ = fs::remove_file(WATCHDOG_PID_FILE);
    }
}

fn run_watchdog_loop() -> Result<(), String> {
    append_log("boot watchdog starting");
    let deadline = Instant::now() + Duration::from_secs(BOOT_HEALTH_DEADLINE_S);
    let open_deadline = Instant::now() + Duration::from_secs(WATCHDOG_START_DEADLINE_S);
    let cdev = CString::new(WATCHDOG_DEVICE).unwrap();

    let fd = loop {
        let fd = unsafe { libc::open(cdev.as_ptr(), libc::O_WRONLY | libc::O_CLOEXEC) };
        if fd >= 0 {
            break fd;
        }
        let err = std::io::Error::last_os_error();
        if Instant::now() >= open_deadline {
            append_log(&format!("boot watchdog failed: open {WATCHDOG_DEVICE}: {err}"));
            return Err(format!("open {WATCHDOG_DEVICE}: {err}"));
        }
        thread::sleep(Duration::from_millis(5));
    };

    let mut guard = WatchdogCleanup(fd);

    let mut timeout: libc::c_int = WATCHDOG_TIMEOUT_S;
    if unsafe { libc::ioctl(fd, WDIOC_SETTIMEOUT as libc::Ioctl, &mut timeout) } != 0 {
        let err = std::io::Error::last_os_error();
        append_log(&format!("boot watchdog failed: WDIOC_SETTIMEOUT: {err}"));
        return Err(format!("WDIOC_SETTIMEOUT: {err}"));
    }

    let mut bootstatus: libc::c_int = 0;
    if unsafe { libc::ioctl(fd, WDIOC_GETBOOTSTATUS as libc::Ioctl, &mut bootstatus) } != 0 {
        let err = std::io::Error::last_os_error();
        append_log(&format!("boot watchdog failed: WDIOC_GETBOOTSTATUS: {err}"));
        return Err(format!("WDIOC_GETBOOTSTATUS: {err}"));
    }

    if let Err(e) = fs::write(BOOTSTATUS_FILE, format!("{bootstatus}\n")) {
        append_log(&format!("boot watchdog failed: write bootstatus: {e}"));
        return Err(format!("write {BOOTSTATUS_FILE}: {e}"));
    }
    if let Err(e) = fs::write(WATCHDOG_PID_FILE, format!("{}\n", std::process::id())) {
        append_log(&format!("boot watchdog failed: write pid: {e}"));
        return Err(format!("write {WATCHDOG_PID_FILE}: {e}"));
    }
    if let Err(e) = touch_file(Path::new(WATCHDOG_READY_MARKER), 0o644) {
        append_log(&format!("boot watchdog failed: touch ready: {e}"));
        return Err(format!("touch {WATCHDOG_READY_MARKER}: {e}"));
    }

    let mut last_pet: Option<Instant> = None;
    loop {
        if Path::new(HEALTHY_MARKER).exists() {
            let magic = b'V';
            unsafe {
                libc::write(fd, &magic as *const u8 as *const libc::c_void, 1);
                libc::close(fd);
            }
            guard.0 = -1;
            let _ = touch_file(Path::new(WATCHDOG_DISARMED_MARKER), 0o644);
            let _ = fs::write(WATCHDOG_LOG, "boot healthy; watchdog disarmed\n");
            return Ok(());
        }
        let now = Instant::now();
        if now >= deadline {
            append_log("boot health deadline expired; waiting for hardware reset");
            loop {
                thread::sleep(Duration::from_secs((WATCHDOG_TIMEOUT_S * 2) as u64));
            }
        }
        if last_pet.is_none_or(|t| now.duration_since(t) >= WATCHDOG_PET_INTERVAL) {
            let ping = 0u8;
            let n = unsafe { libc::write(fd, &ping as *const u8 as *const libc::c_void, 1) };
            if n < 0 {
                let err = std::io::Error::last_os_error();
                append_log(&format!("boot watchdog failed: pet: {err}"));
                return Err(format!("watchdog pet: {err}"));
            }
            last_pet = Some(now);
        }
        thread::sleep(WATCHDOG_POLL_INTERVAL);
    }
}

fn child_exited(pid: libc::pid_t) -> bool {
    let mut status: libc::c_int = 0;
    let res = unsafe { libc::waitpid(pid, &mut status, libc::WNOHANG) };
    res == pid
}

fn start_watchdog() -> Result<(), String> {
    let tokens = cmdline_tokens();
    let trial = tokens.iter().any(|t| t == "vamos.trial=1");
    let explicit = tokens.iter().any(|t| t == "vamos.watchdog=1");
    if !trial && !explicit {
        return Ok(());
    }
    if trial {
        touch_file(Path::new(TRIAL_MARKER), 0o644)
            .map_err(|e| format!("touch {TRIAL_MARKER}: {e}"))?;
    }
    let _ = fs::remove_file(WATCHDOG_PID_FILE);
    let _ = fs::remove_file(WATCHDOG_READY_MARKER);
    let _ = fs::remove_file(WATCHDOG_DISARMED_MARKER);
    fs::write(WATCHDOG_LOG, "boot watchdog launcher starting\n")
        .map_err(|e| format!("write {WATCHDOG_LOG}: {e}"))?;

    let pid = unsafe { libc::fork() };
    if pid < 0 {
        return Err(format!("fork failed: {}", std::io::Error::last_os_error()));
    }
    if pid == 0 {
        reset_all_cpus_affinity();
        unsafe {
            libc::setsid();
            let null = libc::open(c"/dev/null".as_ptr(), libc::O_RDWR);
            if null >= 0 {
                libc::dup2(null, 0);
                libc::dup2(null, 1);
                libc::dup2(null, 2);
                if null > 2 {
                    libc::close(null);
                }
            }
        }
        close_fds_above_stderr();
        let code = if run_watchdog_loop().is_ok() { 0 } else { 1 };
        unsafe {
            libc::_exit(code);
        }
    }

    append_log(&format!("boot watchdog child {pid} launched"));
    let deadline = Instant::now() + Duration::from_secs(WATCHDOG_START_DEADLINE_S);
    while Instant::now() < deadline {
        if child_exited(pid) {
            return Err(format!(
                "boot watchdog exited during startup; see {WATCHDOG_LOG}"
            ));
        }
        if Path::new(WATCHDOG_READY_MARKER).exists() {
            return Ok(());
        }
        thread::sleep(Duration::from_millis(5));
    }

    append_log(&format!("boot watchdog child {pid} did not become ready"));
    for detail in ["status", "wchan", "cmdline"] {
        if let Ok(val) = fs::read_to_string(format!("/proc/{pid}/{detail}")) {
            append_log(&format!("/proc/{pid}/{detail}:\n{val}"));
        }
    }
    unsafe {
        libc::kill(pid, libc::SIGTERM);
    }
    let stop = Instant::now() + Duration::from_secs(5);
    while Instant::now() < stop && !child_exited(pid) {
        thread::sleep(Duration::from_millis(5));
    }
    Err(format!(
        "boot watchdog did not become ready; see {WATCHDOG_LOG}"
    ))
}

pub fn run(args: &[String]) -> i32 {
    if args.is_empty() {
        eprintln!("usage: vamos-boot-watchdog <early|watchdog>");
        return 2;
    }
    for cmd in args {
        let res = match cmd.as_str() {
            "early" => start_watchdog(),
            "watchdog" => run_watchdog_loop(),
            other => {
                eprintln!("vamos-boot-watchdog: unknown command '{other}'");
                return 2;
            }
        };
        if let Err(e) = res {
            eprintln!("vamos-boot-watchdog: ERROR: {cmd}: {e}");
            return 1;
        }
    }
    0
}
