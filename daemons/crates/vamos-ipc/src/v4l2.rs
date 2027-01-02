//! Exact 64-bit Linux V4L2, Media Controller, DMA-BUF, and DMA-Heap ABI bindings
//! verified against Dragon Q6A aarch64/x86_64 Linux kernel headers.

use std::ffi::CString;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};

// ---- Media Controller ioctls & constants ----
pub const MEDIA_IOC_ENUM_ENTITIES: libc::c_ulong = 0xc100_7c01;
pub const MEDIA_IOC_ENUM_LINKS: libc::c_ulong = 0xc028_7c02;
pub const MEDIA_IOC_SETUP_LINK: libc::c_ulong = 0xc034_7c03;
pub const MEDIA_ENT_ID_FLAG_NEXT: u32 = 1 << 31;
pub const MEDIA_LNK_FL_ENABLED: u32 = 1 << 0;
pub const MEDIA_LNK_FL_IMMUTABLE: u32 = 1 << 1;

// ---- V4L2 ioctls & constants ----
pub const VIDIOC_QUERYCAP: libc::c_ulong = 0x8068_5600;
pub const VIDIOC_S_FMT: libc::c_ulong = 0xc0d0_5605;
pub const VIDIOC_REQBUFS: libc::c_ulong = 0xc014_5608;
pub const VIDIOC_QUERYBUF: libc::c_ulong = 0xc058_5609;
pub const VIDIOC_QBUF: libc::c_ulong = 0xc058_560f;
pub const VIDIOC_DQBUF: libc::c_ulong = 0xc058_5611;
pub const VIDIOC_STREAMON: libc::c_ulong = 0x4004_5612;
pub const VIDIOC_STREAMOFF: libc::c_ulong = 0x4004_5613;
pub const VIDIOC_S_PARM: libc::c_ulong = 0xc0cc_5616;
pub const VIDIOC_S_CTRL: libc::c_ulong = 0xc008_561c;
pub const VIDIOC_S_SELECTION: libc::c_ulong = 0xc040_565f;
pub const VIDIOC_SUBDEV_S_FMT: libc::c_ulong = 0xc058_5605;
pub const VIDIOC_SUBDEV_S_SELECTION: libc::c_ulong = 0xc040_563e;

pub const DMA_HEAP_IOCTL_ALLOC: libc::c_ulong = 0xc018_4800;
pub const DMA_BUF_IOCTL_SYNC: libc::c_ulong = 0x4008_6200;

pub const DMA_BUF_SYNC_READ: u64 = 1 << 0;
pub const DMA_BUF_SYNC_WRITE: u64 = 1 << 1;
pub const DMA_BUF_SYNC_START: u64 = 0 << 2;
pub const DMA_BUF_SYNC_END: u64 = 1 << 2;

pub const MEDIA_BUS_FMT_SBGGR12_1X12: u32 = 0x3008;
pub const MEDIA_BUS_FMT_YUYV8_1_5X8: u32 = 0x2004;
pub const V4L2_PIX_FMT_NV12: u32 = 0x3231_564e;
pub const V4L2_PIX_FMT_H264: u32 = 0x3436_3248;
pub const V4L2_PIX_FMT_HEVC: u32 = 0x4356_4548;

pub const V4L2_BUF_TYPE_VIDEO_OUTPUT: u32 = 2;
pub const V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE: u32 = 9;
pub const V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE: u32 = 10;

pub const V4L2_MEMORY_MMAP: u32 = 1;
pub const V4L2_MEMORY_DMABUF: u32 = 4;

pub const V4L2_FIELD_NONE: u32 = 1;
pub const V4L2_COLORSPACE_REC709: u32 = 3;
pub const V4L2_SUBDEV_FORMAT_ACTIVE: u32 = 1;
pub const V4L2_SEL_TGT_CROP: u32 = 0x0000;
pub const V4L2_SEL_TGT_COMPOSE: u32 = 0x0100;

pub const V4L2_BUF_FLAG_KEYFRAME: u32 = 0x0000_0008;
pub const V4L2_BUF_FLAG_TIMESTAMP_COPY: u32 = 0x0000_4000;

pub const V4L2_CID_MPEG_VIDEO_B_FRAMES: u32 = 0x0099_09ca;
pub const V4L2_CID_MPEG_VIDEO_GOP_SIZE: u32 = 0x0099_09cb;
pub const V4L2_CID_MPEG_VIDEO_BITRATE_MODE: u32 = 0x0099_09ce;
pub const V4L2_CID_MPEG_VIDEO_BITRATE: u32 = 0x0099_09cf;
pub const V4L2_CID_MPEG_VIDEO_BITRATE_PEAK: u32 = 0x0099_09d0;
pub const V4L2_CID_MPEG_VIDEO_HEADER_MODE: u32 = 0x0099_09d8;
pub const V4L2_CID_MPEG_VIDEO_FORCE_KEY_FRAME: u32 = 0x0099_09e5;
pub const V4L2_CID_MPEG_VIDEO_H264_I_PERIOD: u32 = 0x0099_0a66;
pub const V4L2_CID_MPEG_VIDEO_H264_LEVEL: u32 = 0x0099_0a67;
pub const V4L2_CID_MPEG_VIDEO_H264_LOOP_FILTER_MODE: u32 = 0x0099_0a6a;
pub const V4L2_CID_MPEG_VIDEO_H264_PROFILE: u32 = 0x0099_0a6b;
pub const V4L2_CID_MPEG_VIDEO_HEVC_MAX_QP: u32 = 0x0099_0b59;
pub const V4L2_CID_MPEG_VIDEO_HEVC_PROFILE: u32 = 0x0099_0b67;
pub const V4L2_CID_MPEG_VIDEO_HEVC_LEVEL: u32 = 0x0099_0b68;

pub const V4L2_MPEG_VIDEO_BITRATE_MODE_VBR: i32 = 0;
pub const V4L2_MPEG_VIDEO_BITRATE_MODE_CBR: i32 = 1;
pub const V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME: i32 = 1;
pub const V4L2_MPEG_VIDEO_HEVC_PROFILE_MAIN: i32 = 0;
pub const V4L2_MPEG_VIDEO_HEVC_LEVEL_4: i32 = 5;
pub const V4L2_MPEG_VIDEO_H264_PROFILE_CONSTRAINED_BASELINE: i32 = 1;
pub const V4L2_MPEG_VIDEO_H264_LEVEL_3_2: i32 = 10;
pub const V4L2_MPEG_VIDEO_H264_LOOP_FILTER_MODE_ENABLED: i32 = 0;

// ---- Kernel ABI structs (verified on 64-bit Linux) ----

#[repr(C)]
#[derive(Clone, Copy)]
pub struct MediaEntityDesc {
    pub id: u32,
    pub name: [u8; 32],
    pub kind: u32,
    pub revision: u32,
    pub flags: u32,
    pub group_id: u32,
    pub pads: u16,
    pub links: u16,
    pub reserved: [u32; 4],
    pub dev_major: u32,
    pub dev_minor: u32,
    pub raw_tail: [u8; 176],
}
const _: () = assert!(std::mem::size_of::<MediaEntityDesc>() == 256);

impl Default for MediaEntityDesc {
    fn default() -> Self {
        unsafe { std::mem::zeroed() }
    }
}

impl MediaEntityDesc {
    pub fn name_str(&self) -> &str {
        let len = self.name.iter().position(|&b| b == 0).unwrap_or(self.name.len());
        std::str::from_utf8(&self.name[..len]).unwrap_or("")
    }
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct MediaPadDesc {
    pub entity: u32,
    pub index: u16,
    pub _pad: u16,
    pub flags: u32,
    pub reserved: [u32; 2],
}
const _: () = assert!(std::mem::size_of::<MediaPadDesc>() == 20);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct MediaLinkDesc {
    pub source: MediaPadDesc,
    pub sink: MediaPadDesc,
    pub flags: u32,
    pub reserved: [u32; 2],
}
const _: () = assert!(std::mem::size_of::<MediaLinkDesc>() == 52);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct MediaLinksEnum {
    pub entity: u32,
    pub _pad: u32,
    pub pads: *mut MediaPadDesc,
    pub links: *mut MediaLinkDesc,
    pub reserved: [u32; 4],
}
const _: () = assert!(std::mem::size_of::<MediaLinksEnum>() == 40);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2MbFrameFmt {
    pub width: u32,
    pub height: u32,
    pub code: u32,
    pub field: u32,
    pub colorspace: u32,
    pub ycbcr_enc: u16,
    pub quantization: u16,
    pub xfer_func: u16,
    pub flags: u16,
    pub reserved: [u16; 10],
}
const _: () = assert!(std::mem::size_of::<V4l2MbFrameFmt>() == 48);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2SubdevFormat {
    pub which: u32,
    pub pad: u32,
    pub format: V4l2MbFrameFmt,
    pub stream: u32,
    pub reserved: [u32; 7],
}
const _: () = assert!(std::mem::size_of::<V4l2SubdevFormat>() == 88);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2Rect {
    pub left: i32,
    pub top: i32,
    pub width: u32,
    pub height: u32,
}
const _: () = assert!(std::mem::size_of::<V4l2Rect>() == 16);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2SubdevSelection {
    pub which: u32,
    pub pad: u32,
    pub target: u32,
    pub flags: u32,
    pub r: V4l2Rect,
    pub stream: u32,
    pub reserved: [u32; 7],
}
const _: () = assert!(std::mem::size_of::<V4l2SubdevSelection>() == 64);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct V4l2Capability {
    pub driver: [u8; 16],
    pub card: [u8; 32],
    pub bus_info: [u8; 32],
    pub version: u32,
    pub capabilities: u32,
    pub device_caps: u32,
    pub reserved: [u32; 3],
}
const _: () = assert!(std::mem::size_of::<V4l2Capability>() == 104);

impl Default for V4l2Capability {
    fn default() -> Self {
        unsafe { std::mem::zeroed() }
    }
}

#[repr(C, packed)]
#[derive(Clone, Copy, Default)]
pub struct V4l2PlanePixFormat {
    pub sizeimage: u32,
    pub bytesperline: u32,
    pub reserved: [u16; 6],
}
const _: () = assert!(std::mem::size_of::<V4l2PlanePixFormat>() == 20);

#[repr(C, packed)]
#[derive(Clone, Copy)]
pub struct V4l2PixFormatMplane {
    pub width: u32,
    pub height: u32,
    pub pixelformat: u32,
    pub field: u32,
    pub colorspace: u32,
    pub plane_fmt: [V4l2PlanePixFormat; 8],
    pub num_planes: u8,
    pub flags: u8,
    pub ycbcr_enc: u8,
    pub quantization: u8,
    pub xfer_func: u8,
    pub reserved: [u8; 7],
}
const _: () = assert!(std::mem::size_of::<V4l2PixFormatMplane>() == 192);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct V4l2FormatMplane {
    pub kind: u32,
    pub _pad: u32,
    pub pix_mp: V4l2PixFormatMplane,
    pub _tail: [u8; 8],
}
const _: () = assert!(std::mem::size_of::<V4l2FormatMplane>() == 208);

impl Default for V4l2FormatMplane {
    fn default() -> Self {
        unsafe { std::mem::zeroed() }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2Selection {
    pub kind: u32,
    pub target: u32,
    pub flags: u32,
    pub r: V4l2Rect,
    pub reserved: [u32; 9],
}
const _: () = assert!(std::mem::size_of::<V4l2Selection>() == 64);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct V4l2StreamParmOutput {
    pub kind: u32,
    pub capability: u32,
    pub outputmode: u32,
    pub timeperframe_num: u32,
    pub timeperframe_den: u32,
    pub extendedmode: u32,
    pub writebuffers: u32,
    pub reserved: [u32; 4],
    pub _pad: [u8; 160],
}
const _: () = assert!(std::mem::size_of::<V4l2StreamParmOutput>() == 204);

impl Default for V4l2StreamParmOutput {
    fn default() -> Self {
        unsafe { std::mem::zeroed() }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2Control {
    pub id: u32,
    pub value: i32,
}
const _: () = assert!(std::mem::size_of::<V4l2Control>() == 8);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct V4l2RequestBuffers {
    pub count: u32,
    pub kind: u32,
    pub memory: u32,
    pub capabilities: u32,
    pub flags: u8,
    pub reserved: [u8; 3],
}
const _: () = assert!(std::mem::size_of::<V4l2RequestBuffers>() == 20);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct V4l2Plane {
    pub bytesused: u32,
    pub length: u32,
    pub m_val: u64, // union: mem_offset (u32) | fd (i32) | userptr (u64)
    pub data_offset: u32,
    pub reserved: [u32; 11],
}
const _: () = assert!(std::mem::size_of::<V4l2Plane>() == 64);

impl Default for V4l2Plane {
    fn default() -> Self {
        unsafe { std::mem::zeroed() }
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct V4l2Buffer {
    pub index: u32,
    pub kind: u32,
    pub bytesused: u32,
    pub flags: u32,
    pub field: u32,
    pub _pad0: u32,
    pub tv_sec: i64,
    pub tv_usec: i64,
    pub timecode: [u8; 16],
    pub sequence: u32,
    pub memory: u32,
    pub m_planes: *mut V4l2Plane,
    pub length: u32,
    pub reserved2: u32,
    pub request_fd: i32,
    pub _pad1: u32,
}
const _: () = assert!(std::mem::size_of::<V4l2Buffer>() == 88);

impl Default for V4l2Buffer {
    fn default() -> Self {
        unsafe { std::mem::zeroed() }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct DmaHeapAllocationData {
    pub len: u64,
    pub fd: u32,
    pub fd_flags: u32,
    pub heap_flags: u64,
}
const _: () = assert!(std::mem::size_of::<DmaHeapAllocationData>() == 24);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct DmaBufSync {
    pub flags: u64,
}
const _: () = assert!(std::mem::size_of::<DmaBufSync>() == 8);

/// Retry an ioctl on EINTR.
pub fn ioctl_eintr<T>(fd: RawFd, req: libc::c_ulong, arg: *mut T) -> io::Result<()> {
    for _ in 0..100 {
        let ret = unsafe { libc::ioctl(fd, req as _, arg) };
        if ret == 0 {
            return Ok(());
        }
        let err = io::Error::last_os_error();
        if err.kind() != io::ErrorKind::Interrupted {
            return Err(err);
        }
    }
    Err(io::Error::new(io::ErrorKind::Interrupted, "ioctl EINTR loop"))
}

pub fn ioctl_eintr_noarg(fd: RawFd, req: libc::c_ulong) -> io::Result<()> {
    for _ in 0..100 {
        let ret = unsafe { libc::ioctl(fd, req as _) };
        if ret == 0 {
            return Ok(());
        }
        let err = io::Error::last_os_error();
        if err.kind() != io::ErrorKind::Interrupted {
            return Err(err);
        }
    }
    Err(io::Error::new(io::ErrorKind::Interrupted, "ioctl EINTR loop"))
}

pub fn sync_dma_buf(fd: RawFd, flags: u64) -> io::Result<()> {
    let mut s = DmaBufSync { flags };
    match ioctl_eintr(fd, DMA_BUF_IOCTL_SYNC, &mut s) {
        Ok(()) => Ok(()),
        Err(e) if e.raw_os_error() == Some(libc::ENOTTY) => Ok(()),
        Err(e) => Err(e),
    }
}

/// Qualcomm Venus NV12 layout matching `nv12_info.h`.
/// Returns `(stride, y_height, uv_height, buffer_size)`.
pub fn get_nv12_info(width: u32, height: u32) -> (u32, u32, u32, u32) {
    let align = |sz: u32, a: u32| (sz + a - 1) & !(a - 1);
    let stride = align(width, 128);
    let y_height = align(height, 32);
    let uv_height = align((height + 1) >> 1, 16);
    let extra = (16 * 1024u32).max(8 * stride);
    let y_plane = stride * y_height;
    let uv_plane = stride * uv_height + 4096;
    let mut size = align(y_plane + uv_plane + extra, 4096);
    size += align(width, 512) * 512;
    size = align(size, 4096);
    (stride, y_height, uv_height, size)
}

/// DMA-BUF allocated from `/dev/dma_heap/system` with an 8-byte trailing `frame_id` slot
/// compatible with VisionIPC `VisionBuf`.
pub struct DmaBuf {
    pub fd: OwnedFd,
    pub addr: *mut u8,
    pub len: usize,
    pub mmap_len: usize,
}

unsafe impl Send for DmaBuf {}
unsafe impl Sync for DmaBuf {}

impl DmaBuf {
    pub fn allocate(len: usize) -> io::Result<Self> {
        let heap_path = CString::new("/dev/dma_heap/system").unwrap();
        let heap_fd = unsafe { libc::open(heap_path.as_ptr(), libc::O_RDWR | libc::O_CLOEXEC) };
        if heap_fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let heap = unsafe { OwnedFd::from_raw_fd(heap_fd) };
        let mmap_len = len + std::mem::size_of::<u64>();
        let mut alloc = DmaHeapAllocationData {
            len: mmap_len as u64,
            fd: 0,
            fd_flags: (libc::O_RDWR | libc::O_CLOEXEC) as u32,
            heap_flags: 0,
        };
        ioctl_eintr(heap.as_raw_fd(), DMA_HEAP_IOCTL_ALLOC, &mut alloc)?;
        let fd = unsafe { OwnedFd::from_raw_fd(alloc.fd as RawFd) };
        let addr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                mmap_len,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                fd.as_raw_fd(),
                0,
            )
        };
        if addr == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            fd,
            addr: addr as *mut u8,
            len,
            mmap_len,
        })
    }

    pub fn sync_from_device(&self) -> io::Result<()> {
        sync_dma_buf(self.fd.as_raw_fd(), DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ)
    }

    pub fn sync_to_device(&self) -> io::Result<()> {
        sync_dma_buf(self.fd.as_raw_fd(), DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE)
    }

    pub fn set_frame_id(&self, id: u64) {
        unsafe {
            let ptr = self.addr.add(self.len) as *mut u64;
            std::ptr::write_volatile(ptr, id);
            #[cfg(target_arch = "aarch64")]
            std::arch::asm!(
                "dc cvac, {p}",
                "dsb sy",
                p = in(reg) ptr,
                options(nostack, preserves_flags)
            );
        }
    }

    pub fn as_slice(&self) -> &[u8] {
        unsafe { std::slice::from_raw_parts(self.addr, self.len) }
    }
}

impl Drop for DmaBuf {
    fn drop(&mut self) {
        if !self.addr.is_null() && self.mmap_len > 0 {
            unsafe {
                libc::munmap(self.addr as *mut libc::c_void, self.mmap_len);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nv12_info_matches_venus_1344x760() {
        let (stride, yh, uvh, sz) = get_nv12_info(1344, 760);
        assert_eq!(stride, 1408);
        assert_eq!(yh, 768);
        assert_eq!(uvh, 384);
        assert_eq!((stride * yh) % 4096, 0);
        assert_eq!(sz, 2_428_928);
    }
}
