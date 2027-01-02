//! Qualcomm Venus V4L2 M2M hardware encoder (H.264 / HEVC) with sticky DMA-BUF slot import
//! and a contiguous 8-byte-aligned `memfd` shared output ring (zero socket bitstream copy).

use std::collections::VecDeque;
use std::ffi::CString;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixStream;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use vamos_ipc::v4l2::{
    ioctl_eintr, sync_dma_buf, DmaBuf, V4l2Buffer, V4l2Capability, V4l2Control, V4l2FormatMplane,
    V4l2Plane, V4l2RequestBuffers, V4l2Selection, V4l2StreamParmOutput, DMA_BUF_SYNC_END,
    DMA_BUF_SYNC_READ, DMA_BUF_SYNC_START, DMA_BUF_SYNC_WRITE, V4L2_BUF_FLAG_KEYFRAME,
    V4L2_BUF_FLAG_TIMESTAMP_COPY, V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, V4L2_BUF_TYPE_VIDEO_OUTPUT,
    V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, V4L2_CID_MPEG_VIDEO_BITRATE,
    V4L2_CID_MPEG_VIDEO_BITRATE_MODE, V4L2_CID_MPEG_VIDEO_BITRATE_PEAK,
    V4L2_CID_MPEG_VIDEO_B_FRAMES, V4L2_CID_MPEG_VIDEO_FORCE_KEY_FRAME,
    V4L2_CID_MPEG_VIDEO_GOP_SIZE, V4L2_CID_MPEG_VIDEO_H264_I_PERIOD,
    V4L2_CID_MPEG_VIDEO_H264_LEVEL, V4L2_CID_MPEG_VIDEO_H264_LOOP_FILTER_MODE,
    V4L2_CID_MPEG_VIDEO_H264_PROFILE, V4L2_CID_MPEG_VIDEO_HEADER_MODE,
    V4L2_CID_MPEG_VIDEO_HEVC_LEVEL, V4L2_CID_MPEG_VIDEO_HEVC_MAX_QP,
    V4L2_CID_MPEG_VIDEO_HEVC_PROFILE, V4L2_COLORSPACE_REC709, V4L2_FIELD_NONE, V4L2_MEMORY_DMABUF,
    V4L2_MEMORY_MMAP, V4L2_MPEG_VIDEO_BITRATE_MODE_CBR, V4L2_MPEG_VIDEO_BITRATE_MODE_VBR,
    V4L2_MPEG_VIDEO_H264_LEVEL_3_2, V4L2_MPEG_VIDEO_H264_LOOP_FILTER_MODE_ENABLED,
    V4L2_MPEG_VIDEO_H264_PROFILE_CONSTRAINED_BASELINE,
    V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME, V4L2_MPEG_VIDEO_HEVC_LEVEL_4,
    V4L2_MPEG_VIDEO_HEVC_PROFILE_MAIN, V4L2_PIX_FMT_H264, V4L2_PIX_FMT_HEVC, V4L2_PIX_FMT_NV12,
    V4L2_SEL_TGT_CROP, VIDIOC_DQBUF, VIDIOC_QBUF, VIDIOC_QUERYBUF, VIDIOC_QUERYCAP, VIDIOC_REQBUFS,
    VIDIOC_STREAMOFF, VIDIOC_STREAMON, VIDIOC_S_CTRL, VIDIOC_S_FMT, VIDIOC_S_PARM,
    VIDIOC_S_SELECTION,
};
use vamos_ipc::write_frame;

pub const OP_ENCODED_PACKET: u16 = 0x0010;
const INPUT_BUFFER_COUNT: usize = 24;
const CAPTURE_BUFFER_COUNT: usize = 8;

static CACHED_VENUS_PATH: Mutex<Option<String>> = Mutex::new(None);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct EncOpenReq {
    pub in_width: u32,
    pub in_height: u32,
    pub out_width: u32,
    pub out_height: u32,
    pub fps: u32,
    pub bitrate: u32,
    pub gop_size: u32,
    pub b_frames: u32,
    pub buf_stride: u32,
    pub buf_uv_offset: u32,
    pub buf_len: u32,
    pub hevc: u8,
    pub constant_bitrate: u8,
    pub _pad: [u8; 2],
}
const _: () = assert!(std::mem::size_of::<EncOpenReq>() == 48);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct EncOpenReply {
    pub input_stride: u32,
    pub input_uv_offset: u32,
    pub input_size: u32,
    pub ring_size: u32,
    pub direct_import: u8,
    pub _pad: [u8; 3],
}
const _: () = assert!(std::mem::size_of::<EncOpenReply>() == 20);

impl EncOpenReply {
    pub fn to_bytes(&self) -> [u8; 20] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct EncFrameMeta {
    pub timestamp_sof: u64,
    pub timestamp_eof: u64,
    pub frame_id: u32,
    pub slot_id: u32,
}
const _: () = assert!(std::mem::size_of::<EncFrameMeta>() == 24);

/// 40-byte packet notification referencing contiguous slices in the shared `memfd` output ring.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct EncPacketNotice {
    pub timestamp_sof: u64,
    pub timestamp_eof: u64,
    pub frame_id: u32,
    pub flags: u32,
    pub header_offset: u32,
    pub header_len: u32,
    pub payload_offset: u32,
    pub payload_len: u32,
}
const _: () = assert!(std::mem::size_of::<EncPacketNotice>() == 40);

impl EncPacketNotice {
    fn to_bytes(&self) -> [u8; 40] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

pub struct ShmRing {
    pub fd: OwnedFd,
    addr: *mut u8,
    pub size: usize,
    pos: usize,
}
unsafe impl Send for ShmRing {}

impl ShmRing {
    fn create(size: usize) -> io::Result<Self> {
        let name = CString::new("encd-ring").unwrap();
        let fd = unsafe { libc::memfd_create(name.as_ptr(), libc::MFD_CLOEXEC) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let owned = unsafe { OwnedFd::from_raw_fd(fd) };
        if unsafe { libc::ftruncate(owned.as_raw_fd(), size as libc::off_t) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let addr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                size,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                owned.as_raw_fd(),
                0,
            )
        };
        if addr == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            fd: owned,
            addr: addr as *mut u8,
            size,
            pos: 0,
        })
    }

    /// Copy `hdr` and 8-byte-aligned `payload` into the ring; returns `(hdr_off, payload_off)`.
    fn write_packet(&mut self, hdr: &[u8], payload: &[u8]) -> Option<(u32, u32)> {
        let hdr_aligned = (hdr.len() + 7) & !7;
        let total = (hdr_aligned + payload.len() + 7) & !7;
        if total > self.size {
            return None;
        }
        if self.pos + total > self.size {
            self.pos = 0;
        }
        let hdr_off = self.pos;
        let payload_off = hdr_off + hdr_aligned;
        unsafe {
            if !hdr.is_empty() {
                std::ptr::copy_nonoverlapping(hdr.as_ptr(), self.addr.add(hdr_off), hdr.len());
            }
            if !payload.is_empty() {
                std::ptr::copy_nonoverlapping(payload.as_ptr(), self.addr.add(payload_off), payload.len());
            }
        }
        self.pos += total;
        Some((hdr_off as u32, payload_off as u32))
    }
}

impl Drop for ShmRing {
    fn drop(&mut self) {
        if !self.addr.is_null() && self.size > 0 {
            unsafe {
                libc::munmap(self.addr as *mut libc::c_void, self.size);
            }
        }
    }
}

fn cstr_bytes(arr: &[u8]) -> &str {
    let n = arr.iter().position(|&b| b == 0).unwrap_or(arr.len());
    std::str::from_utf8(&arr[..n]).unwrap_or("")
}

fn try_open_venus(path: &str) -> Option<OwnedFd> {
    let cp = CString::new(path).ok()?;
    let fd = unsafe { libc::open(cp.as_ptr(), libc::O_RDWR | libc::O_NONBLOCK | libc::O_CLOEXEC) };
    if fd < 0 {
        return None;
    }
    let owned = unsafe { OwnedFd::from_raw_fd(fd) };
    let mut cap = V4l2Capability::default();
    if ioctl_eintr(owned.as_raw_fd(), VIDIOC_QUERYCAP, &mut cap).is_ok()
        && cstr_bytes(&cap.driver) == "qcom-venus"
        && cstr_bytes(&cap.card).contains("encoder")
    {
        return Some(owned);
    }
    None
}

fn open_venus_encoder() -> io::Result<OwnedFd> {
    if let Some(p) = CACHED_VENUS_PATH.lock().unwrap().clone() {
        if let Some(fd) = try_open_venus(&p) {
            return Ok(fd);
        }
    }
    for i in 0..64 {
        let p = format!("/dev/video{i}");
        if let Some(fd) = try_open_venus(&p) {
            *CACHED_VENUS_PATH.lock().unwrap() = Some(p);
            return Ok(fd);
        }
    }
    Err(io::Error::new(
        io::ErrorKind::NotFound,
        "qcom-venus encoder device not found",
    ))
}

fn set_ctrl(fd: RawFd, id: u32, value: i32, required: bool) -> io::Result<()> {
    let mut c = V4l2Control { id, value };
    match ioctl_eintr(fd, VIDIOC_S_CTRL, &mut c) {
        Ok(()) => Ok(()),
        Err(_e) if !required => Ok(()),
        Err(e) => Err(e),
    }
}

pub fn find_nal<F>(data: &[u8], hevc: bool, mut pred: F) -> usize
where
    F: FnMut(usize, u8) -> bool,
{
    let mut i = 0usize;
    while i + 4 < data.len() {
        let sc = if data[i] == 0 && data[i + 1] == 0 {
            if data[i + 2] == 1 {
                3
            } else if data[i + 2] == 0 && data[i + 3] == 1 {
                4
            } else {
                0
            }
        } else {
            0
        };
        if sc == 0 {
            i += 1;
            continue;
        }
        let nal = if hevc {
            (data[i + sc] >> 1) & 0x3f
        } else {
            data[i + sc] & 0x1f
        };
        if pred(i, nal) {
            return i;
        }
        i += sc + 1;
    }
    data.len()
}

pub fn extract_codec_header(data: &[u8], hevc: bool) -> Vec<u8> {
    let end = find_nal(data, hevc, |pos, nal| {
        pos > 0 && if hevc { nal <= 31 } else { (1..=5).contains(&nal) }
    });
    if end < data.len() {
        data[..end].to_vec()
    } else {
        Vec::new()
    }
}

pub fn bitstream_is_keyframe(data: &[u8], hevc: bool) -> bool {
    let mut is_key = false;
    find_nal(data, hevc, |_, nal| {
        if if hevc { (19..=21).contains(&nal) } else { nal == 5 } {
            is_key = true;
            return true;
        }
        if hevc { nal <= 31 } else { (1..=5).contains(&nal) }
    });
    is_key
}

struct CaptureBuf {
    addr: *mut u8,
    len: usize,
}
unsafe impl Send for CaptureBuf {}

impl Drop for CaptureBuf {
    fn drop(&mut self) {
        if !self.addr.is_null() && self.len > 0 {
            unsafe {
                libc::munmap(self.addr as *mut libc::c_void, self.len);
            }
        }
    }
}

struct RegisteredInput {
    fd: OwnedFd,
    mapped: Option<(*mut u8, usize)>,
}
unsafe impl Send for RegisteredInput {}

impl Drop for RegisteredInput {
    fn drop(&mut self) {
        if let Some((addr, len)) = self.mapped {
            if !addr.is_null() && len > 0 {
                unsafe {
                    libc::munmap(addr as *mut libc::c_void, len);
                }
            }
        }
    }
}

struct InputSlotState {
    in_use: bool,
    bound_fd: RawFd,
    last_released: u64,
    staging: Option<DmaBuf>,
}

struct SharedState {
    slots: Mutex<(Vec<InputSlotState>, u64)>,
    slots_cv: Condvar,
    extras: Mutex<VecDeque<EncFrameMeta>>,
    extras_cv: Condvar,
    outstanding: AtomicU32,
    in_flight: AtomicU32,
    stop: AtomicBool,
}

pub struct VenusSession {
    venus_fd: RawFd,
    _venus_owner: OwnedFd,
    wakeup_fd: OwnedFd,
    shared: Arc<SharedState>,
    dq_thread: Option<thread::JoinHandle<()>>,
    registered: Vec<RegisteredInput>,
    in_width: u32,
    in_height: u32,
    buf_stride: u32,
    buf_uv_offset: u32,
    buf_len: u32,
    pub input_stride: u32,
    pub input_uv_offset: u32,
    pub input_size: u32,
    pub ring_size: u32,
    pub direct_import: bool,
    constant_bitrate: bool,
    current_bitrate: i32,
}

impl VenusSession {
    pub fn open(req: EncOpenReq, writer: Arc<Mutex<UnixStream>>) -> io::Result<(Self, OwnedFd)> {
        let venus = open_venus_encoder()?;
        let fd = venus.as_raw_fd();
        let ev_raw = unsafe { libc::eventfd(0, libc::EFD_NONBLOCK | libc::EFD_CLOEXEC) };
        if ev_raw < 0 {
            return Err(io::Error::last_os_error());
        }
        let wakeup_fd = unsafe { OwnedFd::from_raw_fd(ev_raw) };

        let out_w = req.out_width.min(req.in_width);
        let out_h = req.out_height.min(req.in_height);
        let hevc = req.hevc != 0;
        let cbr = req.constant_bitrate != 0;

        let mut in_fmt = V4l2FormatMplane::default();
        in_fmt.kind = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
        in_fmt.pix_mp.width = req.in_width;
        in_fmt.pix_mp.height = req.in_height;
        in_fmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12;
        in_fmt.pix_mp.field = V4L2_FIELD_NONE;
        in_fmt.pix_mp.colorspace = V4L2_COLORSPACE_REC709;
        ioctl_eintr(fd, VIDIOC_S_FMT, &mut in_fmt)?;

        let mut cap_fmt = V4l2FormatMplane::default();
        cap_fmt.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        cap_fmt.pix_mp.width = out_w;
        cap_fmt.pix_mp.height = out_h;
        cap_fmt.pix_mp.pixelformat = if hevc { V4L2_PIX_FMT_HEVC } else { V4L2_PIX_FMT_H264 };
        cap_fmt.pix_mp.field = V4L2_FIELD_NONE;
        ioctl_eintr(fd, VIDIOC_S_FMT, &mut cap_fmt)?;

        let mut crop = V4l2Selection::default();
        crop.kind = V4L2_BUF_TYPE_VIDEO_OUTPUT;
        crop.target = V4L2_SEL_TGT_CROP;
        crop.r.width = req.in_width;
        crop.r.height = req.in_height;
        ioctl_eintr(fd, VIDIOC_S_SELECTION, &mut crop)?;

        let input_size = in_fmt.pix_mp.plane_fmt[0].sizeimage;
        let input_stride = in_fmt.pix_mp.plane_fmt[0].bytesperline;
        let input_uv_offset = input_stride * in_fmt.pix_mp.height;
        let min_req = input_uv_offset + input_stride * ((req.in_height + 1) / 2);
        if in_fmt.pix_mp.num_planes != 1
            || cap_fmt.pix_mp.num_planes != 1
            || cap_fmt.pix_mp.plane_fmt[0].sizeimage == 0
            || input_size < min_req
        {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "invalid Venus buffer geometry"));
        }

        let mut parm = V4l2StreamParmOutput::default();
        parm.kind = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
        parm.timeperframe_num = 1;
        parm.timeperframe_den = req.fps.max(1);
        ioctl_eintr(fd, VIDIOC_S_PARM, &mut parm)?;

        set_ctrl(fd, V4L2_CID_MPEG_VIDEO_BITRATE_MODE, if cbr { V4L2_MPEG_VIDEO_BITRATE_MODE_CBR } else { V4L2_MPEG_VIDEO_BITRATE_MODE_VBR }, true)?;
        set_ctrl(fd, V4L2_CID_MPEG_VIDEO_BITRATE, req.bitrate as i32, true)?;
        set_ctrl(fd, V4L2_CID_MPEG_VIDEO_GOP_SIZE, req.gop_size as i32, true)?;
        set_ctrl(fd, V4L2_CID_MPEG_VIDEO_B_FRAMES, req.b_frames as i32, true)?;
        set_ctrl(fd, V4L2_CID_MPEG_VIDEO_HEADER_MODE, V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME, true)?;
        let _ = set_ctrl(fd, V4L2_CID_MPEG_VIDEO_BITRATE_PEAK, req.bitrate as i32, false);
        if hevc {
            set_ctrl(fd, V4L2_CID_MPEG_VIDEO_HEVC_PROFILE, V4L2_MPEG_VIDEO_HEVC_PROFILE_MAIN, true)?;
            set_ctrl(fd, V4L2_CID_MPEG_VIDEO_HEVC_LEVEL, V4L2_MPEG_VIDEO_HEVC_LEVEL_4, true)?;
            set_ctrl(fd, V4L2_CID_MPEG_VIDEO_HEVC_MAX_QP, 51, true)?;
        } else {
            let _ = set_ctrl(fd, V4L2_CID_MPEG_VIDEO_H264_PROFILE, V4L2_MPEG_VIDEO_H264_PROFILE_CONSTRAINED_BASELINE, false);
            let _ = set_ctrl(fd, V4L2_CID_MPEG_VIDEO_H264_LEVEL, V4L2_MPEG_VIDEO_H264_LEVEL_3_2, false);
            let _ = set_ctrl(fd, V4L2_CID_MPEG_VIDEO_H264_LOOP_FILTER_MODE, V4L2_MPEG_VIDEO_H264_LOOP_FILTER_MODE_ENABLED, false);
            set_ctrl(fd, V4L2_CID_MPEG_VIDEO_H264_I_PERIOD, 1, true)?;
        }

        let mut cap_req = V4l2RequestBuffers {
            count: CAPTURE_BUFFER_COUNT as u32,
            kind: V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
            memory: V4L2_MEMORY_MMAP,
            ..Default::default()
        };
        ioctl_eintr(fd, VIDIOC_REQBUFS, &mut cap_req)?;
        if cap_req.count == 0 {
            return Err(io::Error::new(io::ErrorKind::Other, "Venus 0 capture bufs"));
        }

        let mut capture_bufs = Vec::with_capacity(cap_req.count as usize);
        for i in 0..cap_req.count {
            let mut plane = V4l2Plane::default();
            let mut buf = V4l2Buffer::default();
            buf.index = i;
            buf.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
            buf.memory = V4L2_MEMORY_MMAP;
            buf.length = 1;
            buf.m_planes = &mut plane;
            ioctl_eintr(fd, VIDIOC_QUERYBUF, &mut buf)?;

            let offset = (plane.m_val & 0xffff_ffff) as libc::off_t;
            let addr = unsafe {
                libc::mmap(
                    std::ptr::null_mut(),
                    plane.length as usize,
                    libc::PROT_READ | libc::PROT_WRITE,
                    libc::MAP_SHARED,
                    fd,
                    offset,
                )
            };
            if addr == libc::MAP_FAILED {
                return Err(io::Error::last_os_error());
            }
            capture_bufs.push(CaptureBuf {
                addr: addr as *mut u8,
                len: plane.length as usize,
            });
            let mut qplane = V4l2Plane::default();
            qplane.length = plane.length;
            let mut qbuf = V4l2Buffer::default();
            qbuf.index = i;
            qbuf.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
            qbuf.memory = V4L2_MEMORY_MMAP;
            qbuf.length = 1;
            qbuf.m_planes = &mut qplane;
            ioctl_eintr(fd, VIDIOC_QBUF, &mut qbuf)?;
        }

        let mut in_req = V4l2RequestBuffers {
            count: INPUT_BUFFER_COUNT as u32,
            kind: V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
            memory: V4L2_MEMORY_DMABUF,
            ..Default::default()
        };
        ioctl_eintr(fd, VIDIOC_REQBUFS, &mut in_req)?;
        if in_req.count == 0 {
            return Err(io::Error::new(io::ErrorKind::Other, "Venus 0 input slots"));
        }

        let ring_size: usize = if req.bitrate >= 2_000_000 { 4 * 1024 * 1024 } else { 1024 * 1024 };
        let ring = ShmRing::create(ring_size)?;
        let dup_fd = unsafe { libc::fcntl(ring.fd.as_raw_fd(), libc::F_DUPFD_CLOEXEC, 0) };
        if dup_fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let client_ring_fd = unsafe { OwnedFd::from_raw_fd(dup_fd) };

        let mut cap_type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        ioctl_eintr(fd, VIDIOC_STREAMON, &mut cap_type)?;
        let mut out_type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
        if let Err(e) = ioctl_eintr(fd, VIDIOC_STREAMON, &mut out_type) {
            let _ = ioctl_eintr(fd, VIDIOC_STREAMOFF, &mut cap_type);
            return Err(e);
        }

        let direct_import = req.buf_stride == input_stride
            && req.buf_uv_offset == input_uv_offset
            && req.buf_len >= input_size;

        let slots: Vec<InputSlotState> = (0..in_req.count)
            .map(|_| InputSlotState {
                in_use: false,
                bound_fd: -1,
                last_released: 0,
                staging: None,
            })
            .collect();

        let shared = Arc::new(SharedState {
            slots: Mutex::new((slots, 0)),
            slots_cv: Condvar::new(),
            extras: Mutex::new(VecDeque::new()),
            extras_cv: Condvar::new(),
            outstanding: AtomicU32::new(0),
            in_flight: AtomicU32::new(0),
            stop: AtomicBool::new(false),
        });

        let dq_shared = Arc::clone(&shared);
        let dq_wake_fd = wakeup_fd.as_raw_fd();
        pin_encoder_thread();
        let dq_thread = thread::spawn(move || {
            dequeue_loop(fd, dq_wake_fd, hevc, capture_bufs, ring, dq_shared, writer);
        });

        eprintln!(
            "encd: Venus opened {}x{} -> {}x{} {} {}bps fps={} direct={} ring={}KB",
            req.in_width,
            req.in_height,
            out_w,
            out_h,
            if hevc { "HEVC" } else { "H264" },
            req.bitrate,
            req.fps,
            direct_import,
            ring_size / 1024
        );

        Ok((
            Self {
                venus_fd: fd,
                _venus_owner: venus,
                wakeup_fd,
                shared,
                dq_thread: Some(dq_thread),
                registered: Vec::new(),
                in_width: req.in_width,
                in_height: req.in_height,
                buf_stride: req.buf_stride,
                buf_uv_offset: req.buf_uv_offset,
                buf_len: req.buf_len,
                input_stride,
                input_uv_offset,
                input_size,
                ring_size: ring_size as u32,
                direct_import,
                constant_bitrate: cbr,
                current_bitrate: req.bitrate as i32,
            },
            client_ring_fd,
        ))
    }

    pub fn register_bufs(&mut self, fds: Vec<OwnedFd>) -> io::Result<()> {
        self.registered.clear();
        for fd in fds {
            let mapped = if self.direct_import {
                None
            } else {
                let len = self.buf_len as usize;
                let addr = unsafe {
                    libc::mmap(
                        std::ptr::null_mut(),
                        len,
                        libc::PROT_READ,
                        libc::MAP_SHARED,
                        fd.as_raw_fd(),
                        0,
                    )
                };
                if addr == libc::MAP_FAILED {
                    return Err(io::Error::last_os_error());
                }
                Some((addr as *mut u8, len))
            };
            self.registered.push(RegisteredInput { fd, mapped });
        }
        Ok(())
    }

    fn acquire_slot(&self, preferred_fd: RawFd, prefer_staging: bool) -> Option<usize> {
        let mut guard = self.shared.slots.lock().unwrap();
        let find = |slots: &[InputSlotState]| -> Option<usize> {
            let mut free_unmatched: Option<usize> = None;
            let mut free_lru: Option<usize> = None;
            let mut oldest = u64::MAX;
            for (i, s) in slots.iter().enumerate() {
                if s.in_use {
                    continue;
                }
                if preferred_fd >= 0 && s.bound_fd == preferred_fd {
                    return Some(i);
                }
                if prefer_staging && s.staging.is_some() {
                    if s.bound_fd == s.staging.as_ref().unwrap().fd.as_raw_fd() {
                        return Some(i);
                    }
                    if free_unmatched.is_none() {
                        free_unmatched = Some(i);
                    }
                } else if !prefer_staging && s.bound_fd < 0 && s.staging.is_none() {
                    if free_unmatched.is_none() {
                        free_unmatched = Some(i);
                    }
                } else if prefer_staging && s.bound_fd < 0 && free_unmatched.is_none() {
                    free_unmatched = Some(i);
                }
                if s.last_released < oldest {
                    oldest = s.last_released;
                    free_lru = Some(i);
                }
            }
            free_unmatched.or(free_lru)
        };

        let deadline = Instant::now() + Duration::from_millis(1000);
        loop {
            if let Some(idx) = find(&guard.0) {
                guard.0[idx].in_use = true;
                self.shared.in_flight.fetch_add(1, Ordering::AcqRel);
                return Some(idx);
            }
            let rem = deadline.saturating_duration_since(Instant::now());
            if rem.is_zero() {
                return None;
            }
            let (g, _) = self.shared.slots_cv.wait_timeout(guard, rem).unwrap();
            guard = g;
        }
    }

    fn release_slot(&self, idx: usize) {
        let mut guard = self.shared.slots.lock().unwrap();
        let seq = guard.1 + 1;
        guard.1 = seq;
        if let Some(s) = guard.0.get_mut(idx) {
            if s.in_use {
                s.in_use = false;
                s.last_released = seq;
                let cur = self.shared.in_flight.load(Ordering::Relaxed);
                if cur > 0 {
                    self.shared.in_flight.fetch_sub(1, Ordering::SeqCst);
                }
            }
        }
        self.shared.slots_cv.notify_all();
    }

    pub fn encode_frame(&mut self, meta: EncFrameMeta) -> io::Result<()> {
        let reg_idx = meta.slot_id as usize;
        if reg_idx >= self.registered.len() {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid slot_id"));
        }
        let src_fd = self.registered[reg_idx].fd.as_raw_fd();
        let slot_idx = self
            .acquire_slot(if self.direct_import { src_fd } else { -1 }, !self.direct_import)
            .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "Venus input queue full"))?;

        let (q_fd, q_len) = if self.direct_import {
            (src_fd, self.buf_len)
        } else {
            let mut guard = self.shared.slots.lock().unwrap();
            if guard.0[slot_idx].staging.is_none() {
                guard.0[slot_idx].staging = Some(DmaBuf::allocate(self.input_size as usize)?);
            }
            let dst = guard.0[slot_idx].staging.as_ref().unwrap();
            let (src_addr, _) = self.registered[reg_idx].mapped.unwrap();
            sync_dma_buf(src_fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ)?;
            sync_dma_buf(dst.fd.as_raw_fd(), DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE)?;
            unsafe {
                let w = self.in_width as usize;
                for row in 0..self.in_height as usize {
                    std::ptr::copy_nonoverlapping(
                        src_addr.add(row * self.buf_stride as usize),
                        dst.addr.add(row * self.input_stride as usize),
                        w,
                    );
                }
                let uv_h = ((self.in_height + 1) / 2) as usize;
                for row in 0..uv_h {
                    std::ptr::copy_nonoverlapping(
                        src_addr.add(self.buf_uv_offset as usize + row * self.buf_stride as usize),
                        dst.addr.add(self.input_uv_offset as usize + row * self.input_stride as usize),
                        w,
                    );
                }
            }
            sync_dma_buf(dst.fd.as_raw_fd(), DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE)?;
            sync_dma_buf(src_fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ)?;
            (dst.fd.as_raw_fd(), dst.len as u32)
        };

        {
            let mut guard = self.shared.slots.lock().unwrap();
            guard.0[slot_idx].bound_fd = q_fd;
        }

        let mut plane = V4l2Plane::default();
        plane.bytesused = self.input_size;
        plane.length = q_len;
        plane.m_val = q_fd as u32 as u64;

        let mut buf = V4l2Buffer::default();
        buf.index = slot_idx as u32;
        buf.kind = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
        buf.memory = V4L2_MEMORY_DMABUF;
        buf.length = 1;
        buf.m_planes = &mut plane;
        buf.flags = V4L2_BUF_FLAG_TIMESTAMP_COPY;
        buf.tv_sec = (meta.timestamp_eof / 1_000_000_000) as i64;
        buf.tv_usec = ((meta.timestamp_eof / 1_000) % 1_000_000) as i64;

        {
            let mut ex = self.shared.extras.lock().unwrap();
            ex.push_back(meta);
        }
        self.shared.outstanding.fetch_add(1, Ordering::SeqCst);

        if let Err(e) = ioctl_eintr(self.venus_fd, VIDIOC_QBUF, &mut buf) {
            self.shared.extras.lock().unwrap().pop_back();
            self.shared.outstanding.fetch_sub(1, Ordering::SeqCst);
            self.release_slot(slot_idx);
            return Err(e);
        }
        self.shared.extras_cv.notify_one();
        Ok(())
    }

    pub fn set_bitrate(&mut self, mut bitrate: i32) {
        if !self.constant_bitrate || bitrate <= 0 {
            return;
        }
        bitrate = bitrate.clamp(32_000, 160_000_000);
        bitrate -= bitrate % 100;
        if bitrate == self.current_bitrate {
            return;
        }
        if set_ctrl(self.venus_fd, V4L2_CID_MPEG_VIDEO_BITRATE, bitrate, true).is_ok() {
            self.current_bitrate = bitrate;
        }
    }

    pub fn request_keyframe(&self) {
        let _ = set_ctrl(self.venus_fd, V4L2_CID_MPEG_VIDEO_FORCE_KEY_FRAME, 0, true);
    }

    pub fn flush(&self, force_keyframe: bool) {
        let deadline = Instant::now() + Duration::from_millis(2000);
        let mut guard = self.shared.slots.lock().unwrap();
        while self.shared.outstanding.load(Ordering::SeqCst) > 0
            || self.shared.in_flight.load(Ordering::SeqCst) > 0
        {
            let rem = deadline.saturating_duration_since(Instant::now());
            if rem.is_zero() {
                eprintln!(
                    "encd: flush timed out (outstanding={} in_flight={})",
                    self.shared.outstanding.load(Ordering::Relaxed),
                    self.shared.in_flight.load(Ordering::Relaxed)
                );
                break;
            }
            let (g, _) = self.shared.slots_cv.wait_timeout(guard, rem).unwrap();
            guard = g;
        }
        drop(guard);
        if force_keyframe {
            self.request_keyframe();
        }
    }

    fn wake_dq(&self) {
        let one: u64 = 1;
        unsafe {
            libc::write(
                self.wakeup_fd.as_raw_fd(),
                &one as *const u64 as *const libc::c_void,
                8,
            );
        }
    }
}

impl Drop for VenusSession {
    fn drop(&mut self) {
        self.flush(false);
        self.shared.stop.store(true, Ordering::SeqCst);
        self.shared.outstanding.store(0, Ordering::SeqCst);
        self.wake_dq();
        if let Some(h) = self.dq_thread.take() {
            let _ = h.join();
        }
        let mut out_type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
        let _ = ioctl_eintr(self.venus_fd, VIDIOC_STREAMOFF, &mut out_type);
        let mut cap_type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        let _ = ioctl_eintr(self.venus_fd, VIDIOC_STREAMOFF, &mut cap_type);
    }
}

fn pin_encoder_thread() {
    #[repr(C)]
    struct LinuxSchedParam {
        sched_priority: libc::c_int,
    }
    unsafe {
        let mut set: libc::cpu_set_t = std::mem::zeroed();
        libc::CPU_SET(5, &mut set);
        if libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set) != 0 {
            libc::CPU_ZERO(&mut set);
            libc::CPU_SET(2, &mut set);
            libc::CPU_SET(5, &mut set);
            let _ = libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
        }
        let param = LinuxSchedParam { sched_priority: 52 };
        let _ = libc::syscall(
            libc::SYS_sched_setscheduler,
            0 as libc::pid_t,
            libc::SCHED_FIFO,
            &param as *const LinuxSchedParam,
        );
    }
}

fn dequeue_loop(
    fd: RawFd,
    wake_fd: RawFd,
    hevc: bool,
    capture_bufs: Vec<CaptureBuf>,
    mut ring: ShmRing,
    shared: Arc<SharedState>,
    writer: Arc<Mutex<UnixStream>>,
) {
    pin_encoder_thread();
    let mut codec_header: Vec<u8> = Vec::new();

    while !shared.stop.load(Ordering::Relaxed) || shared.outstanding.load(Ordering::Relaxed) > 0 {
        let mut pfds = [
            libc::pollfd {
                fd,
                events: libc::POLLIN | libc::POLLOUT,
                revents: 0,
            },
            libc::pollfd {
                fd: wake_fd,
                events: libc::POLLIN,
                revents: 0,
            },
        ];
        let ret = unsafe { libc::poll(pfds.as_mut_ptr(), 2, 100) };
        if ret <= 0 {
            continue;
        }
        if (pfds[1].revents & libc::POLLIN) != 0 {
            let mut drained = 0u64;
            while unsafe { libc::read(wake_fd, &mut drained as *mut u64 as *mut libc::c_void, 8) } > 0 {}
        }

        let rev = pfds[0].revents;
        if (rev & libc::POLLIN) != 0 {
            loop {
                let mut plane = V4l2Plane::default();
                let mut buf = V4l2Buffer::default();
                buf.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
                buf.memory = V4L2_MEMORY_MMAP;
                buf.length = 1;
                buf.m_planes = &mut plane;
                if unsafe { libc::ioctl(fd, VIDIOC_DQBUF as _, &mut buf) } != 0 {
                    break;
                }
                let idx = buf.index as usize;
                if idx >= capture_bufs.len() {
                    shared.outstanding.store(0, Ordering::SeqCst);
                    shared.stop.store(true, Ordering::SeqCst);
                    shared.slots_cv.notify_all();
                    break;
                }

                let meta = {
                    let mut ex = shared.extras.lock().unwrap();
                    if ex.is_empty() {
                        let (g, _) = shared
                            .extras_cv
                            .wait_timeout(ex, Duration::from_millis(100))
                            .unwrap();
                        ex = g;
                    }
                    ex.pop_front()
                };

                let off = plane.data_offset as usize;
                let used = plane.bytesused as usize;
                if off <= used && used <= capture_bufs[idx].len {
                    if let Some(m) = meta {
                        let raw = unsafe {
                            std::slice::from_raw_parts(capture_bufs[idx].addr.add(off), used - off)
                        };
                        let mut flags = buf.flags;
                        if (flags & V4L2_BUF_FLAG_KEYFRAME) == 0 && bitstream_is_keyframe(raw, hevc) {
                            flags |= V4L2_BUF_FLAG_KEYFRAME;
                        }
                        if codec_header.is_empty() && (flags & V4L2_BUF_FLAG_KEYFRAME) != 0 {
                            codec_header = extract_codec_header(raw, hevc);
                        }
                        let has_hdr = !codec_header.is_empty()
                            && raw.len() >= codec_header.len()
                            && &raw[..codec_header.len()] == codec_header.as_slice();
                        let hdr_slice: &[u8] = if (flags & V4L2_BUF_FLAG_KEYFRAME) != 0 && !codec_header.is_empty() {
                            &codec_header
                        } else {
                            &[]
                        };
                        let payload_slice = if has_hdr {
                            &raw[codec_header.len()..]
                        } else {
                            raw
                        };

                        if let Some((hdr_off, pay_off)) = ring.write_packet(hdr_slice, payload_slice) {
                            let notice = EncPacketNotice {
                                timestamp_sof: m.timestamp_sof,
                                timestamp_eof: m.timestamp_eof,
                                frame_id: m.frame_id,
                                flags,
                                header_offset: hdr_off,
                                header_len: hdr_slice.len() as u32,
                                payload_offset: pay_off,
                                payload_len: payload_slice.len() as u32,
                            };
                            if let Ok(mut w) = writer.lock() {
                                if write_frame(&mut *w, OP_ENCODED_PACKET, 0, &notice.to_bytes()).is_err() {
                                    shared.stop.store(true, Ordering::SeqCst);
                                }
                            }
                        }
                    }
                }

                let _ = shared.outstanding.fetch_update(Ordering::SeqCst, Ordering::Relaxed, |v| {
                    if v > 0 { Some(v - 1) } else { Some(0) }
                });
                if shared.outstanding.load(Ordering::SeqCst) == 0 && shared.in_flight.load(Ordering::SeqCst) == 0 {
                    let _g = shared.slots.lock().unwrap();
                    shared.slots_cv.notify_all();
                }

                let mut qplane = V4l2Plane::default();
                qplane.length = capture_bufs[idx].len as u32;
                let mut qbuf = V4l2Buffer::default();
                qbuf.index = idx as u32;
                qbuf.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
                qbuf.memory = V4L2_MEMORY_MMAP;
                qbuf.length = 1;
                qbuf.m_planes = &mut qplane;
                if ioctl_eintr(fd, VIDIOC_QBUF, &mut qbuf).is_err() {
                    shared.outstanding.store(0, Ordering::SeqCst);
                    shared.stop.store(true, Ordering::SeqCst);
                    shared.slots_cv.notify_all();
                    break;
                }
            }
        }

        if (rev & libc::POLLOUT) != 0 {
            loop {
                let mut plane = V4l2Plane::default();
                let mut buf = V4l2Buffer::default();
                buf.kind = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
                buf.memory = V4L2_MEMORY_DMABUF;
                buf.length = 1;
                buf.m_planes = &mut plane;
                if unsafe { libc::ioctl(fd, VIDIOC_DQBUF as _, &mut buf) } != 0 {
                    break;
                }
                let idx = buf.index as usize;
                let mut guard = shared.slots.lock().unwrap();
                let seq = guard.1 + 1;
                guard.1 = seq;
                if let Some(s) = guard.0.get_mut(idx) {
                    if s.in_use {
                        s.in_use = false;
                        s.last_released = seq;
                        let cur = shared.in_flight.load(Ordering::Relaxed);
                        if cur > 0 {
                            shared.in_flight.fetch_sub(1, Ordering::SeqCst);
                        }
                    }
                }
                shared.slots_cv.notify_all();
            }
        }

        if (rev & (libc::POLLERR | libc::POLLNVAL)) != 0 {
            eprintln!("encd: Venus poll error 0x{rev:x} (Err_Fatal); exiting for supervisor restart");
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn annexb_hevc_header_and_keyframe_detection() {
        let mut bs = Vec::new();
        bs.extend_from_slice(&[0, 0, 0, 1, 32 << 1, 1, 0xaa]);
        bs.extend_from_slice(&[0, 0, 0, 1, 33 << 1, 1, 0xbb]);
        bs.extend_from_slice(&[0, 0, 0, 1, 34 << 1, 1, 0xcc]);
        let hdr_len = bs.len();
        bs.extend_from_slice(&[0, 0, 0, 1, 19 << 1, 1, 0xdd, 0xee]);

        assert!(bitstream_is_keyframe(&bs, true));
        let hdr = extract_codec_header(&bs, true);
        assert_eq!(hdr.len(), hdr_len);
    }

    #[test]
    fn annexb_h264_pframe_not_keyframe() {
        let bs = [0, 0, 0, 1, 0x41, 0x9a, 0x01, 0x02];
        assert!(!bitstream_is_keyframe(&bs, false));
    }
}
