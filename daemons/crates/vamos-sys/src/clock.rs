//! Boot clock initialization and forward-only runtime synchronization (`vamos-clock`).
//!
//! Initializes each boot at `2024-01-01T00:00:00Z` (matching comma four so `system_time_valid()`
//! and `clocks.valid` stay false until real time syncs from NTS, GPS, or an authorized app).

use std::fs;
use std::io;
use std::path::Path;
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use serde_json::{json, Map, Value};
use vamos_ipc::clock::monotonic_ms;

fn monotonic_s() -> f64 {
    monotonic_ms() / 1000.0
}

use crate::util::{atomic_write_bytes, realtime_s, touch_file, FileLock};

const RUNTIME: &str = "/run/vamos-clock.json";
const SYNCED: &str = "/run/vamos-time-synced";
const LOCK_PATH: &str = "/run/vamos-clock.lock";
const BUILD: &str = "/etc/vamos-build-time";
const BOOT_ID: &str = "/proc/sys/kernel/random/boot_id";
/// 2024-01-01T00:00:00Z: matches comma four's boot clock (below openpilot MIN_DATE).
pub const BOOT_EPOCH: f64 = 1_704_067_200.0;
const TEN_YEARS: f64 = 315_576_000.0;
const NTS_RETRY_BACKOFF: &[f64] = &[2.0, 5.0, 15.0, 30.0];

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn read_json_map(path: &Path) -> Map<String, Value> {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default()
}

fn write_json_map(path: &Path, map: &Map<String, Value>) -> io::Result<()> {
    let data = serde_json::to_vec(map)
        .map_err(|e| io::Error::new(io::ErrorKind::Other, e.to_string()))?;
    let persist_sync = !path.to_string_lossy().starts_with("/run/");
    atomic_write_bytes(path, &data, 0o644, None, persist_sync)
}

pub fn valid_epoch(value: f64, build: f64) -> bool {
    value.is_finite() && value >= build && value <= build + TEN_YEARS
}

fn set_realtime(target: f64) -> io::Result<()> {
    let secs = target.floor() as i64;
    let nsecs = ((target - secs as f64) * 1e9).round() as libc::c_long;
    let ts = libc::timespec {
        tv_sec: secs as _,
        tv_nsec: nsecs.clamp(0, 999_999_999),
    };
    let rc = unsafe { libc::clock_settime(libc::CLOCK_REALTIME, &ts) };
    if rc != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn slew(seconds: f64) -> io::Result<()> {
    let delta = seconds.clamp(-2000.0, 2000.0);
    let whole = delta.trunc();
    let usec = ((delta - whole) * 1_000_000.0).trunc();
    let mut tx: libc::timex = unsafe { std::mem::zeroed() };
    // Linux adjtimex(ADJ_OFFSET_SINGLESHOT) is the kernel mechanism behind libc adjtime().
    tx.modes = 0x8001; // ADJ_OFFSET_SINGLESHOT
    tx.offset = (whole as libc::c_long) * 1_000_000 + (usec as libc::c_long);
    let rc = unsafe { libc::adjtimex(&mut tx) };
    if rc < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn read_build_time() -> io::Result<f64> {
    let s = fs::read_to_string(BUILD)?;
    s.trim()
        .parse::<f64>()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid /etc/vamos-build-time"))
}

fn restore() -> io::Result<()> {
    let boot = fs::read_to_string(BOOT_ID)?.trim().to_string();
    let runtime = read_json_map(Path::new(RUNTIME));
    if runtime.get("bootId").and_then(|v| v.as_str()) == Some(boot.as_str()) {
        return Ok(());
    }
    let now = realtime_s();
    if (BOOT_EPOCH - now).abs() > 1e-9 {
        set_realtime(BOOT_EPOCH)?;
    }
    let mut rt = Map::new();
    rt.insert("bootId".into(), json!(boot));
    write_json_map(Path::new(RUNTIME), &rt)?;
    println!("clock: initialized {BOOT_EPOCH:.3}");
    Ok(())
}

fn synchronize(mut target: f64, source: &str, sample_mono: Option<f64>) -> io::Result<Value> {
    let mono = monotonic_s();
    if source == "gps" {
        let sm = sample_mono.ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "GPS time sample is stale")
        })?;
        let age = mono - sm;
        if !sm.is_finite() || !(0.0..=2.0).contains(&age) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "GPS time sample is stale",
            ));
        }
        target += age;
    }
    let build = read_build_time()?;
    if !valid_epoch(target, build) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Time sample is outside the image lifetime",
        ));
    }
    let mut runtime = read_json_map(Path::new(RUNTIME));
    let last_mono = runtime
        .get("monotonic")
        .and_then(|v| v.as_f64())
        .unwrap_or(-1000.0);
    let last_src = runtime
        .get("source")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if (0.0..600.0).contains(&(mono - last_mono)) {
        if (source == "app" || source == "gps") && last_src == "nts" {
            return Ok(json!({"accepted": false, "correction": "network-clock-current"}));
        }
        if source == "app" && last_src == "gps" {
            return Ok(json!({"accepted": false, "correction": "gps-clock-current"}));
        }
    }
    let offset = target - realtime_s();
    let correction = if offset > 0.25 {
        slew(0.0)?;
        set_realtime(target)?;
        "forward"
    } else {
        slew(offset)?;
        "slew"
    };
    runtime.insert("source".into(), json!(source));
    runtime.insert("monotonic".into(), json!(mono));
    runtime.insert("offset".into(), json!(offset));
    runtime.insert("correction".into(), json!(correction));
    write_json_map(Path::new(RUNTIME), &runtime)?;
    touch_file(Path::new(SYNCED), 0o644)?;
    eprintln!("clock: {source} {correction} {offset:+.3}s");
    Ok(json!({"accepted": true, "correction": correction}))
}

pub fn parse_chrony_tracking(text: &str, now: f64) -> io::Result<f64> {
    let fields: Vec<&str> = text.trim().split(',').collect();
    if fields.len() != 14 || fields[13] != "Normal" || fields[0] == "00000000" {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            "Authenticated time is not synchronized",
        ));
    }
    let stratum: i32 = fields[2]
        .parse()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid stratum"))?;
    let reference: f64 = fields[3]
        .parse()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid reference"))?;
    let correction: f64 = fields[4]
        .parse()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid correction"))?;
    let delay: f64 = fields[10]
        .parse()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid delay"))?;
    let dispersion: f64 = fields[11]
        .parse()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid dispersion"))?;
    let target = now + correction;
    if !reference.is_finite()
        || !correction.is_finite()
        || !delay.is_finite()
        || !dispersion.is_finite()
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Invalid authenticated time sample",
        ));
    }
    let ref_age = target - reference;
    let err_bound = delay / 2.0 + dispersion;
    if !(1..=15).contains(&stratum)
        || !(0.0..=360.0).contains(&ref_age)
        || !(0.0..=2.0).contains(&err_bound)
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Stale or unreliable authenticated time sample",
        ));
    }
    Ok(target)
}

fn query_nts() -> io::Result<f64> {
    let out = Command::new("chronyc")
        .args(["-h", "/run/chrony/chronyd.sock", "-c", "tracking"])
        .output()?;
    if !out.status.success() {
        return Err(io::Error::new(io::ErrorKind::Other, "chronyc failed"));
    }
    let text = String::from_utf8_lossy(&out.stdout);
    parse_chrony_tracking(&text, realtime_s())
}

fn install_signals() {
    unsafe {
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = handle_signal as *const () as usize;
        sa.sa_flags = 0;
        libc::sigemptyset(&mut sa.sa_mask);
        libc::sigaction(libc::SIGTERM, &sa, std::ptr::null_mut());
        libc::sigaction(libc::SIGINT, &sa, std::ptr::null_mut());
    }
}

fn serve() -> io::Result<()> {
    install_signals();
    let mut next_poll = 0.0f64;
    let mut failures = 0usize;
    let mut last_error: Option<String> = None;

    while !STOP.load(Ordering::Relaxed) {
        let now = monotonic_s();
        if now >= next_poll {
            let ok = match query_nts() {
                Ok(target) => match FileLock::lock(Path::new(LOCK_PATH), false) {
                    Ok(_lk) => synchronize(target, "nts", None).is_ok(),
                    Err(_) => false,
                },
                Err(e) => {
                    let msg = e.to_string();
                    if last_error.as_deref() != Some(msg.as_str()) {
                        println!("clock: NTS not ready: {msg}");
                        last_error = Some(msg);
                    }
                    false
                }
            };
            let delay = if ok {
                failures = 0;
                last_error = None;
                180.0
            } else {
                failures += 1;
                NTS_RETRY_BACKOFF[(failures - 1).min(NTS_RETRY_BACKOFF.len() - 1)]
            };
            next_poll = monotonic_s() + delay;
        }
        let wait = next_poll - monotonic_s();
        if wait > 0.0 {
            let ms = ((wait * 1000.0).ceil() as i32).clamp(1, 5000);
            unsafe {
                libc::poll(std::ptr::null_mut(), 0, ms);
            }
        } else {
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    Ok(())
}

pub fn run(args: &[String]) -> i32 {
    let Some(cmd) = args.first().map(|s| s.as_str()) else {
        eprintln!("usage: vamos-clock <restore|serve|status|sync>");
        return 2;
    };
    let res: io::Result<()> = match cmd {
        "serve" => serve(),
        "restore" => FileLock::lock(Path::new(LOCK_PATH), false).and_then(|_| restore()),
        "status" => {
            let out = json!({
                "unixTime": realtime_s(),
                "synced": Path::new(SYNCED).exists(),
                "sync": read_json_map(Path::new(RUNTIME)),
            });
            println!("{out}");
            Ok(())
        }
        "sync" => {
            let mut unix_ms: Option<f64> = None;
            let mut source: Option<String> = None;
            let mut sample_mono: Option<f64> = None;
            let mut i = 1;
            while i < args.len() {
                match args[i].as_str() {
                    "--unix-ms" if i + 1 < args.len() => {
                        unix_ms = args[i + 1].parse().ok();
                        i += 2;
                    }
                    "--source" if i + 1 < args.len() => {
                        source = Some(args[i + 1].clone());
                        i += 2;
                    }
                    "--sample-mono" if i + 1 < args.len() => {
                        sample_mono = args[i + 1].parse().ok();
                        i += 2;
                    }
                    _ => {
                        eprintln!("vamos-clock sync: invalid argument '{}'", args[i]);
                        return 2;
                    }
                }
            }
            let (Some(ms), Some(src)) = (unix_ms, source) else {
                eprintln!("usage: vamos-clock sync --unix-ms <ms> --source <app|gps> [--sample-mono <s>]");
                return 2;
            };
            if src != "app" && src != "gps" {
                eprintln!("vamos-clock sync: invalid source '{src}'");
                return 2;
            }
            FileLock::lock(Path::new(LOCK_PATH), false).and_then(|_| {
                let val = synchronize(ms / 1000.0, &src, sample_mono)?;
                println!("{val}");
                Ok(())
            })
        }
        _ => {
            eprintln!("vamos-clock: unknown command '{cmd}'");
            return 2;
        }
    };
    match res {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("vamos-clock: {e}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn boot_epoch_and_validation() {
        // 2024-01-01T00:00:00Z is below openpilot C++ (2024-08-26) and Python (2025-02-21) thresholds.
        assert_eq!(BOOT_EPOCH, 1_704_067_200.0);
        let build = 1_790_000_000.0;
        assert!(!valid_epoch(BOOT_EPOCH, build));
        assert!(!valid_epoch(build - 10.0, build));
        assert!(valid_epoch(build, build));
        assert!(valid_epoch(build + 500.0, build));
        assert!(!valid_epoch(build + TEN_YEARS + 1.0, build));
        assert!(!valid_epoch(f64::NAN, build));
    }

    #[test]
    fn chrony_tracking_parser() {
        let now = 1_790_001_000.0;
        let csv = "A29FC87B,time.cloudflare.com,3,1790000990.0,0.0125,-0.01,0.001,0.0,0.1,0.0,0.02,0.01,64.0,Normal";
        let target = parse_chrony_tracking(csv, now).unwrap();
        assert!((target - (now + 0.0125)).abs() < 1e-6);

        // Large forward jump from unsynced 2024-01-01 boot clock to real 2027 UTC.
        let boot_csv = "A29FC87B,time.cloudflare.com,3,1798886395.0,94819200.0,0.0,0.001,0.0,0.1,0.0,0.02,0.01,16.0,Normal";
        let target = parse_chrony_tracking(boot_csv, BOOT_EPOCH).unwrap();
        assert!((target - 1_798_886_400.0).abs() < 1e-6);

        let unsync = "00000000,,0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,Not synchronised";
        assert!(parse_chrony_tracking(unsync, now).is_err());
    }
}
