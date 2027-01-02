//! `gnssd`: VamOS onboard UART14 UBX-M10050 GNSS daemon.
//!
//! Owns onboard GNSS hardware transport and GPS UTC clock sync via `vamos-clock`.
//! Holds `GPIO56` (`GNSS_PWR_EN`) high only while subscribers are active, configures the M10 at
//! 38400 -> 115200 baud in RAM with full `UBX-CFG-VALGET` verification, saves/restores
//! `/data/vamos/gnss/onboard.{ubx,position.ubx}`, syncs fresh GPS UTC to `vamos-clock`,
//! and broadcasts parsed `GnssFix` + raw UBX frames over `/run/vamos/gnssd.sock`.

use std::collections::VecDeque;
use std::ffi::CString;
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::gpio::GpioOutput;
use vamos_ipc::socket::bind_unix_listener;
use vamos_ipc::{read_frame, write_frame};

const DEFAULT_SOCKET: &str = "/run/vamos/gnssd.sock";
const GNSS_PORT: &str = "/dev/gnss";
const GNSS_PWR_EN_GPIO: u32 = 56;
const ASSIST_DIR: &str = "/data/vamos/gnss";
const CLOCK_STATE_PATH: &str = "/run/vamos-clock.json";
const TIME_SYNCED_PATH: &str = "/run/vamos-time-synced";

const CFG_UART1_BAUDRATE: u32 = 0x4052_0001;
const INIT_BAUD: libc::speed_t = libc::B38400;
const RUN_BAUD: libc::speed_t = libc::B115200;
const RUN_BAUD_VAL: u32 = 115_200;

const CONFIG_KEYS: &[(u32, usize, u32)] = &[
    (0x3021_0001, 2, 200), // CFG-RATE-MEAS: 5 Hz
    (0x3021_0002, 2, 1),   // CFG-RATE-NAV
    (0x2011_0021, 1, 4),   // CFG-NAVSPG-DYNMODEL: automotive
    (0x1011_0025, 1, 1),   // CFG-NAVSPG-ACKAIDING
    (0x1074_0001, 1, 1),   // CFG-UART1OUTPROT-UBX
    (0x1074_0002, 1, 0),   // CFG-UART1OUTPROT-NMEA
    (0x2091_0007, 1, 1),   // CFG-MSGOUT-UBX_NAV_PVT_UART1
    (0x2091_0016, 1, 5),   // CFG-MSGOUT-UBX_NAV_SAT_UART1 (1 Hz)
    (0x2091_035A, 1, 5),   // CFG-MSGOUT-UBX_MON_RF_UART1 (1 Hz)
    (0x1041_000D, 1, 1),   // CFG-ITFM-ENABLE
    (0x1023_0001, 1, 1),   // CFG-ANA-USE_ANA
    (0x1031_000D, 1, 0),   // CFG-SIGNAL-BDS_B1_ENA: off
    (0x1031_000F, 1, 1),   // CFG-SIGNAL-BDS_B1C_ENA: on
    (0x1031_0025, 1, 0),   // CFG-SIGNAL-GLO_ENA: off
];

pub const OP_SUB_GNSS: u16 = 0x0001; // receives OP_FIX and OP_RAW_UBX frames
pub const OP_GET_FIX: u16 = 0x0002;
pub const OP_FIX: u16 = 0x0010; // fixed 88-byte GnssFix
pub const OP_RAW_UBX: u16 = 0x0011; // raw validated UBX frame bytes

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct GnssFix {
    pub mono_ns: u64,
    pub unix_time_ms: i64,
    pub lat_deg: f64,
    pub lon_deg: f64,
    pub alt_m: f64,
    pub vel_ned_mps: [f32; 3],
    pub speed_mps: f32,
    pub bearing_deg: f32,
    pub h_acc_m: f32,
    pub v_acc_m: f32,
    pub s_acc_mps: f32,
    pub b_acc_deg: f32,
    pub itow_ms: u32,
    pub num_sv: u8,
    pub fix_type: u8,
    pub has_fix: u8,
    pub valid: u8,
    pub _pad: [u8; 4],
}

const _: () = assert!(std::mem::size_of::<GnssFix>() == 88);

impl GnssFix {
    fn to_bytes(&self) -> [u8; std::mem::size_of::<Self>()] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

pub fn ubx_packet(cls: u8, mid: u8, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(8 + payload.len());
    out.push(0xB5);
    out.push(0x62);
    out.push(cls);
    out.push(mid);
    out.extend_from_slice(&(payload.len() as u16).to_le_bytes());
    out.extend_from_slice(payload);
    let (mut a, mut b) = (0u8, 0u8);
    for &byte in &out[2..] {
        a = a.wrapping_add(byte);
        b = b.wrapping_add(a);
    }
    out.push(a);
    out.push(b);
    out
}

pub struct UbxFramer {
    buf: Vec<u8>,
}

impl UbxFramer {
    pub fn new() -> Self {
        Self {
            buf: Vec::with_capacity(4096),
        }
    }

    pub fn reset(&mut self) {
        self.buf.clear();
    }

    pub fn push(&mut self, data: &[u8]) -> Vec<Vec<u8>> {
        self.buf.extend_from_slice(data);
        let mut frames = Vec::new();
        let mut pos = 0usize;
        while pos + 8 <= self.buf.len() {
            if self.buf[pos] != 0xB5 || self.buf[pos + 1] != 0x62 {
                pos += 1;
                continue;
            }
            let plen = u16::from_le_bytes([self.buf[pos + 4], self.buf[pos + 5]]) as usize;
            if plen > 4096 {
                pos += 2;
                continue;
            }
            let total = 8 + plen;
            if pos + total > self.buf.len() {
                break;
            }
            let frame = &self.buf[pos..pos + total];
            let (mut a, mut b) = (0u8, 0u8);
            for &byte in &frame[2..total - 2] {
                a = a.wrapping_add(byte);
                b = b.wrapping_add(a);
            }
            if a == frame[total - 2] && b == frame[total - 1] {
                frames.push(frame.to_vec());
                pos += total;
            } else {
                pos += 2;
            }
        }
        if pos > 0 {
            self.buf.drain(..pos);
        }
        frames
    }
}

/// Civil date (UTC) to Unix epoch seconds (Howard Hinnant algorithm, zero dependencies).
fn utc_to_unix_s(year: i32, month: u32, day: u32, hour: u32, min: u32, sec: u32) -> Option<i64> {
    if !(2020..=2100).contains(&year)
        || !(1..=12).contains(&month)
        || !(1..=31).contains(&day)
        || hour > 23
        || min > 59
        || sec > 60
    {
        return None;
    }
    let y = if month <= 2 { year - 1 } else { year } as i64;
    let m = month as i64;
    let d = day as i64;
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    Some(days * 86_400 + (hour as i64) * 3600 + (min as i64) * 60 + (sec as i64))
}

/// Unix epoch seconds to UTC civil date/time (inverse Howard Hinnant algorithm).
fn unix_s_to_utc(unix_s: i64) -> (u16, u8, u8, u8, u8, u8) {
    let days = unix_s.div_euclid(86_400);
    let sod = unix_s.rem_euclid(86_400) as u32;
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = (y + if m <= 2 { 1 } else { 0 }) as u16;
    let hour = (sod / 3600) as u8;
    let min = ((sod % 3600) / 60) as u8;
    let sec = (sod % 60) as u8;
    (year, m as u8, d as u8, hour, min, sec)
}

fn json_number_field(raw: &str, key: &str) -> Option<f64> {
    let needle = format!("\"{key}\"");
    raw.split(&needle)
        .nth(1)
        .and_then(|s| s.split(':').nth(1))
        .and_then(|s| {
            let tok = s
                .trim_start()
                .split(|c: char| c == ',' || c == '}' || c.is_whitespace())
                .next()?;
            tok.parse::<f64>().ok()
        })
        .filter(|v| v.is_finite())
}

/// Build UBX-MGA-INI-TIME_UTC from the system clock if VamOS synced it this boot.
fn build_time_packet() -> Option<Vec<u8>> {
    let raw = fs::read_to_string(CLOCK_STATE_PATH).ok()?;
    if !raw.contains("\"source\"") {
        return None;
    }
    let pending = if raw.contains("\"slew\"") {
        json_number_field(&raw, "offset").map(f64::abs).unwrap_or(0.0)
    } else {
        0.0
    };
    let acc_f = (2.0 + pending).ceil();
    if !acc_f.is_finite() || acc_f < 0.0 || acc_f > u16::MAX as f64 {
        return None;
    }
    let accuracy = acc_f as u16;
    let dur = SystemTime::now().duration_since(UNIX_EPOCH).ok()?;
    let (year, month, day, hour, min, sec) = unix_s_to_utc(dur.as_secs() as i64);
    let mut payload = [0u8; 24];
    payload[0] = 0x10; // MGA-INI-TIME_UTC
    payload[3] = (-128i8) as u8; // unknown leap seconds
    payload[4..6].copy_from_slice(&year.to_le_bytes());
    payload[6] = month;
    payload[7] = day;
    payload[8] = hour;
    payload[9] = min;
    payload[10] = sec;
    payload[12..16].copy_from_slice(&(dur.subsec_nanos()).to_le_bytes());
    payload[16..18].copy_from_slice(&accuracy.to_le_bytes());
    Some(ubx_packet(0x13, 0x40, &payload))
}

fn read_api_origin() -> Option<String> {
    let setting_path = Path::new("/data/vamos/settings/ApiHost");
    let raw = match fs::read_to_string(setting_path) {
        Ok(s) => s,
        Err(e) if e.kind() == io::ErrorKind::NotFound => "https://api.asius.ai".to_string(),
        Err(_) => return None,
    };
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() || !trimmed.starts_with("https://") || trimmed.contains(char::is_whitespace) {
        return None;
    }
    Some(trimmed.to_string())
}

struct OrbitDownloader {
    rx: Arc<Mutex<Option<Option<Vec<Vec<u8>>>>>>,
    running: bool,
    next_try_ms: f64,
    retry_ms: f64,
}

impl OrbitDownloader {
    fn new() -> Self {
        Self {
            rx: Arc::new(Mutex::new(None)),
            running: false,
            next_try_ms: 0.0,
            retry_ms: 10_000.0,
        }
    }

    fn start(&mut self, now_ms: f64) {
        if self.running || now_ms < self.next_try_ms {
            return;
        }
        let Some(origin) = read_api_origin() else {
            self.next_try_ms = now_ms + 300_000.0;
            return;
        };
        self.running = true;
        let rx = Arc::clone(&self.rx);
        let url = format!("{origin}/v1/gnss/ubx-mga-gps-eph");
        thread::spawn(move || {
            let result = Command::new("curl")
                .args([
                    "-fsS",
                    "--max-time",
                    "30",
                    "--connect-timeout",
                    "5",
                    "--max-filesize",
                    "16384",
                    &url,
                ])
                .output()
                .ok()
                .filter(|o| o.status.success() && o.stdout.len() <= 16_384)
                .map(|o| {
                    let mut f = UbxFramer::new();
                    f.push(&o.stdout)
                        .into_iter()
                        .filter(|fr| fr[2] == 0x13 && fr[3] == 0x00 && fr.len() == 76 && fr[6] == 1)
                        .collect::<Vec<_>>()
                })
                .filter(|frames| !frames.is_empty());
            *rx.lock().unwrap() = Some(result);
        });
    }

    fn poll(&mut self, now_ms: f64) -> Vec<Vec<u8>> {
        let taken = self.rx.lock().unwrap().take();
        let Some(res) = taken else {
            return Vec::new();
        };
        self.running = false;
        match res {
            Some(frames) => {
                self.next_try_ms = now_ms + 3_600_000.0;
                self.retry_ms = 10_000.0;
                eprintln!("gnssd: downloaded {} GPS ephemeris frames", frames.len());
                frames
            }
            None => {
                self.next_try_ms = now_ms + self.retry_ms;
                self.retry_ms = (self.retry_ms * 2.0).min(600_000.0);
                Vec::new()
            }
        }
    }
}

fn prune_disconnected(subs: &Arc<Mutex<Vec<UnixStream>>>, sub_count: &Arc<AtomicUsize>) {
    let mut guard = subs.lock().unwrap();
    guard.retain(|s| {
        let mut pfd = libc::pollfd {
            fd: s.as_raw_fd(),
            events: libc::POLLHUP | libc::POLLERR,
            revents: 0,
        };
        let r = unsafe { libc::poll(&mut pfd, 1, 0) };
        r == 0 && (pfd.revents & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL)) == 0
    });
    sub_count.store(guard.len(), Ordering::Relaxed);
}

fn parse_nav_pvt(payload: &[u8], mono_ns: u64) -> Option<(GnssFix, u8, u8, u8, i32, i32, i32)> {
    if payload.len() != 92 {
        return None;
    }
    let itow = u32::from_le_bytes([payload[0], payload[1], payload[2], payload[3]]);
    let year = u16::from_le_bytes([payload[4], payload[5]]) as i32;
    let month = payload[6] as u32;
    let day = payload[7] as u32;
    let hour = payload[8] as u32;
    let min = payload[9] as u32;
    let sec = payload[10] as u32;
    let valid_bits = payload[11];
    let nano = i32::from_le_bytes([payload[16], payload[17], payload[18], payload[19]]);
    let fix_type = payload[20];
    let flags = payload[21];
    let flags2 = payload[22];
    let num_sv = payload[23];
    let lon_1e7 = i32::from_le_bytes([payload[24], payload[25], payload[26], payload[27]]);
    let lat_1e7 = i32::from_le_bytes([payload[28], payload[29], payload[30], payload[31]]);
    let height_mm = i32::from_le_bytes([payload[32], payload[33], payload[34], payload[35]]);
    let h_acc_mm = u32::from_le_bytes([payload[40], payload[41], payload[42], payload[43]]);
    let v_acc_mm = u32::from_le_bytes([payload[44], payload[45], payload[46], payload[47]]);
    let vel_n = i32::from_le_bytes([payload[48], payload[49], payload[50], payload[51]]);
    let vel_e = i32::from_le_bytes([payload[52], payload[53], payload[54], payload[55]]);
    let vel_d = i32::from_le_bytes([payload[56], payload[57], payload[58], payload[59]]);
    let g_speed = i32::from_le_bytes([payload[60], payload[61], payload[62], payload[63]]);
    let head_mot = i32::from_le_bytes([payload[64], payload[65], payload[66], payload[67]]);
    let s_acc = u32::from_le_bytes([payload[68], payload[69], payload[70], payload[71]]);
    let head_acc = u32::from_le_bytes([payload[72], payload[73], payload[74], payload[75]]);
    let flags3 = u16::from_le_bytes([payload[78], payload[79]]);

    let has_fix = (flags & 1) != 0 && fix_type == 3 && (flags3 & 1) == 0;
    let raw_unix_ms = utc_to_unix_s(year, month, day, hour, min, sec)
        .map(|s| s * 1000 + (nano as i64) / 1_000_000)
        .unwrap_or(0);
    // On a 3D fix, M10 already applies its built-in 18 s GPS-UTC offset without waiting for
    // the leap-second subframe (fullyResolved). Without a fix, require satellite confirmation.
    let time_valid = ((has_fix && (valid_bits & 3) == 3)
        || ((valid_bits & 7) == 7 && (flags2 & 0xC0) == 0xC0))
        && raw_unix_ms > 0;

    let fix = GnssFix {
        mono_ns,
        unix_time_ms: if time_valid { raw_unix_ms } else { 0 },
        lat_deg: lat_1e7 as f64 * 1e-7,
        lon_deg: lon_1e7 as f64 * 1e-7,
        alt_m: height_mm as f64 * 1e-3,
        vel_ned_mps: [
            vel_n as f32 * 1e-3,
            vel_e as f32 * 1e-3,
            vel_d as f32 * 1e-3,
        ],
        speed_mps: g_speed as f32 * 1e-3,
        bearing_deg: head_mot as f32 * 1e-5,
        h_acc_m: h_acc_mm as f32 * 1e-3,
        v_acc_m: v_acc_mm as f32 * 1e-3,
        s_acc_mps: s_acc as f32 * 1e-3,
        b_acc_deg: head_acc as f32 * 1e-5,
        itow_ms: itow,
        num_sv,
        fix_type,
        has_fix: if has_fix { 1 } else { 0 },
        valid: if has_fix || time_valid { 1 } else { 0 },
        _pad: [0; 4],
    };
    Some((fix, valid_bits, flags, flags3 as u8, lat_1e7, lon_1e7, height_mm))
}

struct SerialPort {
    fd: OwnedFd,
}

impl SerialPort {
    fn open(path: &str, baud: libc::speed_t) -> io::Result<Self> {
        let cpath = CString::new(path).unwrap();
        let fd = unsafe {
            libc::open(
                cpath.as_ptr(),
                libc::O_RDWR | libc::O_NOCTTY | libc::O_NONBLOCK | libc::O_CLOEXEC,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let owned = unsafe { OwnedFd::from_raw_fd(fd) };
        unsafe {
            libc::ioctl(owned.as_raw_fd(), libc::TIOCEXCL as _);
        }
        let port = Self { fd: owned };
        port.set_baud(baud)?;
        Ok(port)
    }

    fn set_baud(&self, baud: libc::speed_t) -> io::Result<()> {
        let mut tio: libc::termios = unsafe { std::mem::zeroed() };
        if unsafe { libc::tcgetattr(self.fd.as_raw_fd(), &mut tio) } < 0 {
            return Err(io::Error::last_os_error());
        }
        unsafe {
            libc::cfmakeraw(&mut tio);
            libc::cfsetispeed(&mut tio, baud);
            libc::cfsetospeed(&mut tio, baud);
        }
        tio.c_cflag |= libc::CLOCAL | libc::CREAD | libc::CS8;
        tio.c_cflag &= !(libc::PARENB | libc::CSTOPB | libc::CRTSCTS);
        if unsafe { libc::tcsetattr(self.fd.as_raw_fd(), libc::TCSANOW, &tio) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn write_all(&self, data: &[u8]) -> io::Result<()> {
        let mut off = 0;
        while off < data.len() {
            let n = unsafe {
                libc::write(
                    self.fd.as_raw_fd(),
                    data[off..].as_ptr() as *const libc::c_void,
                    data.len() - off,
                )
            };
            if n > 0 {
                off += n as usize;
            } else if n < 0 {
                let err = io::Error::last_os_error();
                if err.kind() == io::ErrorKind::WouldBlock || err.kind() == io::ErrorKind::Interrupted {
                    thread::sleep(Duration::from_millis(2));
                    continue;
                }
                return Err(err);
            }
        }
        Ok(())
    }

    fn flush(&self) {
        unsafe {
            libc::tcdrain(self.fd.as_raw_fd());
        }
    }

    fn reset_input(&self) {
        unsafe {
            libc::tcflush(self.fd.as_raw_fd(), libc::TCIFLUSH);
        }
    }

    fn read_available(&self, buf: &mut [u8], timeout_ms: i32) -> io::Result<usize> {
        let mut pfd = libc::pollfd {
            fd: self.fd.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let ready = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
        if ready <= 0 {
            return Ok(0);
        }
        let n = unsafe {
            libc::read(
                self.fd.as_raw_fd(),
                buf.as_mut_ptr() as *mut libc::c_void,
                buf.len(),
            )
        };
        if n >= 0 {
            Ok(n as usize)
        } else {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::WouldBlock || err.kind() == io::ErrorKind::Interrupted {
                Ok(0)
            } else {
                Err(err)
            }
        }
    }
}

fn m10_request(
    port: &SerialPort,
    framer: &mut UbxFramer,
    cls: u8,
    mid: u8,
    payload: &[u8],
    timeout_ms: f64,
) -> io::Result<Vec<u8>> {
    port.write_all(&ubx_packet(cls, mid, payload))?;
    let deadline = monotonic_ms() + timeout_ms;
    let mut rx = [0u8; 4096];
    while monotonic_ms() < deadline {
        let rem = ((deadline - monotonic_ms()).clamp(1.0, 100.0)) as i32;
        let n = port.read_available(&mut rx, rem)?;
        if n == 0 {
            continue;
        }
        for frame in framer.push(&rx[..n]) {
            if frame[2] == cls && frame[3] == mid {
                return Ok(frame[6..frame.len() - 2].to_vec());
            }
            if frame[2] == 0x05 && (frame[3] == 0x00 || frame[3] == 0x01) {
                let p = &frame[6..frame.len() - 2];
                if p.len() >= 2 && p[0] == cls && p[1] == mid {
                    if frame[3] == 0x00 {
                        return Err(io::Error::new(io::ErrorKind::Other, "M10 NAK"));
                    }
                    return Ok(Vec::new());
                }
            }
        }
    }
    Err(io::Error::new(io::ErrorKind::TimedOut, "M10 response timeout"))
}

fn configure_m10(port: &SerialPort, framer: &mut UbxFramer) -> io::Result<()> {
    let mut version = None;
    for _ in 0..6 {
        if let Ok(v) = m10_request(port, framer, 0x0A, 0x04, &[], 500.0) {
            version = Some(v);
            break;
        }
    }
    let ver = version.ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "M10 MON-VER timeout"))?;
    let hw_ok = ver.len() >= 40
        && ver[30..40].split(|&b| b == 0).next() == Some(b"000A0000")
        && ver.windows(13).any(|w| w == b"PROTVER=34.10");
    if !hw_ok {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "unsupported GNSS receiver"));
    }

    // Switch UART1 to 115200 baud in RAM
    let mut baud_payload = vec![0x00, 0x01, 0x00, 0x00];
    baud_payload.extend_from_slice(&CFG_UART1_BAUDRATE.to_le_bytes());
    baud_payload.extend_from_slice(&RUN_BAUD_VAL.to_le_bytes());
    port.write_all(&ubx_packet(0x06, 0x8A, &baud_payload))?;
    port.flush();
    thread::sleep(Duration::from_millis(20));
    port.set_baud(RUN_BAUD)?;
    port.reset_input();
    framer.reset();

    // Apply RAM-only configuration
    let mut cfg = vec![0x00, 0x01, 0x00, 0x00];
    for &(key, size, val) in CONFIG_KEYS {
        cfg.extend_from_slice(&key.to_le_bytes());
        cfg.extend_from_slice(&val.to_le_bytes()[..size]);
    }
    m10_request(port, framer, 0x06, 0x8A, &cfg, 2000.0)?;

    // Single-roundtrip UBX-CFG-VALGET readback verification
    let mut poll_req = vec![0x00, 0x00, 0x00, 0x00];
    for &(key, _, _) in CONFIG_KEYS {
        poll_req.extend_from_slice(&key.to_le_bytes());
    }
    poll_req.extend_from_slice(&CFG_UART1_BAUDRATE.to_le_bytes());
    let reply = m10_request(port, framer, 0x06, 0x8B, &poll_req, 2000.0)?;
    let expected_len = 4 + CONFIG_KEYS.iter().map(|&(_, s, _)| 4 + s).sum::<usize>() + 8;
    if reply.len() != expected_len {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "M10 config readback length mismatch",
        ));
    }
    let mut pos = 4usize;
    for &(key, size, val) in CONFIG_KEYS
        .iter()
        .chain(std::iter::once(&(CFG_UART1_BAUDRATE, 4, RUN_BAUD_VAL)))
    {
        let rk = u32::from_le_bytes([reply[pos], reply[pos + 1], reply[pos + 2], reply[pos + 3]]);
        let mut rv_bytes = [0u8; 4];
        rv_bytes[..size].copy_from_slice(&reply[pos + 4..pos + 4 + size]);
        let rv = u32::from_le_bytes(rv_bytes);
        if rk != key || rv != val {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "M10 config readback value mismatch",
            ));
        }
        pos += 4 + size;
    }

    port.reset_input();
    framer.reset();
    Ok(())
}

fn should_load_assistance(clock_synced: bool, age_s: Option<f64>, max_age_s: Option<f64>) -> bool {
    let Some(limit) = max_age_s else {
        return true;
    };
    if !clock_synced {
        return true;
    }
    age_s.is_some_and(|age| age < limit)
}

fn load_assistance(pending: &mut VecDeque<Vec<u8>>) {
    let clock_synced = Path::new(TIME_SYNCED_PATH).exists();
    for (fname, cls, mid, max_age_s) in [
        ("onboard.position.ubx", 0x13u8, 0x40u8, Some(7.0 * 86400.0)),
        ("onboard.ubx", 0x13u8, 0x80u8, None),
    ] {
        let primary = Path::new(ASSIST_DIR).join(fname);
        let p = if primary.exists() {
            primary
        } else {
            Path::new("/data/gnss").join(fname)
        };
        let Ok(meta) = fs::metadata(&p) else { continue };
        let age_s = meta.modified().ok().and_then(|mtime| match SystemTime::now().duration_since(mtime) {
            Ok(d) => Some(d.as_secs_f64()),
            Err(e) if e.duration() < Duration::from_secs(60) => Some(0.0),
            Err(_) => None,
        });
        if !should_load_assistance(clock_synced, age_s, max_age_s) {
            continue;
        }
        if let Ok(data) = fs::read(&p) {
            let mut f = UbxFramer::new();
            for frame in f.push(&data) {
                if frame[2] == cls && frame[3] == mid {
                    pending.push_back(frame);
                }
            }
        }
    }
}

fn save_atomic(path: &Path, data: &[u8]) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let tmp = path.with_extension("tmp");
    if fs::write(&tmp, data).is_ok() {
        let _ = fs::rename(&tmp, path);
    }
}

fn maybe_sync_clock(unix_ms: i64, sample_mono_s: f64, last_sync_s: &mut f64) {
    if unix_ms <= 0 {
        return;
    }
    let now_s = monotonic_ms() / 1000.0;
    if !(0.0..=2.0).contains(&(now_s - sample_mono_s)) {
        return;
    }
    let since_last = now_s - *last_sync_s;
    if since_last < 10.0 {
        return;
    }
    // Skip if NTS synced within the last 10 minutes
    if let Ok(raw) = fs::read_to_string(CLOCK_STATE_PATH) {
        if raw.contains("\"source\":\"nts\"") || raw.contains("\"source\": \"nts\"") {
            if let Some(nts_mono) = json_number_field(&raw, "monotonic") {
                if (0.0..600.0).contains(&(now_s - nts_mono)) {
                    return;
                }
            }
        }
    }
    let wall_s = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let gps_s = unix_ms as f64 / 1000.0;
    // Step immediately if never synced or behind GPS by >= 0.5 s; otherwise refresh every 300 s
    // (including when ahead of GPS while kernel adjtimex slews backward).
    let needs = !Path::new(TIME_SYNCED_PATH).exists()
        || (gps_s - wall_s) >= 0.5
        || since_last >= 300.0;
    if needs {
        let _ = Command::new("/usr/bin/vamos-clock")
            .args([
                "sync",
                "--source",
                "gps",
                "--unix-ms",
                &unix_ms.to_string(),
                "--sample-mono",
                &format!("{sample_mono_s:.3}"),
            ])
            .status();
        *last_sync_s = now_s;
    }
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn gnss_worker(
    subs: Arc<Mutex<Vec<UnixStream>>>,
    sub_count: Arc<AtomicUsize>,
    wake: Arc<(Mutex<()>, Condvar)>,
    latest: Arc<Mutex<GnssFix>>,
) {
    let mut rx = [0u8; 4096];
    let mut last_clock_sync_s = -1e9f64;

    while !STOP.load(Ordering::Relaxed) {
        if sub_count.load(Ordering::Relaxed) == 0 {
            let guard = wake.0.lock().unwrap();
            let _ = wake.1.wait_timeout(guard, Duration::from_millis(500));
            continue;
        }

        if !Path::new(GNSS_PORT).exists() {
            thread::sleep(Duration::from_millis(500));
            continue;
        }

        // Power on GPIO56 BEFORE opening /dev/gnss
        let pwr = match GpioOutput::request("gnssd", &[(GNSS_PWR_EN_GPIO, 1)]) {
            Ok(g) => g,
            Err(e) => {
                eprintln!("gnssd: GPIO{GNSS_PWR_EN_GPIO} request failed: {e}");
                thread::sleep(Duration::from_millis(1000));
                continue;
            }
        };
        thread::sleep(Duration::from_millis(100));

        let run_result = (|| -> io::Result<()> {
            let port = SerialPort::open(GNSS_PORT, INIT_BAUD)?;
            let mut framer = UbxFramer::new();
            configure_m10(&port, &mut framer)?;
            eprintln!("gnssd: M10 configured at 5 Hz (115200 baud)");

            let mut pending: VecDeque<Vec<u8>> = VecDeque::new();
            let mut orbits = OrbitDownloader::new();
            let mut assist_started = false;
            let mut utc_saved = false;
            let mut saved_pos: Option<Vec<u8>> = None;
            let mut dump_frames: Option<Vec<Vec<u8>>> = None;
            let mut dump_start_ms = 0.0;
            let mut next_save_ms: Option<f64> = None;
            let mut next_time_ms = 0.0;
            let mut last_epoch: Option<(u32, bool)> = None;
            let mut last_sample_ms = monotonic_ms();

            while !STOP.load(Ordering::Relaxed) && sub_count.load(Ordering::Relaxed) > 0 {
                let n = port.read_available(&mut rx, 250)?;
                let now_ms = monotonic_ms();
                if n == 0 {
                    prune_disconnected(&subs, &sub_count);
                }
                if n > 0 {
                    let frames = framer.push(&rx[..n]);
                    for frame in frames {
                        if frame[2] == 0x01 && frame[3] == 0x07 && frame.len() == 100 {
                            let mono_ns = vamos_ipc::clock::monotonic_ns();
                            if let Some((fix, valid_bits, _flags, _flags3, lat, lon, alt_mm)) =
                                parse_nav_pvt(&frame[6..98], mono_ns)
                            {
                                let time_known = (valid_bits & 3) != 0;
                                let dup = last_epoch.is_some_and(|(prev_itow, prev_tk)| {
                                    prev_tk == time_known
                                        && prev_itow.wrapping_sub(fix.itow_ms) % 604_800_000 < 60_000
                                });
                                if !dup {
                                    last_epoch = Some((fix.itow_ms, time_known));
                                    last_sample_ms = now_ms;
                                    // Sync the system clock before forwarding the frame to clients.
                                    if fix.unix_time_ms > 0 {
                                        maybe_sync_clock(
                                            fix.unix_time_ms,
                                            mono_ns as f64 / 1e9,
                                            &mut last_clock_sync_s,
                                        );
                                    }
                                    *latest.lock().unwrap() = fix;
                                    let bytes = fix.to_bytes();
                                    let mut guard = subs.lock().unwrap();
                                    guard.retain_mut(|s| {
                                        write_frame(s, OP_RAW_UBX, 0, &frame).is_ok()
                                            && write_frame(s, OP_FIX, 0, &bytes).is_ok()
                                    });
                                    sub_count.store(guard.len(), Ordering::Relaxed);
                                } else {
                                    let mut guard = subs.lock().unwrap();
                                    guard.retain_mut(|s| write_frame(s, OP_RAW_UBX, 0, &frame).is_ok());
                                    sub_count.store(guard.len(), Ordering::Relaxed);
                                }

                                // Assistance save/restore state machine
                                let time_known_both = (valid_bits & 3) == 3;
                                let fully_resolved = (valid_bits & 7) == 7;
                                if !assist_started {
                                    assist_started = true;
                                    utc_saved = fully_resolved;
                                    if !time_known_both {
                                        load_assistance(&mut pending);
                                    }
                                }
                                if !time_known_both && now_ms >= next_time_ms {
                                    next_time_ms = now_ms + 1000.0;
                                    if let Some(tp) = build_time_packet() {
                                        let _ = port.write_all(&tp);
                                    }
                                }
                                if fix.has_fix != 0 {
                                    if saved_pos.is_none() {
                                        next_save_ms = Some(now_ms + 30_000.0);
                                    }
                                    let mut pos_payload = Vec::with_capacity(20);
                                    pos_payload.extend_from_slice(&[0x01, 0x00, 0x00, 0x00]);
                                    pos_payload.extend_from_slice(&lat.to_le_bytes());
                                    pos_payload.extend_from_slice(&lon.to_le_bytes());
                                    pos_payload.extend_from_slice(&(alt_mm / 10).to_le_bytes());
                                    pos_payload.extend_from_slice(&(10_000_000u32).to_le_bytes());
                                    saved_pos = Some(ubx_packet(0x13, 0x40, &pos_payload));
                                    if fully_resolved && !utc_saved {
                                        utc_saved = true;
                                        let soon = now_ms + 5000.0;
                                        next_save_ms = Some(next_save_ms.map_or(soon, |t| t.min(soon)));
                                    }
                                } else if time_known_both {
                                    orbits.start(now_ms);
                                }
                                if let Some(ns) = next_save_ms {
                                    if now_ms >= ns && pending.is_empty() {
                                        next_save_ms = saved_pos.as_ref().map(|_| now_ms + 300_000.0);
                                        dump_frames = Some(Vec::new());
                                        dump_start_ms = now_ms;
                                        let _ = port.write_all(&ubx_packet(0x13, 0x80, &[]));
                                    }
                                }
                            }
                            continue;
                        }

                        // Broadcast raw UBX frame for logging
                        {
                            let mut guard = subs.lock().unwrap();
                            guard.retain_mut(|s| write_frame(s, OP_RAW_UBX, 0, &frame).is_ok());
                            sub_count.store(guard.len(), Ordering::Relaxed);
                        }

                        if frame[2] == 0x13 && frame[3] == 0x80 {
                            if let Some(ref mut d) = dump_frames {
                                d.push(frame);
                            }
                        } else if frame[2] == 0x13 && frame[3] == 0x60 && frame.len() == 16 {
                            let payload = &frame[6..14];
                            if payload[3] == 0x80 {
                                if let Some(d) = dump_frames.take() {
                                    let expected = u32::from_le_bytes([
                                        payload[4], payload[5], payload[6], payload[7],
                                    ]) as usize;
                                    if !d.is_empty() && d.len() == expected {
                                        let flat: Vec<u8> = d.into_iter().flatten().collect();
                                        save_atomic(&Path::new(ASSIST_DIR).join("onboard.ubx"), &flat);
                                        if let Some(ref pos) = saved_pos {
                                            save_atomic(
                                                &Path::new(ASSIST_DIR).join("onboard.position.ubx"),
                                                pos,
                                            );
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                // Poll downloaded orbits and drip-feed pending assistance messages
                let dl = orbits.poll(now_ms);
                if !dl.is_empty() {
                    pending.extend(dl);
                    if next_save_ms.is_none() {
                        next_save_ms = Some(now_ms + 60_000.0);
                    }
                }
                for _ in 0..2 {
                    if let Some(msg) = pending.pop_front() {
                        let _ = port.write_all(&msg);
                    }
                }
                if dump_frames.is_some() && (now_ms - dump_start_ms) > 30_000.0 {
                    dump_frames = None;
                }
                if (now_ms - last_sample_ms) > 1500.0 {
                    return Err(io::Error::new(io::ErrorKind::TimedOut, "M10 navigation stalled"));
                }
            }
            Ok(())
        })();

        // Port is now dropped (closed -> UART14 sleep pinctrl drives TX low); now power off GPIO56.
        let _ = pwr.set(&[0]);
        drop(pwr);

        // Publish invalidated fix on stop/error
        {
            let mut l = latest.lock().unwrap();
            l.valid = 0;
            l.has_fix = 0;
        }
        if let Err(e) = run_result {
            eprintln!("gnssd: receiver loop exited: {e}");
            thread::sleep(Duration::from_millis(1000));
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
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--socket" {
            if let Some(v) = args.next() {
                socket_path = PathBuf::from(v);
            }
        }
    }

    let subs: Arc<Mutex<Vec<UnixStream>>> = Arc::new(Mutex::new(Vec::new()));
    let sub_count = Arc::new(AtomicUsize::new(0));
    let wake = Arc::new((Mutex::new(()), Condvar::new()));
    let latest = Arc::new(Mutex::new(GnssFix::default()));

    let listener = bind_unix_listener(&socket_path, 0o660, Some("dialout"))?;
    listener.set_nonblocking(true)?;

    let w_subs = Arc::clone(&subs);
    let w_cnt = Arc::clone(&sub_count);
    let w_wake = Arc::clone(&wake);
    let w_lat = Arc::clone(&latest);
    let worker = thread::spawn(move || gnss_worker(w_subs, w_cnt, w_wake, w_lat));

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
                Ok((mut stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let s_subs = Arc::clone(&subs);
                    let s_cnt = Arc::clone(&sub_count);
                    let s_wake = Arc::clone(&wake);
                    let s_lat = Arc::clone(&latest);
                    thread::spawn(move || {
                        let mut req = Vec::with_capacity(64);
                        if let Ok(Some(hdr)) = read_frame(&mut stream, &mut req) {
                            match hdr.opcode {
                                OP_SUB_GNSS => {
                                    let _ = stream.set_write_timeout(Some(Duration::from_millis(500)));
                                    let mut guard = s_subs.lock().unwrap();
                                    guard.push(stream);
                                    s_cnt.store(guard.len(), Ordering::Relaxed);
                                    drop(guard);
                                    s_wake.1.notify_all();
                                }
                                OP_GET_FIX => {
                                    let bytes = s_lat.lock().unwrap().to_bytes();
                                    let _ = write_frame(&mut stream, OP_GET_FIX, 0, &bytes);
                                }
                                _ => {}
                            }
                        }
                    });
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    wake.1.notify_all();
    let _ = worker.join();
    let _ = fs::remove_file(&socket_path);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ubx_framer_roundtrip_and_checksum() {
        let p = ubx_packet(0x0A, 0x04, b"hello");
        let mut f = UbxFramer::new();
        let mut noisy = vec![0x00, 0xFF, 0xB5, 0x00];
        noisy.extend_from_slice(&p);
        let out = f.push(&noisy);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0], p);
    }

    #[test]
    fn utc_epoch_conversion_exact() {
        // 2027-01-01 00:00:00 UTC = 1798761600
        assert_eq!(utc_to_unix_s(2027, 1, 1, 0, 0, 0), Some(1_798_761_600));
        assert_eq!(unix_s_to_utc(1_798_761_600), (2027, 1, 1, 0, 0, 0));
        // Leap day 2024-02-29 23:59:59 UTC
        let leap = utc_to_unix_s(2024, 2, 29, 23, 59, 59).unwrap();
        assert_eq!(unix_s_to_utc(leap), (2024, 2, 29, 23, 59, 59));
    }

    #[test]
    fn nav_pvt_time_valid_rules() {
        let make_pvt = |valid_bits: u8, fix_type: u8, flags: u8, flags2: u8| {
            let mut p = [0u8; 92];
            p[4..6].copy_from_slice(&2027u16.to_le_bytes());
            p[6] = 1;
            p[7] = 2;
            p[8] = 12;
            p[9] = 0;
            p[10] = 0;
            p[11] = valid_bits;
            p[20] = fix_type;
            p[21] = flags;
            p[22] = flags2;
            p
        };

        // 3D fix with date+time valid (without fullyResolved) produces valid UTC immediately.
        let (fix, ..) = parse_nav_pvt(&make_pvt(0x03, 3, 0x01, 0x00), 1000).unwrap();
        assert_eq!(fix.has_fix, 1);
        assert_eq!(fix.valid, 1);
        assert_eq!(fix.unix_time_ms, 1_798_891_200_000);

        // No fix with only date+time valid (could be injected assistance) keeps unix_time_ms = 0.
        let (fix, ..) = parse_nav_pvt(&make_pvt(0x03, 0, 0x00, 0x00), 1000).unwrap();
        assert_eq!(fix.has_fix, 0);
        assert_eq!(fix.valid, 0);
        assert_eq!(fix.unix_time_ms, 0);

        // No fix with satellite-confirmed fullyResolved UTC is accepted.
        let (fix, ..) = parse_nav_pvt(&make_pvt(0x07, 0, 0x00, 0xC0), 1000).unwrap();
        assert_eq!(fix.has_fix, 0);
        assert_eq!(fix.valid, 1);
        assert_eq!(fix.unix_time_ms, 1_798_891_200_000);
    }

    #[test]
    fn json_number_field_parses_clock_state() {
        let raw = r#"{"bootId":"abc","correction":"slew","monotonic":421.5,"offset":-1.25,"source":"nts"}"#;
        assert_eq!(json_number_field(raw, "monotonic"), Some(421.5));
        assert_eq!(json_number_field(raw, "offset"), Some(-1.25));
        assert_eq!(json_number_field(raw, "missing"), None);
    }

    #[test]
    fn assistance_loads_on_unsynced_boot_clock() {
        // Unsynced boot clock (2024-01-01 < mtime) still loads both position and orbits.
        assert!(should_load_assistance(false, None, Some(7.0 * 86400.0)));
        assert!(should_load_assistance(false, None, None));
        // Synced boot clock enforces 7-day limit on position but never expires orbits.
        assert!(should_load_assistance(true, Some(3600.0), Some(7.0 * 86400.0)));
        assert!(!should_load_assistance(true, Some(8.0 * 86400.0), Some(7.0 * 86400.0)));
        assert!(!should_load_assistance(true, None, Some(7.0 * 86400.0)));
        assert!(should_load_assistance(true, None, None));
    }
}
