//! `lightd`: VamOS AW21024 camera-board RGB + IR LED hardware daemon.
//!
//! Owns all `/sys/class/leds/asius:cam{2,3}:{red,green,blue}:{0..3}` and
//! `/sys/class/leds/asius:cam{2,3}:ir` endpoints with cached sysfs FDs, enforcing:
//!   - RGB LED thermal derating (30 mA @ 25 C -> 6 mA @ 80 C, capped at 18.52 mA full scale)
//!   - IR emitter max 81% (150 mA/board) + 1 s stale timeout
//!   - Combined CN1 0.5 A per-board current budget (sensor + IR + RGB <= 480 mA)
//!   - Kernel boot comet trigger restoration and system pairing/fault overrides
//!   - AW21024 hardware auto power-save (never rewrites unchanged zeros)

use std::ffi::CString;
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::socket::bind_unix_listener;
use vamos_ipc::{read_frame, write_frame};

const DEFAULT_SOCKET: &str = "/run/vamos/lightd.sock";
const DEFAULT_POWERD_SOCKET: &str = "/run/vamos/powerd.sock";
const LED_SYSFS_ROOT: &str = "/sys/class/leds";

pub const OP_SET_RGB: u16 = 0x0001; // payload: 8*3*f32 (96 bytes), or empty to release to comet; flags bit0=release on disconnect
pub const OP_SET_IR: u16 = 0x0002; // payload: [ir_pct: u8] (0..=100), refreshes 1 s watchdog; flags bit0=release on disconnect
pub const OP_SET_OVERRIDE: u16 = 0x0003; // payload: [kind: u8] (0=none,1=pairing,2=confirm,3=setup,4=fault)
pub const OP_GET_STATUS: u16 = 0x0004;

pub const FLAG_RELEASE_ON_CLOSE: u16 = 0x0001;

pub const OVERRIDE_NONE: u8 = 0;
pub const OVERRIDE_PAIRING: u8 = 1;
pub const OVERRIDE_CONFIRM: u8 = 2;
pub const OVERRIDE_SETUP: u8 = 3;
pub const OVERRIDE_FAULT: u8 = 4;

// Hardware ratings from docs/leds.md
const RGB_FULL_SCALE_MA: f32 = 18.52;
const IR_FULL_SCALE_MA: f32 = 184.5;
const IR_MAX_PCT: u8 = 81; // 150 mA per board (300 mA across cam2 + cam3)
const BOARD_BASE_MA: f32 = 70.0; // sensor + AW21024 controller quiescent budget
const BOARD_CN1_BUDGET_MA: f32 = 480.0; // safe margin under 500 mA CN1 contact rating
const IR_TIMEOUT_MS: f64 = 1000.0;
const DEFAULT_FALLBACK_TEMP_C: f32 = 80.0; // conservative 80 C derating without fresh thermal data

const POWERD_OP_GET_STATE: u16 = 0x0001;

/// Compute max allowed per-channel RGB brightness (0..=255) for `max_temp_c`.
/// Matches `ledd.py`: 30 mA @ 25 C falling linearly to 6 mA @ 80 C, capped at 18.52 mA.
pub fn thermal_rgb_limit(max_temp_c: f32) -> f32 {
    let temp = if max_temp_c.is_finite() {
        max_temp_c.clamp(25.0, 80.0)
    } else {
        80.0
    };
    let rated_ma = 30.0 + ((temp - 25.0) / 55.0) * (6.0 - 30.0);
    let allowed_ma = rated_ma.min(RGB_FULL_SCALE_MA).max(0.0);
    ((allowed_ma * 255.0 / RGB_FULL_SCALE_MA) + 1e-6).floor().clamp(0.0, 255.0)
}

/// Apply thermal cap and CN1 per-board 0.5 A combined current budget (IR + RGB) to 12 channels.
/// Preserves exact RGB color ratios when scaling down.
pub fn clamp_board_rgb(channels: &[f32; 12], ir_pct: u8, max_temp_c: f32) -> [f32; 12] {
    let limit = thermal_rgb_limit(max_temp_c);
    let mut out = [0.0f32; 12];
    let mut peak = 0.0f32;
    for (i, &v) in channels.iter().enumerate() {
        let clamped = if v.is_finite() { v.clamp(0.0, 255.0) } else { 0.0 };
        out[i] = clamped;
        peak = peak.max(clamped);
    }
    if peak > limit && peak > 0.0 {
        let s = limit / peak;
        for v in &mut out {
            *v *= s;
        }
    }

    let ir_ma = (ir_pct.min(IR_MAX_PCT) as f32 / 100.0) * IR_FULL_SCALE_MA;
    let rgb_budget_ma = (BOARD_CN1_BUDGET_MA - BOARD_BASE_MA - ir_ma).max(0.0);
    let rgb_ma: f32 = out.iter().map(|&v| (v / 255.0) * RGB_FULL_SCALE_MA).sum();
    if rgb_ma > rgb_budget_ma && rgb_ma > 0.0 {
        let s = rgb_budget_ma / rgb_ma;
        for v in &mut out {
            *v *= s;
        }
    }
    out
}

/// Map 8 logical LEDs (LED 1..8, each RGB) to cam2 (12 ch) and cam3 (12 ch).
/// Matches `vamosd/leds.py::camera_channels`.
pub fn map_leds_to_boards(leds: &[[f32; 3]; 8]) -> ([f32; 12], [f32; 12]) {
    let mut cam2 = [0.0f32; 12];
    let mut cam3 = [0.0f32; 12];
    // Reversed order: LED 8..5 -> cam2 packages 0..3; LED 4..1 -> cam3 packages 0..3
    for pkg in 0..4 {
        let c2 = leds[7 - pkg];
        cam2[pkg * 3] = c2[0];
        cam2[pkg * 3 + 1] = c2[1];
        cam2[pkg * 3 + 2] = c2[2];
        let c3 = leds[3 - pkg];
        cam3[pkg * 3] = c3[0];
        cam3[pkg * 3 + 1] = c3[1];
        cam3[pkg * 3 + 2] = c3[2];
    }
    (cam2, cam3)
}

const COLORS: [&str; 3] = ["red", "green", "blue"];

struct LedSysfsBoard {
    cam_num: u8,
    initialized: bool,
    maxima: [u32; 12],
    fds: [Option<OwnedFd>; 12],
    last_scaled: [Option<u32>; 12],
    ir_fd: Option<OwnedFd>,
    ir_max: u32,
    last_ir: Option<u32>,
}

impl LedSysfsBoard {
    fn new(cam_num: u8) -> Self {
        Self {
            cam_num,
            initialized: false,
            maxima: [65535; 12],
            fds: std::array::from_fn(|_| None),
            last_scaled: [None; 12],
            ir_fd: None,
            ir_max: 100,
            last_ir: None,
        }
    }

    fn channel_dir(&self, idx: usize) -> PathBuf {
        let pkg = idx / 3;
        let color = COLORS[idx % 3];
        Path::new(LED_SYSFS_ROOT).join(format!("asius:cam{}:{color}:{pkg}", self.cam_num))
    }

    fn ir_dir(&self) -> PathBuf {
        Path::new(LED_SYSFS_ROOT).join(format!("asius:cam{}:ir", self.cam_num))
    }

    fn open_write_fd(path: &Path) -> Option<OwnedFd> {
        let cpath = CString::new(path.to_string_lossy().as_bytes()).ok()?;
        let fd = unsafe { libc::open(cpath.as_ptr(), libc::O_WRONLY | libc::O_CLOEXEC) };
        if fd >= 0 {
            Some(unsafe { OwnedFd::from_raw_fd(fd) })
        } else {
            None
        }
    }

    fn write_u32_fd(fd: i32, val: u32) -> bool {
        let mut buf = [0u8; 16];
        let s = format!("{val}\n");
        let bytes = s.as_bytes();
        buf[..bytes.len()].copy_from_slice(bytes);
        let n = unsafe { libc::pwrite(fd, buf.as_ptr() as *const libc::c_void, bytes.len(), 0) };
        n == bytes.len() as isize
    }

    fn ensure_rgb_init(&mut self) -> bool {
        if self.initialized {
            return true;
        }
        for i in 0..12 {
            let dir = self.channel_dir(i);
            if !dir.join("brightness").exists() {
                return false;
            }
            if let Ok(raw) = fs::read_to_string(dir.join("max_brightness")) {
                if let Ok(m) = raw.trim().parse::<u32>() {
                    self.maxima[i] = m.max(1);
                }
            }
            let trig = dir.join("trigger");
            if trig.exists() {
                let _ = fs::write(&trig, "none");
            }
            self.fds[i] = Self::open_write_fd(&dir.join("brightness"));
            if self.fds[i].is_none() {
                return false;
            }
        }
        self.initialized = true;
        self.last_scaled = [None; 12];
        true
    }

    fn write_rgb(&mut self, channels: &[f32; 12]) {
        if !self.ensure_rgb_init() {
            return;
        }
        for i in 0..12 {
            let v = channels[i];
            let scaled = if v > 0.0 {
                ((v * self.maxima[i] as f32 / 255.0).round() as u32)
                    .max(1)
                    .min(self.maxima[i])
            } else {
                0
            };
            if self.last_scaled[i] == Some(scaled) {
                continue;
            }
            if let Some(ref fd) = self.fds[i] {
                if Self::write_u32_fd(fd.as_raw_fd(), scaled) {
                    self.last_scaled[i] = Some(scaled);
                } else {
                    self.initialized = false;
                    self.fds = std::array::from_fn(|_| None);
                    self.last_scaled = [None; 12];
                    return;
                }
            }
        }
    }

    fn restore_comet(&mut self) {
        for i in 0..12 {
            let pkg = i / 3;
            let color = COLORS[i % 3];
            let led_num = (if self.cam_num == 2 { 8 } else { 4 }) - pkg;
            let trig = self.channel_dir(i).join("trigger");
            if trig.exists() {
                let _ = fs::write(&trig, format!("asius-boot-{led_num}-{}", &color[..1]));
            }
        }
        self.initialized = false;
        self.fds = std::array::from_fn(|_| None);
        self.last_scaled = [None; 12];
    }

    fn write_ir(&mut self, ir_pct: u8) {
        let clamped = ir_pct.min(IR_MAX_PCT);
        if self.ir_fd.is_none() {
            let dir = self.ir_dir();
            if !dir.join("brightness").exists() {
                return;
            }
            if let Ok(raw) = fs::read_to_string(dir.join("max_brightness")) {
                if let Ok(m) = raw.trim().parse::<u32>() {
                    self.ir_max = m.max(1);
                }
            }
            self.ir_fd = Self::open_write_fd(&dir.join("brightness"));
        }
        let target = ((clamped as u32 * self.ir_max) + 50) / 100;
        if self.last_ir == Some(target) {
            return;
        }
        if let Some(ref fd) = self.ir_fd {
            if Self::write_u32_fd(fd.as_raw_fd(), target) {
                self.last_ir = Some(target);
            } else {
                self.ir_fd = None;
                self.last_ir = None;
            }
        }
    }
}

struct LightState {
    stack_rgb: Option<[[f32; 3]; 8]>,
    override_kind: u8,
    override_started_ms: f64,
    ir_pct: u8,
    ir_updated_ms: f64,
    max_temp_c: f32,
    comet_active: bool,
    dirty: bool,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
struct LightStatusReply {
    thermal_rgb_cap: f32,
    max_temp_c: f32,
    applied_ir_pct: u8,
    override_kind: u8,
    comet_active: u8,
    has_stack_rgb: u8,
}

impl LightStatusReply {
    fn to_bytes(&self) -> [u8; std::mem::size_of::<Self>()] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

fn read_max_temp_powerd(path: &Path, stream: &mut Option<UnixStream>, buf: &mut Vec<u8>) -> Option<f32> {
    if stream.is_none() {
        let s = UnixStream::connect(path).ok()?;
        let _ = s.set_read_timeout(Some(Duration::from_millis(100)));
        let _ = s.set_write_timeout(Some(Duration::from_millis(100)));
        *stream = Some(s);
    }
    let s = stream.as_mut()?;
    if write_frame(s, POWERD_OP_GET_STATE, 0, &[]).is_err() {
        *stream = None;
        return None;
    }
    match read_frame(s, buf) {
        Ok(Some(_)) if buf.len() >= 60 => {
            // PowerStateReply: sample_mono_ms(8) + cpu_c(32) + gpu_c(8) + dsp_c(4) + ddr_c(4) + max_temp_c(4) => offset 56..60
            let t = f32::from_le_bytes([buf[56], buf[57], buf[58], buf[59]]);
            if t.is_finite() && t > 0.0 {
                Some(t)
            } else {
                None
            }
        }
        _ => {
            *stream = None;
            None
        }
    }
}

fn uniform_leds(rgb: [f32; 3]) -> [[f32; 3]; 8] {
    [rgb; 8]
}

fn override_leds(kind: u8, now_ms: f64, started_ms: f64) -> Option<[[f32; 3]; 8]> {
    let elapsed_s = (now_ms - started_ms) / 1000.0;
    match kind {
        OVERRIDE_PAIRING => {
            let on = ((now_ms / 500.0) as u64) % 2 == 0;
            Some(uniform_leds(if on { [0.0, 0.0, 64.0] } else { [0.0, 0.0, 0.0] }))
        }
        OVERRIDE_CONFIRM => {
            let phase = elapsed_s.rem_euclid(2.0);
            let on = phase < 0.25 || (0.5..0.75).contains(&phase);
            Some(uniform_leds(if on { [64.0, 29.0, 0.0] } else { [0.0, 0.0, 0.0] }))
        }
        OVERRIDE_SETUP => Some(uniform_leds([64.0, 0.0, 64.0])),
        OVERRIDE_FAULT => Some(uniform_leds([64.0, 0.0, 0.0])),
        _ => None,
    }
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn handle_client(stream: UnixStream, shared: Arc<(Mutex<LightState>, Condvar)>) {
    let mut reader = io::BufReader::with_capacity(256, &stream);
    let mut writer = &stream;
    let mut req = Vec::with_capacity(256);
    let mut owned_rgb = false;
    let mut owned_ir = false;
    loop {
        let hdr = match read_frame(&mut reader, &mut req) {
            Ok(Some(h)) => h,
            _ => break,
        };
        let res = match hdr.opcode {
            OP_SET_RGB => {
                {
                    let mut st = shared.0.lock().unwrap();
                    if req.is_empty() {
                        st.stack_rgb = None;
                        owned_rgb = false;
                    } else if req.len() == 8 * 3 * 4 {
                        let mut leds = [[0.0f32; 3]; 8];
                        for i in 0..8 {
                            for c in 0..3 {
                                let off = (i * 3 + c) * 4;
                                leds[i][c] = f32::from_le_bytes([
                                    req[off],
                                    req[off + 1],
                                    req[off + 2],
                                    req[off + 3],
                                ]);
                            }
                        }
                        st.stack_rgb = Some(leds);
                        if (hdr.flags & FLAG_RELEASE_ON_CLOSE) != 0 {
                            owned_rgb = true;
                        }
                    }
                    st.dirty = true;
                }
                shared.1.notify_all();
                write_frame(&mut writer, OP_SET_RGB, 0, &[0])
            }
            OP_SET_IR => {
                let pct = req.first().copied().unwrap_or(0).min(IR_MAX_PCT);
                {
                    let mut st = shared.0.lock().unwrap();
                    st.ir_pct = pct;
                    st.ir_updated_ms = monotonic_ms();
                    st.dirty = true;
                }
                if (hdr.flags & FLAG_RELEASE_ON_CLOSE) != 0 {
                    owned_ir = pct > 0;
                }
                shared.1.notify_all();
                write_frame(&mut writer, OP_SET_IR, 0, &[pct])
            }
            OP_SET_OVERRIDE => {
                let kind = req.first().copied().unwrap_or(OVERRIDE_NONE);
                {
                    let mut st = shared.0.lock().unwrap();
                    if st.override_kind != kind {
                        st.override_kind = kind;
                        st.override_started_ms = monotonic_ms();
                        st.dirty = true;
                    }
                }
                shared.1.notify_all();
                write_frame(&mut writer, OP_SET_OVERRIDE, 0, &[kind])
            }
            OP_GET_STATUS => {
                let st = shared.0.lock().unwrap();
                let reply = LightStatusReply {
                    thermal_rgb_cap: thermal_rgb_limit(st.max_temp_c),
                    max_temp_c: st.max_temp_c,
                    applied_ir_pct: st.ir_pct,
                    override_kind: st.override_kind,
                    comet_active: if st.comet_active { 1 } else { 0 },
                    has_stack_rgb: if st.stack_rgb.is_some() { 1 } else { 0 },
                };
                write_frame(&mut writer, OP_GET_STATUS, 0, &reply.to_bytes())
            }
            _ => write_frame(&mut writer, hdr.opcode, 0, &(-libc::ENOSYS).to_le_bytes()),
        };
        if res.is_err() {
            break;
        }
    }
    if owned_rgb || owned_ir {
        {
            let mut st = shared.0.lock().unwrap();
            if owned_rgb {
                st.stack_rgb = None;
            }
            if owned_ir {
                st.ir_pct = 0;
            }
            st.dirty = true;
        }
        shared.1.notify_all();
    }
}

fn main() -> io::Result<()> {
    unsafe {
        libc::signal(libc::SIGINT, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGTERM, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGPIPE, libc::SIG_IGN);
    }

    let mut socket_path = PathBuf::from(DEFAULT_SOCKET);
    let mut powerd_path = PathBuf::from(DEFAULT_POWERD_SOCKET);
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--socket" => {
                if let Some(v) = args.next() {
                    socket_path = PathBuf::from(v);
                }
            }
            "--powerd-socket" => {
                if let Some(v) = args.next() {
                    powerd_path = PathBuf::from(v);
                }
            }
            _ => {}
        }
    }

    let shared = Arc::new((
        Mutex::new(LightState {
            stack_rgb: None,
            override_kind: OVERRIDE_NONE,
            override_started_ms: 0.0,
            ir_pct: 0,
            ir_updated_ms: 0.0,
            max_temp_c: DEFAULT_FALLBACK_TEMP_C,
            comet_active: false,
            dirty: true,
        }),
        Condvar::new(),
    ));

    let listener = bind_unix_listener(&socket_path, 0o660, Some("gpio"))?;
    listener.set_nonblocking(true)?;

    let bg_shared = Arc::clone(&shared);
    let bg = thread::spawn(move || {
        let mut cam2 = LedSysfsBoard::new(2);
        let mut cam3 = LedSysfsBoard::new(3);
        cam2.write_ir(0);
        cam3.write_ir(0);

        let mut powerd_stream: Option<UnixStream> = None;
        let mut powerd_buf = Vec::with_capacity(128);
        let mut last_temp_poll_ms = -1e9f64;

        while !STOP.load(Ordering::Relaxed) {
            let now_ms = monotonic_ms();
            if now_ms - last_temp_poll_ms >= 2000.0 {
                let temp = read_max_temp_powerd(&powerd_path, &mut powerd_stream, &mut powerd_buf)
                    .unwrap_or(DEFAULT_FALLBACK_TEMP_C);
                let mut st = bg_shared.0.lock().unwrap();
                if (st.max_temp_c - temp).abs() >= 0.5 {
                    st.max_temp_c = temp;
                    st.dirty = true;
                }
                last_temp_poll_ms = now_ms;
            }

            let (desired_leds, ir_pct, max_temp_c, animate, needs_comet) = {
                let mut st = bg_shared.0.lock().unwrap();
                if st.ir_pct > 0 && (now_ms - st.ir_updated_ms) > IR_TIMEOUT_MS {
                    st.ir_pct = 0;
                    st.dirty = true;
                }
                let ov = override_leds(st.override_kind, now_ms, st.override_started_ms);
                let anim = matches!(st.override_kind, OVERRIDE_PAIRING | OVERRIDE_CONFIRM);
                let target = ov.or(st.stack_rgb);
                let want_comet = target.is_none();
                let need_restore_comet = want_comet && !st.comet_active;
                if !st.dirty && !anim && !need_restore_comet {
                    (None, st.ir_pct, st.max_temp_c, false, false)
                } else {
                    st.dirty = false;
                    st.comet_active = want_comet;
                    (target, st.ir_pct, st.max_temp_c, anim, need_restore_comet)
                }
            };

            cam2.write_ir(ir_pct);
            cam3.write_ir(ir_pct);

            if needs_comet {
                cam2.restore_comet();
                cam3.restore_comet();
            } else if let Some(leds) = desired_leds {
                let (c2_raw, c3_raw) = map_leds_to_boards(&leds);
                let c2 = clamp_board_rgb(&c2_raw, ir_pct, max_temp_c);
                let c3 = clamp_board_rgb(&c3_raw, ir_pct, max_temp_c);
                cam2.write_rgb(&c2);
                cam3.write_rgb(&c3);
            }

            let wait_ms = if animate {
                50
            } else if ir_pct > 0 {
                250
            } else {
                2000
            };
            let guard = bg_shared.0.lock().unwrap();
            if !guard.dirty && !STOP.load(Ordering::Relaxed) {
                let _ = bg_shared
                    .1
                    .wait_timeout(guard, Duration::from_millis(wait_ms));
            }
        }

        cam2.write_ir(0);
        cam3.write_ir(0);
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

    shared.1.notify_all();
    let _ = bg.join();
    let _ = fs::remove_file(&socket_path);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn thermal_derating_matches_leds_spec() {
        // <= 51 C: full scale 18.52 mA -> 255
        assert_eq!(thermal_rgb_limit(25.0), 255.0);
        assert_eq!(thermal_rgb_limit(50.0), 255.0);
        // 80 C: 6 mA / 18.52 mA * 255 = 82.6 -> 82
        assert_eq!(thermal_rgb_limit(80.0), 82.0);
        assert_eq!(thermal_rgb_limit(f32::NAN), 82.0);
    }

    #[test]
    fn cn1_current_cap_enforced_with_full_ir() {
        // Full white RGB (12 * 18.52 = 222.2 mA) + full IR 81% (149.4 mA) + base (70 mA) = 441.6 mA < 480 mA
        let full = [255.0f32; 12];
        let clamped = clamp_board_rgb(&full, 81, 40.0);
        let rgb_ma: f32 = clamped.iter().map(|&v| v / 255.0 * RGB_FULL_SCALE_MA).sum();
        let total_ma = BOARD_BASE_MA + (81.0 / 100.0) * IR_FULL_SCALE_MA + rgb_ma;
        assert!(total_ma <= BOARD_CN1_BUDGET_MA + 0.1);
        // At 80 C, thermal limit scales all channels down to <= 82
        let hot = clamp_board_rgb(&full, 81, 80.0);
        assert!(hot.iter().all(|&v| v <= 82.1));
    }
}
