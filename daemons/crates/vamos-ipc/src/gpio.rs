//! Linux gpiochip v1 character device helpers for Dragon TLMM (`f100000.pinctrl`).
//! Matches the exact ioctls used by vamos/hardware.py, m10d.py, and v0/sensord.py.

use std::ffi::CString;
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::path::{Path, PathBuf};

pub const TLMM_SYSFS: &str = "/sys/bus/platform/devices/f100000.pinctrl";

pub const GPIOHANDLE_REQUEST_INPUT: u32 = 1 << 0;
pub const GPIOHANDLE_REQUEST_OUTPUT: u32 = 1 << 1;
pub const GPIOEVENT_REQUEST_RISING_EDGE: u32 = 1 << 0;
pub const GPIOEVENT_REQUEST_FALLING_EDGE: u32 = 1 << 1;
pub const GPIOEVENT_REQUEST_BOTH_EDGES: u32 =
    GPIOEVENT_REQUEST_RISING_EDGE | GPIOEVENT_REQUEST_FALLING_EDGE;

// Linux <linux/gpio.h> v1 ioctl numbers on aarch64/x86_64
const GPIO_GET_LINEHANDLE_IOCTL: libc::c_ulong = 0xc16cb403;
const GPIO_GET_LINEEVENT_IOCTL: libc::c_ulong = 0xc030b404;
const GPIOHANDLE_SET_LINE_VALUES_IOCTL: libc::c_ulong = 0xc040b409;

#[repr(C)]
struct GpioHandleRequest {
    lineoffsets: [u32; 64],
    flags: u32,
    default_values: [u8; 64],
    consumer_label: [u8; 32],
    lines: u32,
    fd: i32,
}

#[repr(C)]
struct GpioHandleData {
    values: [u8; 64],
}

#[repr(C)]
struct GpioEventRequest {
    lineoffset: u32,
    handleflags: u32,
    eventflags: u32,
    consumer_label: [u8; 32],
    fd: i32,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct GpioEventData {
    pub timestamp: u64,
    pub id: u32,
}

/// Find the Dragon TLMM `/dev/gpiochipN` device path.
pub fn find_tlmm_gpiochip() -> io::Result<PathBuf> {
    if let Ok(entries) = fs::read_dir(TLMM_SYSFS) {
        let mut chips: Vec<String> = entries
            .flatten()
            .filter_map(|e| {
                let name = e.file_name().to_string_lossy().into_owned();
                if name.starts_with("gpiochip") {
                    Some(name)
                } else {
                    None
                }
            })
            .collect();
        chips.sort();
        if let Some(chip) = chips.into_iter().next() {
            return Ok(PathBuf::from("/dev").join(chip));
        }
    }
    // Fallback to gpiochip0 if sysfs path is unavailable.
    let fallback = PathBuf::from("/dev/gpiochip0");
    if fallback.exists() {
        return Ok(fallback);
    }
    Err(io::Error::new(
        io::ErrorKind::NotFound,
        format!("TLMM gpiochip not found under {TLMM_SYSFS}"),
    ))
}

fn open_chip(path: &Path) -> io::Result<OwnedFd> {
    let cpath = CString::new(path.to_string_lossy().as_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid gpiochip path"))?;
    let fd = unsafe { libc::open(cpath.as_ptr(), libc::O_RDONLY | libc::O_CLOEXEC) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

fn copy_label(dst: &mut [u8; 32], label: &str) {
    let bytes = label.as_bytes();
    let n = bytes.len().min(31);
    dst[..n].copy_from_slice(&bytes[..n]);
    dst[n] = 0;
}

/// An owned GPIO output line handle (one or more lines).
pub struct GpioOutput {
    fd: OwnedFd,
    count: usize,
}

impl GpioOutput {
    pub fn request(label: &str, lines: &[(u32, u8)]) -> io::Result<Self> {
        if lines.is_empty() || lines.len() > 64 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid GPIO line count",
            ));
        }
        let chip_path = find_tlmm_gpiochip()?;
        let chip = open_chip(&chip_path)?;
        let mut req = GpioHandleRequest {
            lineoffsets: [0; 64],
            flags: GPIOHANDLE_REQUEST_OUTPUT,
            default_values: [0; 64],
            consumer_label: [0; 32],
            lines: lines.len() as u32,
            fd: -1,
        };
        for (i, &(offset, val)) in lines.iter().enumerate() {
            req.lineoffsets[i] = offset;
            req.default_values[i] = val;
        }
        copy_label(&mut req.consumer_label, label);
        let ret = unsafe {
            libc::ioctl(
                chip.as_raw_fd(),
                GPIO_GET_LINEHANDLE_IOCTL as _,
                &mut req as *mut GpioHandleRequest,
            )
        };
        if ret < 0 || req.fd < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            fd: unsafe { OwnedFd::from_raw_fd(req.fd) },
            count: lines.len(),
        })
    }

    pub fn set(&self, values: &[u8]) -> io::Result<()> {
        if values.len() != self.count {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "GPIO value count mismatch",
            ));
        }
        let mut data = GpioHandleData { values: [0; 64] };
        data.values[..self.count].copy_from_slice(values);
        let ret = unsafe {
            libc::ioctl(
                self.fd.as_raw_fd(),
                GPIOHANDLE_SET_LINE_VALUES_IOCTL as _,
                &mut data as *mut GpioHandleData,
            )
        };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
}

/// Request an interrupt-driven GPIO event FD (for IMU DRDY, button, etc.).
pub fn request_line_event(label: &str, pin: u32, event_flags: u32) -> io::Result<OwnedFd> {
    let chip_path = find_tlmm_gpiochip()?;
    let chip = open_chip(&chip_path)?;
    let mut req = GpioEventRequest {
        lineoffset: pin,
        handleflags: GPIOHANDLE_REQUEST_INPUT,
        eventflags: event_flags,
        consumer_label: [0; 32],
        fd: -1,
    };
    copy_label(&mut req.consumer_label, label);
    let ret = unsafe {
        libc::ioctl(
            chip.as_raw_fd(),
            GPIO_GET_LINEEVENT_IOCTL as _,
            &mut req as *mut GpioEventRequest,
        )
    };
    if ret < 0 || req.fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { OwnedFd::from_raw_fd(req.fd) })
}
