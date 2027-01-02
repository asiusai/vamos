//! `powerd`: VamOS Dragon thermal, fan, CPU/power profile, and idle shutdown daemon.
//!
//! Unifies `vamos-hardware` (boot init, IRQ affinity, thermal trips, CPU power-save profiles),
//! `vamos-power-monitor` (1 h idle shutdown watching watchdog, busy lock, SSH, ignition),
//! and Dragon board thermal/fan control from `openpilot/system/hardware/hardwared.py`.

use std::ffi::CString;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::gpio::GpioOutput;
use vamos_ipc::socket::bind_unix_listener;
use vamos_ipc::{read_frame, write_frame};

const DEFAULT_SOCKET: &str = "/run/vamos/powerd.sock";
const DEFAULT_MCUD_SOCKET: &str = "/run/vamos/mcud.sock";

pub const OP_GET_STATE: u16 = 0x0001;
pub const OP_SET_PROFILE: u16 = 0x0002;
pub const OP_PING_WATCHDOG: u16 = 0x0003;
pub const OP_SET_FAN_FLOOR: u16 = 0x0004;

pub const PROFILE_IDLE: u8 = 0; // power-save on (CPUs 4-7 offline, ondemand 1.69 GHz)
pub const PROFILE_ACTIVE: u8 = 1; // power-save off (all 8 CPUs online, performance 1.69 GHz)
pub const PROFILE_BUILD: u8 = 2; // power-save full (all 8 CPUs online, max hw freq)

// mcud protocol opcodes (kept self-contained, zero cross-binary coupling)
const MCUD_OP_GET_HEALTH: u16 = 0x0010;
const MCUD_OP_SET_OS_FAN: u16 = 0x0011;
const HEALTH_FLAG_IGNITION_LINE: u16 = 1 << 0;
const HEALTH_FLAG_IGNITION_CAN: u16 = 1 << 1;

const THERMAL_OK: u8 = 0;
const THERMAL_OVERHEATED: u8 = 1;
const THERMAL_CRITICAL: u8 = 2;

/// Naturally aligned 88-byte binary snapshot returned by `OP_GET_STATE`.
#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct PowerStateReply {
    pub sample_mono_ms: u64,
    pub cpu_c: [f32; 8],
    pub gpu_c: [f32; 2],
    pub dsp_c: f32,
    pub ddr_c: f32,
    pub max_temp_c: f32,
    pub voltage_mv: u32,
    pub current_ma: u32,
    pub fan_rpm: u16,
    pub fan_pct: u8,
    pub thermal_status: u8,
    pub ignition: u8,
    pub profile: u8,
    pub ssh_active: u8,
    pub busy: u8,
    pub serial_len: u8,
    pub serial: [u8; 23],
    pub _pad: [u8; 4],
}

const _: () = assert!(std::mem::size_of::<PowerStateReply>() == 104);

impl PowerStateReply {
    fn to_bytes(&self) -> [u8; std::mem::size_of::<Self>()] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

/// Persistent open-FD thermal zone reader using `pread` (zero allocs/opens per tick).
struct ThermalZone {
    name: &'static str,
    fd: Option<OwnedFd>,
}

impl ThermalZone {
    fn new(name: &'static str) -> Self {
        Self { name, fd: None }
    }

    fn open_fd(&mut self) -> Option<i32> {
        if let Some(ref f) = self.fd {
            return Some(f.as_raw_fd());
        }
        let entries = fs::read_dir("/sys/devices/virtual/thermal").ok()?;
        for entry in entries.flatten() {
            let fname = entry.file_name();
            let s = fname.to_string_lossy();
            if !s.starts_with("thermal_zone") {
                continue;
            }
            let type_path = entry.path().join("type");
            if let Ok(t) = fs::read_to_string(&type_path) {
                if t.trim() == self.name {
                    let temp_path = entry.path().join("temp");
                    if let Ok(cpath) = CString::new(temp_path.to_string_lossy().as_bytes()) {
                        let fd = unsafe {
                            libc::open(cpath.as_ptr(), libc::O_RDONLY | libc::O_CLOEXEC)
                        };
                        if fd >= 0 {
                            self.fd = Some(unsafe { OwnedFd::from_raw_fd(fd) });
                            return self.fd.as_ref().map(|f| f.as_raw_fd());
                        }
                    }
                    break;
                }
            }
        }
        None
    }

    fn read_c(&mut self) -> f32 {
        let mut buf = [0u8; 32];
        for _ in 0..2 {
            let Some(fd) = self.open_fd() else {
                return 0.0;
            };
            let n = unsafe { libc::pread(fd, buf.as_mut_ptr() as *mut libc::c_void, buf.len(), 0) };
            if n > 0 {
                if let Ok(s) = std::str::from_utf8(&buf[..n as usize]) {
                    if let Ok(milli_c) = s.trim().parse::<f32>() {
                        return milli_c / 1000.0;
                    }
                }
            }
            self.fd = None;
        }
        0.0
    }
}

/// Exact v0 FanController PID from `openpilot/system/hardware/fan_controller.py` (`OFFSET = 0`).
struct FanController {
    last_ignition: bool,
    i_term: f32,
}

impl FanController {
    fn new() -> Self {
        Self {
            last_ignition: false,
            i_term: 0.0,
        }
    }

    fn update(&mut self, cur_temp: f32, ignition: bool, dt_s: f32) -> u8 {
        let pos_limit = if ignition { 100.0f32 } else { 30.0f32 };
        let neg_limit = if ignition { 30.0f32 } else { 0.0f32 };
        if ignition != self.last_ignition {
            self.i_term = 0.0;
            self.last_ignition = ignition;
        }
        let ff = ((cur_temp - 60.0) / 40.0).clamp(0.0, 1.0) * 100.0;
        let error = cur_temp - 75.0;
        let next_i = self.i_term + 4e-3 * error * dt_s;
        let out_unclamped = ff + next_i;
        let clamped = out_unclamped.clamp(neg_limit, pos_limit);
        // Anti-windup matching openpilot PIDController
        if (out_unclamped <= pos_limit || error < 0.0) && (out_unclamped >= neg_limit || error > 0.0)
        {
            self.i_term = next_i.clamp(neg_limit - ff, pos_limit - ff);
        }
        clamped.round().clamp(0.0, 100.0) as u8
    }
}

fn update_thermal_status(prev: u8, max_temp: f32, offroad: bool) -> u8 {
    if offroad && max_temp >= 75.0 {
        return THERMAL_CRITICAL;
    }
    match prev {
        THERMAL_OK => {
            if max_temp >= 96.0 {
                if max_temp >= 107.0 {
                    THERMAL_CRITICAL
                } else {
                    THERMAL_OVERHEATED
                }
            } else {
                THERMAL_OK
            }
        }
        THERMAL_OVERHEATED => {
            if max_temp < 88.0 {
                THERMAL_OK
            } else if max_temp >= 107.0 {
                THERMAL_CRITICAL
            } else {
                THERMAL_OVERHEATED
            }
        }
        _ => {
            if max_temp < 94.0 {
                if max_temp < 88.0 {
                    THERMAL_OK
                } else {
                    THERMAL_OVERHEATED
                }
            } else {
                THERMAL_CRITICAL
            }
        }
    }
}

fn write_sys(path: &str, value: &str) {
    let _ = fs::write(path, value);
}

fn affine_irqs(rules: &[(&str, u32)]) {
    let Ok(entries) = fs::read_dir("/sys/kernel/irq") else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let irq = name.to_string_lossy();
        if !irq.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let Ok(actions) = fs::read_to_string(entry.path().join("actions")) else {
            continue;
        };
        'outer: for action in actions.trim().split(',') {
            for &(target, cpu) in rules {
                if action == target {
                    write_sys(&format!("/proc/irq/{irq}/smp_affinity_list"), &cpu.to_string());
                    break 'outer;
                }
            }
        }
    }
}

fn raise_thermal_limits() {
    let Ok(entries) = fs::read_dir("/sys/class/thermal") else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(ztype) = fs::read_to_string(path.join("type")) else {
            continue;
        };
        let zt = ztype.trim();
        if !(zt.starts_with("cpu")
            || zt.starts_with("aoss")
            || zt.starts_with("ddr")
            || zt.starts_with("video")
            || zt.starts_with("cpuss")
            || zt.starts_with("gpuss"))
        {
            continue;
        }
        for i in 0..4usize {
            let tpath = path.join(format!("trip_point_{i}_temp"));
            let type_path = path.join(format!("trip_point_{i}_type"));
            let Ok(tt) = fs::read_to_string(&type_path) else {
                continue;
            };
            let tt = tt.trim();
            if tt != "passive" && tt != "hot" {
                continue;
            }
            if zt.starts_with("gpuss") && i < 3 {
                let target = [105000, 108000, 109000][i];
                let _ = fs::write(&tpath, target.to_string());
            } else if let Ok(raw) = fs::read_to_string(&tpath) {
                if let Ok(val) = raw.trim().parse::<i32>() {
                    let mapped = match val {
                        90000 => Some(100000),
                        95000 => Some(105000),
                        100000 => Some(108000),
                        105000 => Some(109000),
                        _ => None,
                    };
                    if let Some(new_val) = mapped {
                        let _ = fs::write(&tpath, new_val.to_string());
                    }
                }
            }
        }
    }
}

fn affine_spi0_workers() {
    let Ok(entries) = fs::read_dir("/proc") else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let pid_str = name.to_string_lossy();
        let Ok(pid) = pid_str.parse::<libc::pid_t>() else {
            continue;
        };
        let Ok(comm) = fs::read_to_string(entry.path().join("comm")) else {
            continue;
        };
        if comm.trim().contains("spi0") {
            unsafe {
                let mut param: libc::sched_param = std::mem::zeroed();
                param.sched_priority = 1;
                libc::sched_setscheduler(pid, libc::SCHED_FIFO, &param);
                let mut set: libc::cpu_set_t = std::mem::zeroed();
                libc::CPU_SET(3, &mut set);
                libc::sched_setaffinity(pid, std::mem::size_of::<libc::cpu_set_t>(), &set);
            }
        }
    }
}

/// Replaces `vamos-hardware initialize` in native Rust (zero Python/subprocesses).
fn initialize_hardware() {
    if let Ok(meta) = fs::metadata("/dev/kmsg") {
        let mode = meta.permissions().mode() | 0o222;
        let _ = fs::set_permissions("/dev/kmsg", fs::Permissions::from_mode(mode));
    }
    if let Ok(entries) = fs::read_dir("/sys/kernel/debug/ufshcd") {
        for entry in entries.flatten() {
            let stats = entry.path().join("stats");
            if let Ok(meta) = fs::metadata(&stats) {
                let mode = meta.permissions().mode() | 0o444;
                let _ = fs::set_permissions(&stats, fs::Permissions::from_mode(mode));
            }
        }
    }

    affine_irqs(&[
        ("msm_vidc", 2),
        ("venus", 2),
        ("i2c_geni", 2),
        ("988000.i2c", 2),
        ("998000.i2c", 2),
        ("a88000.i2c", 2),
        ("spi_geni", 3),
        ("a90000.spi", 3),
        ("lsm6ds3", 2),
    ]);

    write_sys("/sys/devices/system/cpu/cpu6/power/pm_qos_resume_latency_us", "100");
    write_sys("/sys/class/devfreq/3d00000.gpu/governor", "userspace");
    write_sys("/sys/class/devfreq/3d00000.gpu/userspace/set_freq", "812000000");
    raise_thermal_limits();

    // Clear boot-firmware SPI14 high state on GPIO56 (GNSS_PWR_EN) when unclaimed.
    let _ = GpioOutput::request("powerd-gnss-idle", &[(56, 0)]);

    // Let idle external USB-C controller and PHYs runtime-suspend.
    write_sys(
        "/sys/devices/platform/soc@0/a600000.usb/power/autosuspend_delay_ms",
        "1000",
    );
    for dev in ["a600000.usb", "88e3000.phy", "88e8000.phy"] {
        write_sys(&format!("/sys/devices/platform/soc@0/{dev}/power/control"), "auto");
    }

    affine_spi0_workers();
}

/// Replaces `vamos-hardware power-save on|off|full`.
fn apply_profile(profile: u8) {
    let power_save = profile == PROFILE_IDLE;
    let full = profile == PROFILE_BUILD;

    for cpu in 4..8 {
        write_sys(
            &format!("/sys/devices/system/cpu/cpu{cpu}/online"),
            if power_save { "0" } else { "1" },
        );
    }

    if let Ok(entries) = fs::read_dir("/sys/devices/system/cpu/cpufreq") {
        let mut policies: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .and_then(|n| n.to_str())
                    .is_some_and(|s| s.starts_with("policy"))
            })
            .collect();
        policies.sort();
        for policy in policies {
            let name = policy.file_name().and_then(|n| n.to_str()).unwrap_or("");
            if power_save {
                if name == "policy0" {
                    let _ = fs::write(policy.join("scaling_governor"), "ondemand");
                    let _ = fs::write(policy.join("scaling_max_freq"), "1689600");
                }
            } else {
                let _ = fs::write(policy.join("scaling_governor"), "performance");
                let max_freq = if full {
                    fs::read_to_string(policy.join("cpuinfo_max_freq"))
                        .map(|s| s.trim().to_string())
                        .unwrap_or_else(|_| "1689600".to_string())
                } else {
                    "1689600".to_string()
                };
                let _ = fs::write(policy.join("scaling_max_freq"), max_freq);
            }
        }
    }

    for cpu in [0, 7] {
        write_sys(
            &format!("/sys/devices/system/cpu/cpu{cpu}/power/pm_qos_resume_latency_us"),
            if power_save { "0" } else { "100" },
        );
    }

    if !power_save {
        affine_irqs(&[
            ("ipcc_0", 0),
            ("ac4a000.cci", 6),
            ("ac4b000.cci", 6),
            ("acb3000.isp_msm_csid0", 6),
            ("acb3000.isp_msm_csid1", 6),
            ("acb3000.isp_msm_csid2", 6),
            ("acb3000.isp_msm_csid3", 6),
            ("acb3000.isp_msm_csid4", 6),
            ("acb3000.isp_msm_vfe0", 6),
            ("acb3000.isp_msm_vfe1", 6),
            ("acb3000.isp_msm_vfe2", 6),
            ("acb3000.isp_msm_vfe3", 6),
            ("acb3000.isp_msm_vfe4", 6),
        ]);
    }
}

/// Checks `/proc/net/tcp` and `/proc/net/tcp6` for ESTABLISHED (0x01) on port 22 (0x0016).
fn ssh_active() -> bool {
    for path in ["/proc/net/tcp", "/proc/net/tcp6"] {
        let Ok(content) = fs::read_to_string(path) else {
            continue;
        };
        for line in content.lines().skip(1) {
            let mut parts = line.split_whitespace();
            let _slot = parts.next();
            let Some(local) = parts.next() else { continue };
            let _remote = parts.next();
            let Some(state) = parts.next() else { continue };
            if state == "01" {
                if let Some(port) = local.rsplit(':').next() {
                    if port.eq_ignore_ascii_case("0016") {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn read_watchdog_file() -> f64 {
    fs::read_to_string("/var/tmp/power_watchdog")
        .ok()
        .and_then(|s| s.trim().parse::<f64>().ok())
        .filter(|v| v.is_finite())
        .unwrap_or(0.0)
}

fn read_soc_serial() -> ([u8; 23], u8) {
    let mut out = [0u8; 23];
    let s = fs::read_to_string("/sys/devices/soc0/serial_number").unwrap_or_default();
    let bytes = s.trim().as_bytes();
    let n = bytes.len().min(out.len());
    out[..n].copy_from_slice(&bytes[..n]);
    (out, n as u8)
}

struct McudClient {
    path: PathBuf,
    stream: Option<UnixStream>,
    buf: Vec<u8>,
}

impl McudClient {
    fn new(path: PathBuf) -> Self {
        Self {
            path,
            stream: None,
            buf: Vec::with_capacity(64),
        }
    }

    fn call(&mut self, op: u16, payload: &[u8]) -> Option<&[u8]> {
        if self.stream.is_none() {
            let s = UnixStream::connect(&self.path).ok()?;
            let _ = s.set_read_timeout(Some(Duration::from_millis(200)));
            let _ = s.set_write_timeout(Some(Duration::from_millis(200)));
            self.stream = Some(s);
        }
        let s = self.stream.as_mut()?;
        if write_frame(s, op, 0, payload).is_err() {
            self.stream = None;
            return None;
        }
        match read_frame(s, &mut self.buf) {
            Ok(Some(_)) => Some(&self.buf),
            _ => {
                self.stream = None;
                None
            }
        }
    }

    fn get_health(&mut self) -> Option<(u32, u32, u16, u8, bool)> {
        let raw = self.call(MCUD_OP_GET_HEALTH, &[])?;
        if raw.len() < 48 {
            return None;
        }
        let status = i32::from_le_bytes([raw[8], raw[9], raw[10], raw[11]]);
        if status != 0 {
            return None;
        }
        let voltage_mv = u32::from_le_bytes([raw[16], raw[17], raw[18], raw[19]]);
        let current_ma = u32::from_le_bytes([raw[20], raw[21], raw[22], raw[23]]);
        let flags = u16::from_le_bytes([raw[28], raw[29]]);
        let fan_rpm = u16::from_le_bytes([raw[34], raw[35]]);
        let fan_pct = raw[40];
        let ignition = (flags & (HEALTH_FLAG_IGNITION_LINE | HEALTH_FLAG_IGNITION_CAN)) != 0;
        Some((voltage_mv, current_ma, fan_rpm, fan_pct, ignition))
    }

    fn set_os_fan(&mut self, pct: u8) {
        let _ = self.call(MCUD_OP_SET_OS_FAN, &[pct.min(100)]);
    }
}

struct SharedState {
    reply: PowerStateReply,
    fan_floor: u8,
    last_activity_s: f64,
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn handle_client(mut stream: UnixStream, shared: Arc<Mutex<SharedState>>) {
    let mut req = Vec::with_capacity(64);
    loop {
        let hdr = match read_frame(&mut stream, &mut req) {
            Ok(Some(h)) => h,
            _ => break,
        };
        let res = match hdr.opcode {
            OP_GET_STATE => {
                let bytes = shared.lock().unwrap().reply.to_bytes();
                write_frame(&mut stream, OP_GET_STATE, 0, &bytes)
            }
            OP_SET_PROFILE => {
                let prof = req.first().copied().unwrap_or(PROFILE_IDLE).min(PROFILE_BUILD);
                apply_profile(prof);
                {
                    let mut st = shared.lock().unwrap();
                    st.reply.profile = prof;
                    st.last_activity_s = monotonic_ms() / 1000.0;
                }
                write_frame(&mut stream, OP_SET_PROFILE, 0, &[prof])
            }
            OP_PING_WATCHDOG => {
                shared.lock().unwrap().last_activity_s = monotonic_ms() / 1000.0;
                write_frame(&mut stream, OP_PING_WATCHDOG, 0, &[0])
            }
            OP_SET_FAN_FLOOR => {
                let floor = req.first().copied().unwrap_or(0).min(100);
                shared.lock().unwrap().fan_floor = floor;
                write_frame(&mut stream, OP_SET_FAN_FLOOR, 0, &[floor])
            }
            _ => write_frame(&mut stream, hdr.opcode, 0, &(-libc::ENOSYS).to_le_bytes()),
        };
        if res.is_err() {
            break;
        }
    }
}

fn main() -> io::Result<()> {
    unsafe {
        libc::signal(libc::SIGINT, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGTERM, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGPIPE, libc::SIG_IGN);
    }

    let mut socket_path = PathBuf::from(DEFAULT_SOCKET);
    let mut mcud_path = PathBuf::from(DEFAULT_MCUD_SOCKET);
    let mut do_init = false;
    let mut no_shutdown = false;
    let mut idle_threshold_s: f64 = 3600.0;

    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--socket" => {
                if let Some(v) = args.next() {
                    socket_path = PathBuf::from(v);
                }
            }
            "--mcud-socket" => {
                if let Some(v) = args.next() {
                    mcud_path = PathBuf::from(v);
                }
            }
            "--init" => do_init = true,
            "--no-shutdown" => no_shutdown = true,
            "--threshold" => {
                if let Some(v) = args.next() {
                    if let Ok(t) = v.parse::<f64>() {
                        if t.is_finite() && t > 0.0 {
                            idle_threshold_s = t;
                        }
                    }
                }
            }
            _ => {}
        }
    }

    if do_init {
        initialize_hardware();
    }

    let (serial, serial_len) = read_soc_serial();
    let startup_s = monotonic_ms() / 1000.0;
    let shared = Arc::new(Mutex::new(SharedState {
        reply: PowerStateReply {
            serial,
            serial_len,
            profile: PROFILE_ACTIVE,
            ..Default::default()
        },
        fan_floor: 0,
        last_activity_s: startup_s,
    }));

    let listener = bind_unix_listener(&socket_path, 0o660, Some("gpio"))?;
    listener.set_nonblocking(true)?;

    let bg_shared = Arc::clone(&shared);
    let bg = thread::spawn(move || {
        let mut cpu_zones = [
            ThermalZone::new("cpu0-thermal"),
            ThermalZone::new("cpu1-thermal"),
            ThermalZone::new("cpu2-thermal"),
            ThermalZone::new("cpu3-thermal"),
            ThermalZone::new("cpu4-thermal"),
            ThermalZone::new("cpu5-thermal"),
            ThermalZone::new("cpu6-thermal"),
            ThermalZone::new("cpu7-thermal"),
        ];
        let mut gpu_zones = [
            ThermalZone::new("gpuss0-thermal"),
            ThermalZone::new("gpuss1-thermal"),
        ];
        let mut dsp_zone = ThermalZone::new("nspss0-thermal");
        let mut ddr_zone = ThermalZone::new("ddr-thermal");
        let mut fan = FanController::new();
        let mut mcud = McudClient::new(mcud_path);
        let mut last_tick_s = monotonic_ms() / 1000.0;
        let mut last_ssh_check_s = 0.0;
        let mut ssh_now = false;
        let mut last_fan_sent: u8 = 255;

        while !STOP.load(Ordering::Relaxed) {
            let now_s = monotonic_ms() / 1000.0;
            let dt_s = (now_s - last_tick_s).clamp(0.1, 10.0) as f32;
            last_tick_s = now_s;

            let mut cpu_c = [0.0f32; 8];
            let mut max_temp = 0.0f32;
            for (i, z) in cpu_zones.iter_mut().enumerate() {
                cpu_c[i] = z.read_c();
                max_temp = max_temp.max(cpu_c[i]);
            }
            let gpu_c = [gpu_zones[0].read_c(), gpu_zones[1].read_c()];
            max_temp = max_temp.max(gpu_c[0]).max(gpu_c[1]);
            let dsp_c = dsp_zone.read_c();
            let ddr_c = ddr_zone.read_c();
            max_temp = max_temp.max(dsp_c).max(ddr_c);

            let mcu_health = mcud.get_health();
            let (voltage_mv, current_ma, fan_rpm, _panda_fan, ignition) =
                mcu_health.unwrap_or((0, 0, 0, 0, false));

            let busy = Path::new("/run/vamos/vamosd/busy").exists();
            if now_s - last_ssh_check_s >= 15.0 {
                ssh_now = ssh_active();
                last_ssh_check_s = now_s;
            }
            let wd_file = read_watchdog_file();

            let (desired_fan, should_poweroff, profile) = {
                let mut st = bg_shared.lock().unwrap();
                let prev_status = st.reply.thermal_status;
                let offroad = !ignition && st.reply.profile == PROFILE_IDLE;
                let status = update_thermal_status(prev_status, max_temp, offroad);
                let fan_pid = fan.update(max_temp, ignition, dt_s);
                let fan_pct = fan_pid.max(st.fan_floor);

                if ssh_now || busy || ignition {
                    st.last_activity_s = st.last_activity_s.max(now_s);
                }
                st.last_activity_s = st.last_activity_s.max(wd_file);
                let idle_dt = now_s - st.last_activity_s;

                st.reply.sample_mono_ms = (now_s * 1000.0) as u64;
                st.reply.cpu_c = cpu_c;
                st.reply.gpu_c = gpu_c;
                st.reply.dsp_c = dsp_c;
                st.reply.ddr_c = ddr_c;
                st.reply.max_temp_c = max_temp;
                st.reply.voltage_mv = voltage_mv;
                st.reply.current_ma = current_ma;
                st.reply.fan_rpm = fan_rpm;
                st.reply.fan_pct = fan_pct;
                st.reply.thermal_status = status;
                st.reply.ignition = if ignition { 1 } else { 0 };
                st.reply.ssh_active = if ssh_now { 1 } else { 0 };
                st.reply.busy = if busy { 1 } else { 0 };

                (fan_pct, !no_shutdown && idle_dt > idle_threshold_s, st.reply.profile)
            };

            if mcu_health.is_some() && desired_fan != last_fan_sent {
                mcud.set_os_fan(desired_fan);
                last_fan_sent = desired_fan;
            }

            if should_poweroff {
                if let Ok(mut f) = OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open("/data/vamos/power-monitor.log")
                {
                    let _ = writeln!(f, "SHUTDOWN powerd mono={now_s:.3} threshold={idle_threshold_s}");
                    let _ = f.sync_all();
                }
                let _ = std::process::Command::new("/usr/local/sbin/poweroff").status();
                break;
            }

            // Adaptive polling: 2 s when idle and cool (< 65 C), 500 ms when active or warm.
            let sleep_ms = if profile == PROFILE_IDLE && max_temp < 65.0 && !ignition {
                2000
            } else {
                500
            };
            let mut slept = 0;
            while slept < sleep_ms && !STOP.load(Ordering::Relaxed) {
                let step = (sleep_ms - slept).min(200);
                thread::sleep(Duration::from_millis(step));
                slept += step;
            }
        }
    });

    let mut pfd = libc::pollfd {
        fd: listener.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    while !STOP.load(Ordering::Relaxed) {
        let ready = unsafe { libc::poll(&mut pfd, 1, 250) };
        if ready <= 0 {
            continue;
        }
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let s = Arc::clone(&shared);
                    thread::spawn(move || handle_client(stream, s));
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    let _ = bg.join();
    let _ = fs::remove_file(&socket_path);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fan_controller_matches_v0_bounds() {
        let mut fc = FanController::new();
        assert_eq!(fc.update(45.0, false, 1.0), 0);
        assert_eq!(fc.update(45.0, true, 1.0), 30);
        assert_eq!(fc.update(100.0, false, 1.0), 30);
        assert_eq!(fc.update(100.0, true, 1.0), 100);
    }

    #[test]
    fn thermal_hysteresis_matches_openpilot() {
        assert_eq!(update_thermal_status(THERMAL_OK, 70.0, false), THERMAL_OK);
        assert_eq!(update_thermal_status(THERMAL_OK, 76.0, true), THERMAL_CRITICAL);
        assert_eq!(update_thermal_status(THERMAL_OK, 96.5, false), THERMAL_OVERHEATED);
        assert_eq!(update_thermal_status(THERMAL_OVERHEATED, 90.0, false), THERMAL_OVERHEATED);
        assert_eq!(update_thermal_status(THERMAL_OVERHEATED, 87.5, false), THERMAL_OK);
    }
}
