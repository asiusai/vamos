//! Zero-dependency direct Linux ALSA kernel PCM driver for Dragon Q6A AudioReach:
//!   - Playback: `/dev/snd/pcmC0D0p` (48 kHz, S16_LE, stereo interleaved, RW_INTERLEAVED)
//!   - Capture:  `/dev/snd/pcmC0D2c` (48 kHz, S16_LE, stereo interleaved, RW_INTERLEAVED)
//!
//! Opens devices strictly on demand and closes them when idle so the Qualcomm ADSP
//! runtime-suspends to 100% sleep (`LPASS_HW_DCODEC=0`, `LPASS_HW_MACRO=0`).

use std::ffi::CString;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

pub const PLAYBACK_DEV: &str = "/dev/snd/pcmC0D0p";
pub const CAPTURE_DEV: &str = "/dev/snd/pcmC0D2c";
pub const SAMPLE_RATE: u32 = 48_000;
pub const CHANNELS: u32 = 2;

const SNDRV_PCM_IOCTL_HW_PARAMS: libc::c_ulong = 0xc260_4111;
const SNDRV_PCM_IOCTL_SW_PARAMS: libc::c_ulong = 0xc088_4113;
const SNDRV_PCM_IOCTL_PREPARE: libc::c_ulong = 0x4140;
const SNDRV_PCM_IOCTL_DROP: libc::c_ulong = 0x4143;
const SNDRV_PCM_IOCTL_DRAIN: libc::c_ulong = 0x4144;
const SNDRV_PCM_IOCTL_WRITEI_FRAMES: libc::c_ulong = 0x4018_4150;
const SNDRV_PCM_IOCTL_READI_FRAMES: libc::c_ulong = 0x8018_4151;

const SNDRV_PCM_HW_PARAM_ACCESS: usize = 0;
const SNDRV_PCM_HW_PARAM_FORMAT: usize = 1;
const SNDRV_PCM_HW_PARAM_SUBFORMAT: usize = 2;
const SNDRV_PCM_HW_PARAM_FIRST_INTERVAL: usize = 8;
const SNDRV_PCM_HW_PARAM_CHANNELS: usize = 10;
const SNDRV_PCM_HW_PARAM_RATE: usize = 11;
const SNDRV_PCM_HW_PARAM_PERIOD_SIZE: usize = 13;
const SNDRV_PCM_HW_PARAM_PERIODS: usize = 15;
const SNDRV_PCM_HW_PARAM_BUFFER_SIZE: usize = 17;

const SNDRV_PCM_ACCESS_RW_INTERLEAVED: usize = 3;
const SNDRV_PCM_FORMAT_S16_LE: usize = 2;
const SNDRV_PCM_SUBFORMAT_STD: usize = 0;

#[repr(C)]
#[derive(Clone, Copy)]
struct SndMask {
    bits: [u32; 8],
}

#[repr(C)]
#[derive(Clone, Copy)]
struct SndInterval {
    min: u32,
    max: u32,
    flags: u32,
}

#[repr(C)]
struct SndPcmHwParams {
    flags: u32,
    masks: [SndMask; 3],
    mres: [SndMask; 5],
    intervals: [SndInterval; 12],
    ires: [SndInterval; 9],
    rmask: u32,
    cmask: u32,
    info: u32,
    msbits: u32,
    rate_num: u32,
    rate_den: u32,
    fifo_size: usize,
    reserved: [u8; 64],
}

const _: () = assert!(std::mem::size_of::<SndPcmHwParams>() == 608);

#[repr(C)]
struct SndPcmSwParams {
    tstamp_mode: i32,
    period_step: u32,
    sleep_min: u32,
    avail_min: usize,
    xfer_align: usize,
    start_threshold: usize,
    stop_threshold: usize,
    silence_threshold: usize,
    silence_size: usize,
    boundary: usize,
    proto: u32,
    tstamp_type: u32,
    reserved: [u8; 56],
}

const _: () = assert!(std::mem::size_of::<SndPcmSwParams>() == 136);

#[repr(C)]
struct SndXferi {
    result: isize,
    buf: *mut libc::c_void,
    frames: usize,
}

const _: () = assert!(std::mem::size_of::<SndXferi>() == 24);

fn set_mask_bit(params: &mut SndPcmHwParams, idx: usize, bit: usize) {
    params.masks[idx].bits = [0; 8];
    params.masks[idx].bits[bit / 32] = 1u32 << (bit % 32);
}

fn set_interval_exact(params: &mut SndPcmHwParams, param: usize, val: u32) {
    let i = param - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL;
    params.intervals[i] = SndInterval {
        min: val,
        max: val,
        flags: 0x04, // integer
    };
}

fn init_hw_params() -> SndPcmHwParams {
    let mut p: SndPcmHwParams = unsafe { std::mem::zeroed() };
    for m in &mut p.masks {
        m.bits = [0xFFFF_FFFF; 8];
    }
    for iv in &mut p.intervals {
        iv.min = 0;
        iv.max = u32::MAX;
        iv.flags = 0;
    }
    p.rmask = 0xFFFF_FFFF;
    p
}

pub struct AlsaPcm {
    fd: OwnedFd,
    is_capture: bool,
}

impl AlsaPcm {
    pub fn open(path: &str, is_capture: bool, period_frames: u32, periods: u32) -> io::Result<Self> {
        let cpath = CString::new(path)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid alsa path"))?;
        let flags = libc::O_RDWR | libc::O_CLOEXEC;
        let fd = unsafe { libc::open(cpath.as_ptr(), flags) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let owned = unsafe { OwnedFd::from_raw_fd(fd) };

        let mut hw = init_hw_params();
        set_mask_bit(&mut hw, SNDRV_PCM_HW_PARAM_ACCESS, SNDRV_PCM_ACCESS_RW_INTERLEAVED);
        set_mask_bit(&mut hw, SNDRV_PCM_HW_PARAM_FORMAT, SNDRV_PCM_FORMAT_S16_LE);
        set_mask_bit(&mut hw, SNDRV_PCM_HW_PARAM_SUBFORMAT, SNDRV_PCM_SUBFORMAT_STD);
        set_interval_exact(&mut hw, SNDRV_PCM_HW_PARAM_CHANNELS, CHANNELS);
        set_interval_exact(&mut hw, SNDRV_PCM_HW_PARAM_RATE, SAMPLE_RATE);
        set_interval_exact(&mut hw, SNDRV_PCM_HW_PARAM_PERIOD_SIZE, period_frames);
        set_interval_exact(&mut hw, SNDRV_PCM_HW_PARAM_PERIODS, periods);
        set_interval_exact(&mut hw, SNDRV_PCM_HW_PARAM_BUFFER_SIZE, period_frames * periods);

        if unsafe {
            libc::ioctl(
                owned.as_raw_fd(),
                SNDRV_PCM_IOCTL_HW_PARAMS as _,
                &mut hw as *mut SndPcmHwParams,
            )
        } < 0
        {
            return Err(io::Error::last_os_error());
        }

        let actual_period =
            hw.intervals[SNDRV_PCM_HW_PARAM_PERIOD_SIZE - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL].min
                as usize;
        let actual_buffer =
            hw.intervals[SNDRV_PCM_HW_PARAM_BUFFER_SIZE - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL].min
                as usize;

        let mut sw: SndPcmSwParams = unsafe { std::mem::zeroed() };
        sw.period_step = 1;
        sw.avail_min = actual_period;
        sw.xfer_align = 1;
        sw.start_threshold = if is_capture { 1 } else { actual_period };
        sw.stop_threshold = actual_buffer;
        if unsafe {
            libc::ioctl(
                owned.as_raw_fd(),
                SNDRV_PCM_IOCTL_SW_PARAMS as _,
                &mut sw as *mut SndPcmSwParams,
            )
        } < 0
        {
            return Err(io::Error::last_os_error());
        }

        if unsafe { libc::ioctl(owned.as_raw_fd(), SNDRV_PCM_IOCTL_PREPARE as _) } < 0 {
            return Err(io::Error::last_os_error());
        }

        Ok(Self {
            fd: owned,
            is_capture,
        })
    }

    pub fn prepare(&self) -> io::Result<()> {
        if unsafe { libc::ioctl(self.fd.as_raw_fd(), SNDRV_PCM_IOCTL_PREPARE as _) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// Write stereo interleaved S16_LE frames (length = `frames * 2`), recovering from XRUN (-EPIPE).
    pub fn write_stereo(&self, stereo_i16: &[i16]) -> io::Result<usize> {
        let total_frames = stereo_i16.len() / 2;
        let mut written = 0;
        while written < total_frames {
            let mut xfer = SndXferi {
                result: 0,
                buf: unsafe { stereo_i16.as_ptr().add(written * 2) as *mut libc::c_void },
                frames: total_frames - written,
            };
            let ret = unsafe {
                libc::ioctl(
                    self.fd.as_raw_fd(),
                    SNDRV_PCM_IOCTL_WRITEI_FRAMES as _,
                    &mut xfer as *mut SndXferi,
                )
            };
            if ret < 0 {
                let err = io::Error::last_os_error();
                match err.raw_os_error() {
                    Some(libc::EINTR) => continue,
                    Some(libc::EPIPE) => {
                        self.prepare()?;
                        continue;
                    }
                    _ => return Err(err),
                }
            }
            if xfer.result > 0 {
                written += xfer.result as usize;
            } else {
                break;
            }
        }
        Ok(written)
    }

    /// Read stereo interleaved S16_LE frames into `stereo_i16`, recovering from XRUN (-EPIPE).
    pub fn read_stereo(&self, stereo_i16: &mut [i16]) -> io::Result<usize> {
        let total_frames = stereo_i16.len() / 2;
        let mut read = 0;
        while read < total_frames {
            let mut xfer = SndXferi {
                result: 0,
                buf: unsafe { stereo_i16.as_mut_ptr().add(read * 2) as *mut libc::c_void },
                frames: total_frames - read,
            };
            let ret = unsafe {
                libc::ioctl(
                    self.fd.as_raw_fd(),
                    SNDRV_PCM_IOCTL_READI_FRAMES as _,
                    &mut xfer as *mut SndXferi,
                )
            };
            if ret < 0 {
                let err = io::Error::last_os_error();
                match err.raw_os_error() {
                    Some(libc::EINTR) => continue,
                    Some(libc::EPIPE) => {
                        self.prepare()?;
                        continue;
                    }
                    _ => return Err(err),
                }
            }
            if xfer.result > 0 {
                read += xfer.result as usize;
            } else {
                break;
            }
        }
        Ok(read)
    }

    pub fn drain(&self) {
        if !self.is_capture {
            unsafe {
                libc::ioctl(self.fd.as_raw_fd(), SNDRV_PCM_IOCTL_DRAIN as _);
            }
        }
    }

    pub fn drop_stream(&self) {
        unsafe {
            libc::ioctl(self.fd.as_raw_fd(), SNDRV_PCM_IOCTL_DROP as _);
        }
    }
}
