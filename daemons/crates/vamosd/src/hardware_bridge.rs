//! Hardware bridges from `vamosd` to `lightd`, `audiod`, and Linux `pmic_pwrkey` input events.

use std::fs;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::{read_frame, write_frame};

const LIGHTD_SOCK: &str = "/run/vamos/lightd.sock";
const AUDIOD_SOCK: &str = "/run/vamos/audiod.sock";

// lightd opcodes (must match crates/lightd/src/main.rs)
const LIGHTD_OP_SET_RGB: u16 = 0x0001;
const LIGHTD_OP_SET_OVERRIDE: u16 = 0x0003;

pub const OVERRIDE_NONE: u8 = 0;
pub const OVERRIDE_PAIRING: u8 = 1;
pub const OVERRIDE_CONFIRM: u8 = 2;
pub const OVERRIDE_SETUP: u8 = 3;

// audiod opcodes (must match crates/audiod/src/main.rs)
const AUDIOD_OP_STOP: u16 = 0x0003;
const AUDIOD_OP_PLAY_PAIRING: u16 = 0x0006;
const AUDIOD_PRIO_SPEECH: u16 = 1;

fn lightd_send(op: u16, payload: &[u8]) {
    let Ok(mut stream) = UnixStream::connect(LIGHTD_SOCK) else {
        return;
    };
    let _ = stream.set_write_timeout(Some(Duration::from_millis(100)));
    let _ = stream.set_read_timeout(Some(Duration::from_millis(100)));
    if write_frame(&mut stream, op, 0, payload).is_ok() {
        let mut resp = Vec::new();
        let _ = read_frame(&mut stream, &mut resp);
    }
}

pub fn set_lightd_override(mode: u8) {
    lightd_send(LIGHTD_OP_SET_OVERRIDE, &[mode]);
}

pub fn set_lightd_program_rgb(colors: &[[u8; 3]; 8]) {
    let mut buf = [0u8; 96];
    let mut off = 0usize;
    for c in colors {
        for &ch in c {
            buf[off..off + 4].copy_from_slice(&(ch as f32).to_le_bytes());
            off += 4;
        }
    }
    lightd_send(LIGHTD_OP_SET_RGB, &buf);
}

pub fn clear_lightd_program_rgb() {
    // Empty OP_SET_RGB payload releases program LEDs back to boot comet.
    lightd_send(LIGHTD_OP_SET_RGB, &[]);
}

/// Request pairing speech clip sequence via `audiod` (`OP_PLAY_PAIRING`, comma-separated clip names).
pub fn play_pairing_speech(names: &[&str]) {
    let joined = names.join(",");
    let Ok(mut stream) = UnixStream::connect(AUDIOD_SOCK) else {
        return;
    };
    let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
    let _ = stream.set_read_timeout(Some(Duration::from_millis(200)));
    if write_frame(&mut stream, AUDIOD_OP_PLAY_PAIRING, 0, joined.as_bytes()).is_ok() {
        let mut resp = Vec::new();
        let _ = read_frame(&mut stream, &mut resp);
    }
}

/// Stop any active pairing speech clip on `audiod` without disturbing critical/alert audio.
pub fn stop_pairing_speech() {
    let Ok(mut stream) = UnixStream::connect(AUDIOD_SOCK) else {
        return;
    };
    let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
    let _ = stream.set_read_timeout(Some(Duration::from_millis(200)));
    if write_frame(&mut stream, AUDIOD_OP_STOP, AUDIOD_PRIO_SPEECH, &0u32.to_le_bytes()).is_ok() {
        let mut resp = Vec::new();
        let _ = read_frame(&mut stream, &mut resp);
    }
}

// ---- Linux pmic_pwrkey button reader (KEY_PROG1 = 148) ----

const EV_KEY: u16 = 0x01;
const KEY_PROG1: u16 = 148;
const EVIOCSCLOCKID: libc::c_ulong = 0x4004_45a0;
const PAIR_HOLD_SECONDS: f64 = 3.0;

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct InputEvent {
    tv_sec: i64,
    tv_usec: i64,
    kind: u16,
    code: u16,
    value: i32,
}
const _: () = assert!(std::mem::size_of::<InputEvent>() == 24);

#[derive(Debug, Clone, Copy)]
pub struct ButtonAction {
    pub action: &'static str, // "press" or "hold"
    pub started: f64,
}

pub struct ButtonWatcher {
    fd: Option<OwnedFd>,
    pressed_at: Option<f64>,
    hold_sent: bool,
    next_scan: f64,
}

impl ButtonWatcher {
    pub fn new() -> Self {
        Self {
            fd: None,
            pressed_at: None,
            hold_sent: false,
            next_scan: 0.0,
        }
    }

    pub fn raw_fd(&self) -> Option<i32> {
        self.fd.as_ref().map(|f| f.as_raw_fd())
    }

    pub fn is_holding(&self) -> bool {
        self.pressed_at.is_some()
    }

    fn try_open(&mut self, now: f64) {
        if self.fd.is_some() || now < self.next_scan {
            return;
        }
        self.next_scan = now + 5.0;
        let Ok(entries) = fs::read_dir("/sys/class/input") else {
            return;
        };
        for entry in entries.flatten() {
            let name = entry.file_name();
            let s = name.to_string_lossy();
            if !s.starts_with("event") {
                continue;
            }
            let dev_name_path = entry.path().join("device/name");
            if let Ok(dev_name) = fs::read_to_string(&dev_name_path) {
                if dev_name.trim() == "pmic_pwrkey" {
                    let dev_path = format!("/dev/input/{s}");
                    if !Path::new(&dev_path).exists() {
                        continue;
                    }
                    let cpath = std::ffi::CString::new(dev_path).unwrap();
                    let raw = unsafe {
                        libc::open(cpath.as_ptr(), libc::O_RDONLY | libc::O_NONBLOCK | libc::O_CLOEXEC)
                    };
                    if raw >= 0 {
                        let mut clk: libc::c_int = libc::CLOCK_MONOTONIC;
                        unsafe {
                            libc::ioctl(raw, EVIOCSCLOCKID as _, &mut clk);
                        }
                        self.fd = Some(unsafe { OwnedFd::from_raw_fd(raw) });
                        self.pressed_at = None;
                        self.hold_sent = false;
                        return;
                    }
                }
            }
        }
    }

    pub fn poll(&mut self) -> Vec<ButtonAction> {
        let now = monotonic_ms() / 1000.0;
        self.try_open(now);
        let mut actions = Vec::new();
        if let Some(ref f) = self.fd {
            let mut buf = [InputEvent::default(); 16];
            let sz = std::mem::size_of::<InputEvent>();
            loop {
                let n = unsafe {
                    libc::read(
                        f.as_raw_fd(),
                        buf.as_mut_ptr() as *mut libc::c_void,
                        buf.len() * sz,
                    )
                };
                if n > 0 {
                    let count = (n as usize) / sz;
                    for ev in &buf[..count] {
                        if ev.kind != EV_KEY || ev.code != KEY_PROG1 {
                            continue;
                        }
                        let ts = if ev.tv_sec != 0 || ev.tv_usec != 0 {
                            ev.tv_sec as f64 + ev.tv_usec as f64 / 1e6
                        } else {
                            now
                        };
                        if ev.value == 1 && self.pressed_at.is_none() {
                            self.pressed_at = Some(ts);
                            self.hold_sent = false;
                        } else if ev.value == 0 {
                            if let Some(st) = self.pressed_at.take() {
                                if !self.hold_sent && ts - st >= PAIR_HOLD_SECONDS {
                                    self.hold_sent = true;
                                    actions.push(ButtonAction { action: "hold", started: st });
                                } else if !self.hold_sent {
                                    actions.push(ButtonAction { action: "press", started: st });
                                }
                            }
                            self.hold_sent = false;
                        }
                    }
                } else if n == 0 {
                    self.fd = None;
                    break;
                } else {
                    let err = std::io::Error::last_os_error();
                    if err.kind() != std::io::ErrorKind::WouldBlock
                        && err.kind() != std::io::ErrorKind::Interrupted
                    {
                        self.fd = None;
                    }
                    break;
                }
            }
        }
        if let Some(st) = self.pressed_at {
            if !self.hold_sent && now - st >= PAIR_HOLD_SECONDS {
                self.hold_sent = true;
                actions.push(ButtonAction { action: "hold", started: st });
            }
        }
        actions
    }
}
