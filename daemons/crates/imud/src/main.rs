//! `imud`: VamOS onboard LSM6DS3 / LSM6DS3TR-C IMU daemon (I2C bus 1, GPIO0 DRDY IRQ).
//!
//! Replaces `openpilot/selfdrive/v0/sensord.py` hardware access. Powers up the IMU strictly on
//! demand when clients subscribe to `/run/vamos/imud.sock`, reads STAT_REG..OUTZ_H_XL (16 bytes)
//! in a single `I2C_RDWR` burst on each DRDY edge, rotates by the Dragon v0 117 deg PCB mounting
//! angle, and powers the IMU down when the last subscriber disconnects.

use std::ffi::CString;
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use vamos_ipc::gpio::{request_line_event, GpioEventData, GPIOEVENT_REQUEST_BOTH_EDGES};
use vamos_ipc::socket::bind_unix_listener;
use vamos_ipc::{read_frame, write_frame};

const DEFAULT_SOCKET: &str = "/run/vamos/imud.sock";
const I2C_BUS_PATH: &str = "/dev/i2c-1";
const LSM6DS3_ADDR: u16 = 0x6A;
const IMU_DRDY_GPIO: u32 = 0;

// Linux <linux/i2c-dev.h> / <linux/i2c.h>
const I2C_SLAVE: libc::c_ulong = 0x0703;
const I2C_RDWR: libc::c_ulong = 0x0707;
const I2C_M_RD: u16 = 0x0001;

// LSM6DS3 registers
const REG_DRDY_CFG: u8 = 0x0B;
const REG_INT1_CTRL: u8 = 0x0D;
const REG_WHO_AM_I: u8 = 0x0F;
const REG_CTRL1_XL: u8 = 0x10;
const REG_CTRL2_G: u8 = 0x11;
const REG_CTRL3_C: u8 = 0x12;
const REG_STAT_REG: u8 = 0x1E;

const ODR_104HZ: u8 = 0b0100 << 4;
const DRDY_PULSE_MODE: u8 = 1 << 7;
const IF_INC: u8 = 0b0000_0100;
const INT1_DRDY_XL_G: u8 = 0b11;
const DRDY_XLDA: u8 = 0b001;
const DRDY_GDA: u8 = 0b010;
const DRDY_TDA: u8 = 0b100;

const ACCEL_SCALE: f32 = 9.81 * 2.0 / 32768.0;
const GYRO_SCALE: f32 = (8.75 / 1000.0) * (std::f32::consts::PI / 180.0);
const MOUNT_COS: f32 = -0.453_990_5; // cos(117 deg)
const MOUNT_SIN: f32 = 0.891_006_5; // sin(117 deg)

pub const OP_SUB_IMU: u16 = 0x0001;
pub const OP_GET_LATEST: u16 = 0x0002;

pub const FLAG_ACCEL_VALID: u8 = 1 << 0;
pub const FLAG_GYRO_VALID: u8 = 1 << 1;
pub const FLAG_TEMP_VALID: u8 = 1 << 2;

pub const SOURCE_LSM6DS3: u8 = 1;
pub const SOURCE_LSM6DS3TRC: u8 = 2;

#[repr(C)]
struct I2cMsg {
    addr: u16,
    flags: u16,
    len: u16,
    buf: *mut u8,
}

#[repr(C)]
struct I2cRdwrIoctlData {
    msgs: *mut I2cMsg,
    nmsgs: u32,
}

/// Naturally aligned 40-byte binary IMU sample pushed at ~104 Hz to subscribers.
#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct ImuSample {
    pub timestamp_ns: u64,
    pub accel: [f32; 3],
    pub gyro: [f32; 3],
    pub temp_c: f32,
    pub flags: u8,
    pub chip_source: u8,
    pub _pad: [u8; 2],
}

const _: () = assert!(std::mem::size_of::<ImuSample>() == 40);

impl ImuSample {
    fn to_bytes(&self) -> [u8; std::mem::size_of::<Self>()] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

pub fn rotate_v0_imu(x: f32, y: f32, z: f32) -> [f32; 3] {
    [
        MOUNT_COS * x + MOUNT_SIN * z,
        y,
        -MOUNT_SIN * x + MOUNT_COS * z,
    ]
}

struct Lsm6ds3 {
    fd: OwnedFd,
    chip_source: u8,
    temp_scale: f32,
}

impl Lsm6ds3 {
    fn open() -> io::Result<Self> {
        let cpath = CString::new(I2C_BUS_PATH).unwrap();
        let fd = unsafe { libc::open(cpath.as_ptr(), libc::O_RDWR | libc::O_CLOEXEC) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let owned = unsafe { OwnedFd::from_raw_fd(fd) };
        if unsafe { libc::ioctl(owned.as_raw_fd(), I2C_SLAVE as _, LSM6DS3_ADDR as libc::c_ulong) }
            < 0
        {
            return Err(io::Error::last_os_error());
        }
        let mut dev = Self {
            fd: owned,
            chip_source: SOURCE_LSM6DS3TRC,
            temp_scale: 256.0,
        };
        dev.init()?;
        Ok(dev)
    }

    fn write_reg(&self, reg: u8, val: u8) -> io::Result<()> {
        let mut buf = [reg, val];
        let mut msg = I2cMsg {
            addr: LSM6DS3_ADDR,
            flags: 0,
            len: 2,
            buf: buf.as_mut_ptr(),
        };
        let mut data = I2cRdwrIoctlData {
            msgs: &mut msg,
            nmsgs: 1,
        };
        if unsafe { libc::ioctl(self.fd.as_raw_fd(), I2C_RDWR as _, &mut data) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn read_regs(&self, start_reg: u8, rx: &mut [u8]) -> io::Result<()> {
        let mut reg = start_reg;
        let mut msgs = [
            I2cMsg {
                addr: LSM6DS3_ADDR,
                flags: 0,
                len: 1,
                buf: &mut reg,
            },
            I2cMsg {
                addr: LSM6DS3_ADDR,
                flags: I2C_M_RD,
                len: rx.len() as u16,
                buf: rx.as_mut_ptr(),
            },
        ];
        let mut data = I2cRdwrIoctlData {
            msgs: msgs.as_mut_ptr(),
            nmsgs: 2,
        };
        if unsafe { libc::ioctl(self.fd.as_raw_fd(), I2C_RDWR as _, &mut data) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn init(&mut self) -> io::Result<()> {
        // Soft reset
        self.write_reg(REG_CTRL3_C, 0x01)?;
        thread::sleep(Duration::from_millis(100));

        let mut who = [0u8; 1];
        self.read_regs(REG_WHO_AM_I, &mut who)?;
        match who[0] {
            0x6A => {
                self.chip_source = SOURCE_LSM6DS3TRC;
                self.temp_scale = 256.0;
            }
            0x69 => {
                self.chip_source = SOURCE_LSM6DS3;
                self.temp_scale = 16.0;
            }
            other => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("unexpected LSM6DS3 WHO_AM_I: 0x{other:02x}"),
                ));
            }
        }

        // Continuous update + auto-increment, 104 Hz accel (±2g) & gyro (±250 dps), pulse DRDY on INT1
        self.write_reg(REG_CTRL3_C, IF_INC)?;
        self.write_reg(REG_CTRL1_XL, ODR_104HZ)?;
        self.write_reg(REG_CTRL2_G, ODR_104HZ)?;
        self.write_reg(REG_DRDY_CFG, DRDY_PULSE_MODE)?;
        self.write_reg(REG_INT1_CTRL, INT1_DRDY_XL_G)?;
        Ok(())
    }

    fn read_burst(&self, ts_ns: u64) -> io::Result<ImuSample> {
        let mut rx = [0u8; 16];
        self.read_regs(REG_STAT_REG, &mut rx)?;
        let status = rx[0];
        let temp_raw = i16::from_le_bytes([rx[2], rx[3]]);
        let gx_raw = i16::from_le_bytes([rx[4], rx[5]]);
        let gy_raw = i16::from_le_bytes([rx[6], rx[7]]);
        let gz_raw = i16::from_le_bytes([rx[8], rx[9]]);
        let ax_raw = i16::from_le_bytes([rx[10], rx[11]]);
        let ay_raw = i16::from_le_bytes([rx[12], rx[13]]);
        let az_raw = i16::from_le_bytes([rx[14], rx[15]]);

        let ax = ax_raw as f32 * ACCEL_SCALE;
        let ay = ay_raw as f32 * ACCEL_SCALE;
        let az = az_raw as f32 * ACCEL_SCALE;
        let gx = gx_raw as f32 * GYRO_SCALE;
        let gy = gy_raw as f32 * GYRO_SCALE;
        let gz = gz_raw as f32 * GYRO_SCALE;

        let mut flags = 0u8;
        if (status & DRDY_XLDA) != 0 {
            flags |= FLAG_ACCEL_VALID;
        }
        if (status & DRDY_GDA) != 0 {
            flags |= FLAG_GYRO_VALID;
        }
        if (status & DRDY_TDA) != 0 {
            flags |= FLAG_TEMP_VALID;
        }

        Ok(ImuSample {
            timestamp_ns: ts_ns,
            accel: rotate_v0_imu(ay, -ax, az),
            gyro: rotate_v0_imu(gy, -gx, gz),
            temp_c: 25.0 + (temp_raw as f32 / self.temp_scale),
            flags,
            chip_source: self.chip_source,
            _pad: [0; 2],
        })
    }

    fn shutdown(&self) {
        let _ = self.write_reg(REG_INT1_CTRL, 0x00);
        let _ = self.write_reg(REG_CTRL1_XL, 0x00);
        let _ = self.write_reg(REG_CTRL2_G, 0x00);
    }
}

fn pin_irq_to_cpu2(label: &str) {
    let Ok(entries) = fs::read_dir("/sys/kernel/irq") else {
        return;
    };
    for entry in entries.flatten() {
        let irq = entry.file_name();
        let irq_s = irq.to_string_lossy();
        if !irq_s.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        if let Ok(actions) = fs::read_to_string(entry.path().join("actions")) {
            if actions.trim().split(',').any(|a| a == label) {
                let _ = fs::write(format!("/proc/irq/{irq_s}/smp_affinity_list"), "2\n");
            }
        }
    }
}

fn set_rt_cpu2() {
    unsafe {
        let mut set: libc::cpu_set_t = std::mem::zeroed();
        libc::CPU_SET(2, &mut set);
        libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
        let mut param: libc::sched_param = std::mem::zeroed();
        param.sched_priority = 10;
        libc::sched_setscheduler(0, libc::SCHED_FIFO, &param);
    }
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn imu_worker(
    subs: Arc<Mutex<Vec<UnixStream>>>,
    sub_count: Arc<AtomicUsize>,
    wake: Arc<(Mutex<()>, Condvar)>,
    latest: Arc<Mutex<ImuSample>>,
) {
    set_rt_cpu2();
    let mut ev_buf = [GpioEventData::default(); 16];
    let ev_bytes = std::mem::size_of::<GpioEventData>();

    while !STOP.load(Ordering::Relaxed) {
        if sub_count.load(Ordering::Relaxed) == 0 {
            let guard = wake.0.lock().unwrap();
            let _ = wake.1.wait_timeout(guard, Duration::from_millis(500));
            continue;
        }

        let dev = match Lsm6ds3::open() {
            Ok(d) => d,
            Err(e) => {
                eprintln!("imud: failed to init LSM6DS3: {e}");
                thread::sleep(Duration::from_millis(500));
                continue;
            }
        };
        let irq_fd = match request_line_event("imud", IMU_DRDY_GPIO, GPIOEVENT_REQUEST_BOTH_EDGES) {
            Ok(f) => f,
            Err(e) => {
                eprintln!("imud: failed to request GPIO{IMU_DRDY_GPIO}: {e}");
                dev.shutdown();
                thread::sleep(Duration::from_millis(500));
                continue;
            }
        };
        pin_irq_to_cpu2("imud");

        let mut pfd = libc::pollfd {
            fd: irq_fd.as_raw_fd(),
            events: libc::POLLIN | libc::POLLPRI,
            revents: 0,
        };

        while !STOP.load(Ordering::Relaxed) && sub_count.load(Ordering::Relaxed) > 0 {
            let ready = unsafe { libc::poll(&mut pfd, 1, 100) };
            if ready <= 0 {
                let mut guard = subs.lock().unwrap();
                guard.retain(|s| {
                    let mut sp = libc::pollfd {
                        fd: s.as_raw_fd(),
                        events: libc::POLLHUP | libc::POLLERR,
                        revents: 0,
                    };
                    let r = unsafe { libc::poll(&mut sp, 1, 0) };
                    r == 0 && (sp.revents & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL)) == 0
                });
                sub_count.store(guard.len(), Ordering::Relaxed);
                continue;
            }
            let n = unsafe {
                libc::read(
                    irq_fd.as_raw_fd(),
                    ev_buf.as_mut_ptr() as *mut libc::c_void,
                    ev_buf.len() * ev_bytes,
                )
            };
            if n < ev_bytes as isize {
                continue;
            }
            let count = (n as usize) / ev_bytes;
            let ts_ns = ev_buf[count - 1].timestamp;

            match dev.read_burst(ts_ns) {
                Ok(sample) => {
                    *latest.lock().unwrap() = sample;
                    let bytes = sample.to_bytes();
                    let mut guard = subs.lock().unwrap();
                    guard.retain_mut(|s| write_frame(s, OP_SUB_IMU, 0, &bytes).is_ok());
                    sub_count.store(guard.len(), Ordering::Relaxed);
                }
                Err(e) => {
                    eprintln!("imud: burst read error: {e}");
                    break;
                }
            }
        }

        dev.shutdown();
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
    let latest = Arc::new(Mutex::new(ImuSample::default()));

    let listener = bind_unix_listener(&socket_path, 0o660, Some("gpio"))?;
    listener.set_nonblocking(true)?;

    let w_subs = Arc::clone(&subs);
    let w_cnt = Arc::clone(&sub_count);
    let w_wake = Arc::clone(&wake);
    let w_lat = Arc::clone(&latest);
    let worker = thread::spawn(move || imu_worker(w_subs, w_cnt, w_wake, w_lat));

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
                                OP_SUB_IMU => {
                                    let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
                                    let mut guard = s_subs.lock().unwrap();
                                    guard.push(stream);
                                    s_cnt.store(guard.len(), Ordering::Relaxed);
                                    drop(guard);
                                    s_wake.1.notify_all();
                                }
                                OP_GET_LATEST => {
                                    let bytes = s_lat.lock().unwrap().to_bytes();
                                    let _ = write_frame(&mut stream, OP_GET_LATEST, 0, &bytes);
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
    fn v0_rotation_preserves_gravity_magnitude() {
        let v = rotate_v0_imu(0.0, 0.0, 9.81);
        let mag = (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt();
        assert!((mag - 9.81).abs() < 1e-4);
    }
}
