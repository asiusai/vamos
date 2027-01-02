//! `mcud`: VamOS Panda STM32H7 microcontroller daemon.
//!
//! Owns `/dev/spidev0.0`, `GPIO28`/`GPIO31`, Panda firmware reconciliation against
//! `/usr/share/vamos/panda/panda_h7.bin.signed`, wake/`BOOT_BOOTKICK`, idle heartbeats,
//! health/fan mediation, and framed binary SPI access over `/run/vamos/mcud.sock`.

mod flash;
mod protocol;
mod spi;

use std::io::{self, BufReader};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::socket::bind_unix_listener;
use vamos_ipc::{read_frame, write_frame};

use crate::flash::{ensure_panda_ready, probe_panda_present, PandaInfo};
use crate::protocol::{
    is_blocked_bulk_write, is_blocked_control_write, McudHealthReply, PandaHealthRaw,
    HEALTH_FLAG_CONTROLS_ALLOWED, OP_BULK_READ, OP_BULK_WRITE, OP_CONTROL_READ, OP_CONTROL_WRITE,
    OP_GET_HEALTH, OP_HELLO, OP_SET_OS_FAN, PROTOCOL_VERSION, REQ_GET_FAN_SPEED, REQ_GET_HEALTH,
    REQ_GET_VERSION, REQ_GET_VERSIONS, REQ_HEARTBEAT, REQ_SET_FAN_SPEED, REQ_SET_SAFETY_MODE,
    SAFETY_NOOUTPUT, SAFETY_SILENT,
};
use crate::spi::PandaSpi;

const DEFAULT_SOCKET: &str = "/run/vamos/mcud.sock";
const DEFAULT_FW_DIR: &str = "/usr/share/vamos/panda";

struct SharedPanda {
    spi: PandaSpi,
    info: PandaInfo,
    fw_version: String,
    health_pkt_ver: u32,
    can_pkt_ver: u32,
    os_fan_pct: u8,
    stack_fan_pct: u8,
    applied_fan_pct: u8,
    stack_engaged: bool,
    last_stack_hb_ms: f64,
    last_health: McudHealthReply,
}

impl SharedPanda {
    fn apply_fan(&mut self) {
        let target = self.os_fan_pct.max(self.stack_fan_pct);
        if target != self.applied_fan_pct {
            if self.spi.control_write(REQ_SET_FAN_SPEED, target as u16, 0, 200) >= 0 {
                self.applied_fan_pct = target;
            }
        }
    }

    fn refresh_health(&mut self, stack_clients: usize) {
        let mut raw_buf = [0u8; std::mem::size_of::<PandaHealthRaw>()];
        let n = self.spi.control_read(REQ_GET_HEALTH, 0, 0, &mut raw_buf, 200);
        if n as usize != raw_buf.len() {
            return;
        }
        let raw: PandaHealthRaw = unsafe { std::ptr::read_unaligned(raw_buf.as_ptr() as *const _) };
        let mut rpm_buf = [0u8; 2];
        let fan_rpm = if self.spi.control_read(REQ_GET_FAN_SPEED, 0, 0, &mut rpm_buf, 100) == 2 {
            u16::from_le_bytes(rpm_buf)
        } else {
            self.last_health.fan_rpm
        };

        self.last_health = McudHealthReply {
            status: 0,
            sample_mono_ms: monotonic_ms() as u64,
            uptime_s: raw.uptime_pkt,
            voltage_mv: raw.voltage_pkt as u32,
            current_ma: raw.current_pkt as u32,
            faults: raw.faults_pkt,
            flags: raw.flags_pkt,
            safety_mode: raw.safety_mode_pkt as u16,
            safety_param: raw.safety_param_pkt,
            fan_rpm,
            sbu1_mv: raw.sbu1_voltage_mv,
            sbu2_mv: raw.sbu2_voltage_mv,
            fan_pct: raw.fan_power,
            os_fan_pct: self.os_fan_pct,
            stack_fan_pct: self.stack_fan_pct,
            temperature_c: raw.temperature_pkt,
            hw_type: self.info.hw_type,
            stack_connected: if stack_clients > 0 { 1 } else { 0 },
            stack_engaged: if self.stack_engaged { 1 } else { 0 },
            _pad: 0,
        };
    }

    fn update_health_from_raw(&mut self, raw_bytes: &[u8], stack_clients: usize) {
        if raw_bytes.len() != std::mem::size_of::<PandaHealthRaw>() {
            return;
        }
        let raw: PandaHealthRaw =
            unsafe { std::ptr::read_unaligned(raw_bytes.as_ptr() as *const _) };
        self.last_health.status = 0;
        self.last_health.sample_mono_ms = monotonic_ms() as u64;
        self.last_health.uptime_s = raw.uptime_pkt;
        self.last_health.voltage_mv = raw.voltage_pkt as u32;
        self.last_health.current_ma = raw.current_pkt as u32;
        self.last_health.faults = raw.faults_pkt;
        self.last_health.flags = raw.flags_pkt;
        self.last_health.safety_mode = raw.safety_mode_pkt as u16;
        self.last_health.safety_param = raw.safety_param_pkt;
        self.last_health.sbu1_mv = raw.sbu1_voltage_mv;
        self.last_health.sbu2_mv = raw.sbu2_voltage_mv;
        self.last_health.fan_pct = raw.fan_power;
        self.last_health.os_fan_pct = self.os_fan_pct;
        self.last_health.stack_fan_pct = self.stack_fan_pct;
        self.last_health.temperature_c = raw.temperature_pkt;
        self.last_health.hw_type = self.info.hw_type;
        self.last_health.stack_connected = if stack_clients > 0 { 1 } else { 0 };
        self.last_health.stack_engaged = if self.stack_engaged { 1 } else { 0 };
    }
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn install_signals() {
    unsafe {
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = handle_signal as *const () as usize;
        sa.sa_flags = 0; // no SA_RESTART so poll() wakes immediately on SIGTERM/SIGINT
        libc::sigemptyset(&mut sa.sa_mask);
        libc::sigaction(libc::SIGINT, &sa, std::ptr::null_mut());
        libc::sigaction(libc::SIGTERM, &sa, std::ptr::null_mut());
        libc::signal(libc::SIGPIPE, libc::SIG_IGN);
    }
}

/// Pin current thread (and child threads spawned afterwards) to a single CPU core.
/// Matches `pandad` and the `a90000.spi` IRQ on CPU 3 to eliminate cross-CPU IPI wakeups.
fn pin_current_thread_cpu(cpu: usize) {
    unsafe {
        let mut set: libc::cpu_set_t = std::mem::zeroed();
        libc::CPU_ZERO(&mut set);
        libc::CPU_SET(cpu, &mut set);
        let _ = libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
    }
}

/// Match `pandad`'s SCHED_FIFO priority (54) on the SPI client handler thread so
/// synchronous CAN/health RPCs suffer zero priority inversion or scheduler jitter.
/// Uses the raw Linux syscall because musl stubs `sched_setscheduler()` with ENOSYS.
fn set_current_thread_rt(prio: i32) {
    #[repr(C)]
    struct LinuxSchedParam {
        sched_priority: libc::c_int,
    }
    let param = LinuxSchedParam {
        sched_priority: prio,
    };
    unsafe {
        let _ = libc::syscall(
            libc::SYS_sched_setscheduler,
            0 as libc::pid_t,
            libc::SCHED_FIFO,
            &param as *const LinuxSchedParam,
        );
    }
}

fn handle_client(
    stream: UnixStream,
    shared: Arc<Mutex<SharedPanda>>,
    active_spi_clients: Arc<AtomicUsize>,
) {
    let mut reader = BufReader::with_capacity(4104, &stream);
    let mut writer = &stream;
    let mut req_buf = Vec::with_capacity(4096);
    let mut resp_buf = Vec::with_capacity(4100);
    let mut io_scratch = vec![0u8; 4096];
    let mut is_spi_client = false;

    loop {
        let hdr = match read_frame(&mut reader, &mut req_buf) {
            Ok(Some(h)) => h,
            Ok(None) => break,
            Err(_) => break,
        };

        resp_buf.clear();
        let reply_status = match hdr.opcode {
            OP_HELLO => {
                let st = shared.lock().unwrap();
                // Reply: [ver:u16][hw_type:u8][uid:12B][health_ver:u32][can_ver:u32][fw_ver_utf8...]
                resp_buf.extend_from_slice(&PROTOCOL_VERSION.to_le_bytes());
                resp_buf.push(st.info.hw_type);
                resp_buf.extend_from_slice(&st.info.uid);
                resp_buf.extend_from_slice(&st.health_pkt_ver.to_le_bytes());
                resp_buf.extend_from_slice(&st.can_pkt_ver.to_le_bytes());
                resp_buf.extend_from_slice(st.fw_version.as_bytes());
                write_frame(&mut writer, OP_HELLO, 0, &resp_buf)
            }
            OP_GET_HEALTH => {
                let st = shared.lock().unwrap();
                let bytes = st.last_health.to_bytes();
                write_frame(&mut writer, OP_GET_HEALTH, 0, &bytes)
            }
            OP_SET_OS_FAN => {
                let pct = req_buf.first().copied().unwrap_or(0).min(100);
                let mut st = shared.lock().unwrap();
                st.os_fan_pct = pct;
                st.apply_fan();
                let out = [st.applied_fan_pct];
                write_frame(&mut writer, OP_SET_OS_FAN, 0, &out)
            }
            OP_CONTROL_WRITE => {
                if !is_spi_client {
                    is_spi_client = true;
                    active_spi_clients.fetch_add(1, Ordering::SeqCst);
                    set_current_thread_rt(54);
                }
                let rc: i32 = if req_buf.len() < 9 {
                    -libc::EINVAL
                } else {
                    let req = req_buf[0];
                    let p1 = u16::from_le_bytes([req_buf[1], req_buf[2]]);
                    let p2 = u16::from_le_bytes([req_buf[3], req_buf[4]]);
                    let timeout_ms =
                        u32::from_le_bytes([req_buf[5], req_buf[6], req_buf[7], req_buf[8]]);
                    if is_blocked_control_write(req) {
                        -libc::EPERM
                    } else {
                        let mut st = shared.lock().unwrap();
                        match req {
                            REQ_SET_FAN_SPEED => {
                                st.stack_fan_pct = (p1.min(100)) as u8;
                                let target = st.os_fan_pct.max(st.stack_fan_pct);
                                let r = st.spi.control_write(
                                    REQ_SET_FAN_SPEED,
                                    target as u16,
                                    0,
                                    timeout_ms,
                                );
                                if r >= 0 {
                                    st.applied_fan_pct = target;
                                }
                                r
                            }
                            REQ_HEARTBEAT => {
                                st.stack_engaged = p1 != 0;
                                st.last_stack_hb_ms = monotonic_ms();
                                st.spi.control_write(req, p1, p2, timeout_ms)
                            }
                            _ => st.spi.control_write(req, p1, p2, timeout_ms),
                        }
                    }
                };
                write_frame(&mut writer, OP_CONTROL_WRITE, 0, &rc.to_le_bytes())
            }
            OP_CONTROL_READ => {
                if !is_spi_client {
                    is_spi_client = true;
                    active_spi_clients.fetch_add(1, Ordering::SeqCst);
                    set_current_thread_rt(54);
                }
                if req_buf.len() < 11 {
                    let rc: i32 = -libc::EINVAL;
                    write_frame(&mut writer, OP_CONTROL_READ, 0, &rc.to_le_bytes())
                } else {
                    let req = req_buf[0];
                    let p1 = u16::from_le_bytes([req_buf[1], req_buf[2]]);
                    let p2 = u16::from_le_bytes([req_buf[3], req_buf[4]]);
                    let max_len = u16::from_le_bytes([req_buf[5], req_buf[6]]) as usize;
                    let timeout_ms =
                        u32::from_le_bytes([req_buf[7], req_buf[8], req_buf[9], req_buf[10]]);
                    if max_len > io_scratch.len() {
                        io_scratch.resize(max_len, 0);
                    }
                    let rc = {
                        let mut st = shared.lock().unwrap();
                        let r = st.spi.control_read(
                            req,
                            p1,
                            p2,
                            &mut io_scratch[..max_len],
                            timeout_ms,
                        );
                        if r > 0 {
                            if req == REQ_GET_HEALTH {
                                let clients = active_spi_clients.load(Ordering::Relaxed);
                                st.update_health_from_raw(&io_scratch[..r as usize], clients);
                            } else if req == REQ_GET_FAN_SPEED && r == 2 {
                                st.last_health.fan_rpm =
                                    u16::from_le_bytes([io_scratch[0], io_scratch[1]]);
                            }
                        }
                        r
                    };
                    resp_buf.extend_from_slice(&rc.to_le_bytes());
                    if rc > 0 {
                        resp_buf.extend_from_slice(&io_scratch[..rc as usize]);
                    }
                    write_frame(&mut writer, OP_CONTROL_READ, 0, &resp_buf)
                }
            }
            OP_BULK_WRITE => {
                if !is_spi_client {
                    is_spi_client = true;
                    active_spi_clients.fetch_add(1, Ordering::SeqCst);
                    set_current_thread_rt(54);
                }
                let rc: i32 = if req_buf.len() < 5 {
                    -libc::EINVAL
                } else {
                    let endpoint = req_buf[0];
                    let timeout_ms =
                        u32::from_le_bytes([req_buf[1], req_buf[2], req_buf[3], req_buf[4]]);
                    if is_blocked_bulk_write(endpoint) {
                        -libc::EPERM
                    } else {
                        let mut st = shared.lock().unwrap();
                        st.spi.bulk_write(endpoint, &req_buf[5..], timeout_ms)
                    }
                };
                write_frame(&mut writer, OP_BULK_WRITE, 0, &rc.to_le_bytes())
            }
            OP_BULK_READ => {
                if !is_spi_client {
                    is_spi_client = true;
                    active_spi_clients.fetch_add(1, Ordering::SeqCst);
                    set_current_thread_rt(54);
                }
                if req_buf.len() < 7 {
                    let rc: i32 = -libc::EINVAL;
                    write_frame(&mut writer, OP_BULK_READ, 0, &rc.to_le_bytes())
                } else {
                    let endpoint = req_buf[0];
                    let max_len = u16::from_le_bytes([req_buf[1], req_buf[2]]) as usize;
                    let timeout_ms =
                        u32::from_le_bytes([req_buf[3], req_buf[4], req_buf[5], req_buf[6]]);
                    if max_len > io_scratch.len() {
                        io_scratch.resize(max_len, 0);
                    }
                    let rc = {
                        let mut st = shared.lock().unwrap();
                        st.spi
                            .bulk_read(endpoint, &mut io_scratch[..max_len], timeout_ms)
                    };
                    resp_buf.extend_from_slice(&rc.to_le_bytes());
                    if rc > 0 {
                        resp_buf.extend_from_slice(&io_scratch[..rc as usize]);
                    }
                    write_frame(&mut writer, OP_BULK_READ, 0, &resp_buf)
                }
            }
            _ => {
                let rc: i32 = -libc::ENOSYS;
                write_frame(&mut writer, hdr.opcode, 0, &rc.to_le_bytes())
            }
        };

        if reply_status.is_err() {
            break;
        }
    }

    if is_spi_client {
        let prev = active_spi_clients.fetch_sub(1, Ordering::SeqCst);
        if prev == 1 {
            // Last SPI client disconnected: immediately drop engaged state and return to safe mode.
            let mut st = shared.lock().unwrap();
            st.stack_engaged = false;
            st.stack_fan_pct = 0;
            let _ = st.spi.control_write(REQ_HEARTBEAT, 0, 0, 200);
            let mode = if (st.last_health.flags & HEALTH_FLAG_CONTROLS_ALLOWED) != 0 {
                SAFETY_SILENT
            } else {
                SAFETY_NOOUTPUT
            };
            let _ = st.spi.control_write(REQ_SET_SAFETY_MODE, mode, 0, 200);
            st.apply_fan();
        }
    }
}

fn main() -> io::Result<()> {
    install_signals();

    let mut socket_path = PathBuf::from(DEFAULT_SOCKET);
    let mut fw_dir = PathBuf::from(DEFAULT_FW_DIR);
    let mut skip_flash = false;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--socket" => {
                if let Some(v) = args.next() {
                    socket_path = PathBuf::from(v);
                }
            }
            "--fw-dir" => {
                if let Some(v) = args.next() {
                    fw_dir = PathBuf::from(v);
                }
            }
            "--skip-flash" => skip_flash = true,
            _ => {}
        }
    }

    let mut logged_missing = false;
    let mut attempts: u32 = 0;
    let (mut spi, info) = loop {
        // Run full reset + ROM recovery on the first 2 attempts; on bare boards
        // without a HAT, fall back to a light 100 ms SPI probe every 30 s so idle
        // CPU stays near 0%.
        if attempts >= 2 && !probe_panda_present() {
            for _ in 0..120 {
                if STOP.load(Ordering::Relaxed) {
                    return Ok(());
                }
                thread::sleep(Duration::from_millis(250));
            }
            continue;
        }
        attempts = attempts.saturating_add(1);
        match ensure_panda_ready(&fw_dir, skip_flash) {
            Ok(pair) => break pair,
            Err(e) => {
                if !logged_missing {
                    eprintln!("mcud: waiting for Panda on SPI ({e})");
                    logged_missing = true;
                }
                let wait_ticks = if attempts == 1 { 40 } else { 120 };
                for _ in 0..wait_ticks {
                    if STOP.load(Ordering::Relaxed) {
                        return Ok(());
                    }
                    thread::sleep(Duration::from_millis(250));
                }
            }
        }
    };

    // Pin mcud (and all threads spawned below) to CPU 3 alongside pandad and the SPI IRQ.
    pin_current_thread_cpu(3);

    let mut ver_buf = [0u8; 64];
    let ver_n = spi.control_read(REQ_GET_VERSION, 0, 0, &mut ver_buf, 500);
    let fw_version = if ver_n > 0 {
        String::from_utf8_lossy(&ver_buf[..ver_n as usize])
            .trim_end_matches('\0')
            .to_string()
    } else {
        String::new()
    };

    let mut vers_buf = [0u8; 8];
    let (health_pkt_ver, can_pkt_ver) =
        if spi.control_read(REQ_GET_VERSIONS, 0, 0, &mut vers_buf, 500) == 8 {
            (
                u32::from_le_bytes([vers_buf[0], vers_buf[1], vers_buf[2], vers_buf[3]]),
                u32::from_le_bytes([vers_buf[4], vers_buf[5], vers_buf[6], vers_buf[7]]),
            )
        } else {
            (0, 0)
        };

    eprintln!(
        "mcud: ready uid={} hw_type={} fw={} health_ver=0x{:08x}",
        info.uid_hex(),
        info.hw_type,
        fw_version,
        health_pkt_ver
    );

    let mut state = SharedPanda {
        spi,
        info,
        fw_version,
        health_pkt_ver,
        can_pkt_ver,
        os_fan_pct: 0,
        stack_fan_pct: 0,
        applied_fan_pct: 255,
        stack_engaged: false,
        last_stack_hb_ms: 0.0,
        last_health: McudHealthReply {
            status: -libc::EAGAIN,
            ..Default::default()
        },
    };
    state.refresh_health(0);

    let shared = Arc::new(Mutex::new(state));
    let active_spi_clients = Arc::new(AtomicUsize::new(0));

    // Bind socket accessible to both `vamos` (gpio/vamos-ipc) and `vamosd` (gpio/vamos-ipc).
    let listener = bind_unix_listener(&socket_path, 0o660, Some("gpio"))?;
    listener.set_nonblocking(true)?;

    // Background supervisor: keeps Panda awake/heartbeat alive when no stack runs,
    // and refreshes cached health for powerd/vamosd.
    let bg_shared = Arc::clone(&shared);
    let bg_clients = Arc::clone(&active_spi_clients);
    let bg = thread::spawn(move || {
        while !STOP.load(Ordering::Relaxed) {
            thread::sleep(Duration::from_millis(500));
            if STOP.load(Ordering::Relaxed) {
                break;
            }
            let clients = bg_clients.load(Ordering::Relaxed);
            let mut st = bg_shared.lock().unwrap();
            let now = monotonic_ms();
            if clients == 0 || (now - st.last_stack_hb_ms) > 1500.0 {
                st.stack_engaged = false;
                let _ = st.spi.control_write(REQ_HEARTBEAT, 0, 0, 200);
                st.refresh_health(clients);
            } else if (now as u64).saturating_sub(st.last_health.sample_mono_ms) > 1500 {
                st.refresh_health(clients);
            }
            st.apply_fan();
        }
    });

    let mut pfd = libc::pollfd {
        fd: std::os::fd::AsRawFd::as_raw_fd(&listener),
        events: libc::POLLIN,
        revents: 0,
    };
    while !STOP.load(Ordering::Relaxed) {
        let ready = unsafe { libc::poll(&mut pfd, 1, 1000) };
        if ready <= 0 {
            continue;
        }
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let s = Arc::clone(&shared);
                    let c = Arc::clone(&active_spi_clients);
                    thread::spawn(move || handle_client(stream, s, c));
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    let _ = bg.join();
    let _ = std::fs::remove_file(&socket_path);
    Ok(())
}
