//! `camd`: VamOS native camera daemon for Dragon Q6A (3x OS04C10 + mainline CAMSS VFE PIX).
//!
//! Owns `/dev/media0`, CSIPHY/CSID/VFE subdevs, OS04C10 CCI sensors, 20 Hz CLOCK_MONOTONIC_RAW
//! software phase lock, auto-exposure, and the zero-copy `/dev/dma_heap/system` NV12 ring.
//! Streams strictly on demand when clients subscribe to `/run/vamos/camd.sock`, sharing DMA-BUF
//! FDs once via `SCM_RIGHTS` and pushing compact 64-byte frame events at 20 Hz.

mod ae;
mod os04c10;
mod sync;

use std::collections::HashMap;
use std::ffi::CString;
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use ae::{calculate_exposure_value_fast, get_exposure_rect, AutoExposure, Rect};
use os04c10::{
    build_gamma_lut, build_vfe_regs, default_init_regs, exposure_regs, FRAME_HEIGHT,
    FRAME_WIDTH, LINEARIZATION_LUT, OS04_20FPS_VTS, OS04_DRIVER_VTS, OUT_HEIGHT, OUT_SCALE,
    OUT_WIDTH, PIXEL_SIZE_MM, START_REGS, STOP_REGS, VIGNETTING_LUT,
};
use sync::{FrameSync, PERIOD_NS};
use vamos_ipc::clock::{boottime_ns, monotonic_raw_ns};
use vamos_ipc::socket::{bind_unix_listener, send_with_fds};
use vamos_ipc::v4l2::{
    get_nv12_info, ioctl_eintr, ioctl_eintr_noarg, DmaBuf, MediaEntityDesc, MediaLinkDesc,
    MediaLinksEnum, MediaPadDesc, V4l2Buffer, V4l2FormatMplane, V4l2Plane, V4l2RequestBuffers,
    V4l2SubdevFormat, V4l2SubdevSelection, MEDIA_BUS_FMT_SBGGR12_1X12, MEDIA_BUS_FMT_YUYV8_1_5X8,
    MEDIA_ENT_ID_FLAG_NEXT, MEDIA_IOC_ENUM_ENTITIES, MEDIA_IOC_ENUM_LINKS, MEDIA_IOC_SETUP_LINK,
    MEDIA_LNK_FL_ENABLED, MEDIA_LNK_FL_IMMUTABLE, V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
    V4L2_FIELD_NONE, V4L2_MEMORY_DMABUF, V4L2_PIX_FMT_NV12, V4L2_SEL_TGT_COMPOSE,
    V4L2_SUBDEV_FORMAT_ACTIVE, VIDIOC_DQBUF, VIDIOC_QBUF, VIDIOC_REQBUFS, VIDIOC_STREAMOFF,
    VIDIOC_STREAMON, VIDIOC_SUBDEV_S_FMT, VIDIOC_SUBDEV_S_SELECTION, VIDIOC_S_FMT,
};
use vamos_ipc::{read_frame, write_frame, FrameHeader};

const DEFAULT_SOCKET: &str = "/run/vamos/camd.sock";
const N_RING_BUFS: usize = 18; // matches openpilot VIPC_BUFFER_COUNT
const VFE_QUEUE_DEPTH: usize = 4;
const ONE_PIX_CSID_SOURCE_PAD: u16 = 4;
const CAMERA_RECONNECT_TIMEOUT_NS: u64 = 30_000_000_000;

// Dragon CAMSS / OS04C10 custom kernel ioctls
const ONE_SENSOR_WRITE_REGS: libc::c_ulong = 0x4010_5301;
const VFE_WRITE_REGS: libc::c_ulong = 0x4010_2301;
const VFE_WRITE_DMI: libc::c_ulong = 0x4018_2302;
const VFE_REG_UPDATE: libc::c_ulong = 0x0000_2306;
const VFE_SET_UV_OFFSET: libc::c_ulong = 0x4004_230a;

// IPC opcodes
pub const OP_SUBSCRIBE: u16 = 0x0001; // req: u32 cam_mask (bit 0=wide, 1=road, 2=driver)
pub const OP_STREAM_INFO: u16 = 0x0010; // pushed with SCM_RIGHTS (N_RING_BUFS fds)
pub const OP_READY: u16 = 0x0011; // flags = active_mask
pub const OP_FRAME: u16 = 0x0012; // 64-byte FrameEvent pushed at 20 Hz

#[repr(C)]
#[derive(Clone, Copy)]
struct OneSensorRegWrite {
    addr: u16,
    data: u16,
}

#[repr(C)]
struct OneSensorWriteRegsCmd {
    regs: u64,
    count: u32,
    data_width: u8,
    pad: [u8; 3],
}
const _: () = assert!(std::mem::size_of::<OneSensorWriteRegsCmd>() == 16);

#[repr(C)]
struct VfeWriteRegsCmd {
    regs: u64,
    count: u32,
    pad: u32,
}
const _: () = assert!(std::mem::size_of::<VfeWriteRegsCmd>() == 16);

#[repr(C)]
struct VfeDmiCmd {
    dmi_cfg_offset: u32,
    ram_select: u8,
    pad: [u8; 3],
    count: u32,
    _pad2: u32,
    data: u64,
}
const _: () = assert!(std::mem::size_of::<VfeDmiCmd>() == 24);

#[repr(C)]
#[derive(Clone, Copy)]
pub struct StreamInfo {
    pub cam_num: u32,
    pub n_bufs: u32,
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub uv_offset: u32,
    pub yuv_size: u32,
    pub mmap_len: u32,
}
const _: () = assert!(std::mem::size_of::<StreamInfo>() == 32);

impl StreamInfo {
    fn to_bytes(&self) -> [u8; 32] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct FrameEvent {
    pub timestamp_sof: u64,
    pub timestamp_eof: u64,
    pub frame_id: u32,
    pub cam_num: u32,
    pub buf_idx: u32,
    pub integ_lines: u32,
    pub gain: f32,
    pub measured_grey: f32,
    pub target_grey: f32,
    pub exposure_val_pct: f32,
    pub high_conv_gain: u8,
    pub _pad: [u8; 7],
}
const _: () = assert!(std::mem::size_of::<FrameEvent>() == 56);

impl FrameEvent {
    fn to_bytes(&self) -> [u8; 56] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

struct CameraRoute {
    cam_num: usize,
    csiphy: &'static str,
    csid: &'static str,
    vfe: &'static str,
    video: &'static str,
    sensor: &'static str,
    i2c_bus: u32,
    lanes: usize,
    focal_len: f32,
    vignetting: bool,
    driver: bool,
}

const ROUTES: [CameraRoute; 3] = [
    CameraRoute {
        cam_num: 0,
        csiphy: "msm_csiphy3",
        csid: "msm_csid1",
        vfe: "msm_vfe1_pix",
        video: "msm_vfe1_video3",
        sensor: "os04c10 20-0036",
        i2c_bus: 20,
        lanes: 2,
        focal_len: 1.71,
        vignetting: false,
        driver: false,
    },
    CameraRoute {
        cam_num: 1,
        csiphy: "msm_csiphy2",
        csid: "msm_csid0",
        vfe: "msm_vfe0_pix",
        video: "msm_vfe0_video3",
        sensor: "os04c10 18-0036",
        i2c_bus: 18,
        lanes: 2,
        focal_len: 8.0,
        vignetting: true,
        driver: false,
    },
    CameraRoute {
        cam_num: 2,
        csiphy: "msm_csiphy0",
        csid: "msm_csid2",
        vfe: "msm_vfe2_pix",
        video: "msm_vfe2_video3",
        sensor: "os04c10 16-0036",
        i2c_bus: 16,
        lanes: 4,
        focal_len: 1.71,
        vignetting: false,
        driver: true,
    },
];

fn open_dev(path: &str, flags: libc::c_int) -> io::Result<OwnedFd> {
    let cp = CString::new(path).unwrap();
    let fd = unsafe { libc::open(cp.as_ptr(), flags | libc::O_CLOEXEC) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

fn open_entity(entities: &HashMap<String, MediaEntityDesc>, name: &str, flags: libc::c_int) -> io::Result<OwnedFd> {
    let ent = entities
        .get(name)
        .filter(|e| e.dev_major != 0)
        .ok_or_else(|| io::Error::from_raw_os_error(libc::ENODEV))?;
    open_dev(&format!("/dev/char/{}:{}", ent.dev_major, ent.dev_minor), flags)
}

fn reset_media_graph(media_fd: RawFd) -> HashMap<String, MediaEntityDesc> {
    let mut entities = HashMap::new();
    let mut ent = MediaEntityDesc::default();
    ent.id = MEDIA_ENT_ID_FLAG_NEXT;
    while ioctl_eintr(media_fd, MEDIA_IOC_ENUM_ENTITIES, &mut ent).is_ok() {
        let name = ent.name_str().to_string();
        entities.insert(name.clone(), ent);
        if name.starts_with("msm_csiphy") || name.starts_with("msm_csid") {
            let mut links = vec![MediaLinkDesc::default(); ent.links as usize];
            let mut desc = MediaLinksEnum {
                entity: ent.id,
                _pad: 0,
                pads: std::ptr::null_mut(),
                links: links.as_mut_ptr(),
                reserved: [0; 4],
            };
            if ioctl_eintr(media_fd, MEDIA_IOC_ENUM_LINKS, &mut desc).is_ok() {
                for link in &mut links {
                    if (link.flags & (MEDIA_LNK_FL_ENABLED | MEDIA_LNK_FL_IMMUTABLE)) == MEDIA_LNK_FL_ENABLED {
                        link.flags &= !MEDIA_LNK_FL_ENABLED;
                        let _ = ioctl_eintr(media_fd, MEDIA_IOC_SETUP_LINK, link);
                    }
                }
            }
        }
        ent.id |= MEDIA_ENT_ID_FLAG_NEXT;
    }
    entities
}

fn enable_media_link(
    media_fd: RawFd,
    entities: &HashMap<String, MediaEntityDesc>,
    src: &str,
    src_pad: u16,
    sink: &str,
) -> io::Result<()> {
    let src_id = entities.get(src).ok_or_else(|| io::Error::from_raw_os_error(libc::ENODEV))?.id;
    let sink_id = entities.get(sink).ok_or_else(|| io::Error::from_raw_os_error(libc::ENODEV))?.id;
    let mut link = MediaLinkDesc {
        source: MediaPadDesc { entity: src_id, index: src_pad, ..Default::default() },
        sink: MediaPadDesc { entity: sink_id, index: 0, ..Default::default() },
        flags: MEDIA_LNK_FL_ENABLED,
        reserved: [0; 2],
    };
    ioctl_eintr(media_fd, MEDIA_IOC_SETUP_LINK, &mut link)
}

fn write_sensor_regs(sensor_fd: RawFd, regs: &[(u16, u16)]) -> io::Result<()> {
    if regs.is_empty() {
        return Ok(());
    }
    let mut batch: Vec<OneSensorRegWrite> = Vec::with_capacity(regs.len().min(64));
    let flush = |b: &mut Vec<OneSensorRegWrite>| -> io::Result<()> {
        if b.is_empty() {
            return Ok(());
        }
        let mut cmd = OneSensorWriteRegsCmd {
            regs: b.as_ptr() as u64,
            count: b.len() as u32,
            data_width: 1,
            pad: [0; 3],
        };
        ioctl_eintr(sensor_fd, ONE_SENSOR_WRITE_REGS, &mut cmd)?;
        b.clear();
        Ok(())
    };
    for &(addr, data) in regs {
        batch.push(OneSensorRegWrite { addr, data });
        if addr == 0x0103 {
            flush(&mut batch)?;
            thread::sleep(Duration::from_millis(5));
        }
    }
    flush(&mut batch)
}

fn set_subdev_fmt(fd: RawFd, pad: u32, w: u32, h: u32, code: u32) -> io::Result<()> {
    let mut fmt = V4l2SubdevFormat::default();
    fmt.which = V4L2_SUBDEV_FORMAT_ACTIVE;
    fmt.pad = pad;
    fmt.format.width = w;
    fmt.format.height = h;
    fmt.format.code = code;
    fmt.format.field = V4L2_FIELD_NONE;
    ioctl_eintr(fd, VIDIOC_SUBDEV_S_FMT, &mut fmt)?;
    if fmt.format.code != code || fmt.format.width != w || fmt.format.height != h {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "subdev format mismatch"));
    }
    Ok(())
}

struct ActiveCamera {
    route: &'static CameraRoute,
    video_fd: OwnedFd,
    sensor_fd: OwnedFd,
    streaming: bool,
    zero_copy: bool,
    ring_bufs: Vec<DmaBuf>,
    vfe_bufs: Vec<DmaBuf>,
    n_vfe_bufs: usize,
    next_queue_idx: usize,
    next_ring_idx: usize,
    stride: u32,
    uv_offset: u32,
    yuv_size: u32,
    vipc_stride: u32,
    vipc_uv_offset: u32,
    vipc_yuv_size: u32,
    readout_time_ns: u64,
    ae: AutoExposure,
    ae_rect: Rect,
    frame_id: u32,
    publish: bool,
    last_frame_ns: u64,
    last_capture_eof: u64,
    last_capture_ts: u64,
}

impl ActiveCamera {
    fn open(route: &'static CameraRoute, entities: &HashMap<String, MediaEntityDesc>, frame_sync: bool) -> io::Result<Self> {
        // Verify DT CSI-2 lane count
        let dt_path = format!("/sys/bus/i2c/devices/{}-0036/of_node/port/endpoint/data-lanes", route.i2c_bus);
        let lane_cfg = fs::read(&dt_path)?;
        if lane_cfg.len() != route.lanes * 4 {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "CSI-2 lane count mismatch"));
        }

        if !entities.contains_key(route.csiphy)
            || !entities.contains_key(route.csid)
            || !entities.contains_key(route.vfe)
        {
            return Err(io::Error::new(io::ErrorKind::NotFound, "CAMSS route unavailable"));
        }

        let video_fd = open_entity(entities, route.video, libc::O_RDWR | libc::O_NONBLOCK)?;
        let sensor_fd = open_entity(entities, route.sensor, libc::O_RDWR)?;

        let vts = (if route.driver { OS04_DRIVER_VTS } else { OS04_20FPS_VTS }) - if frame_sync { 4 } else { 0 };
        write_sensor_regs(sensor_fd.as_raw_fd(), &default_init_regs(route.driver))?;
        write_sensor_regs(sensor_fd.as_raw_fd(), &[(0x380e, (vts >> 8) as u16), (0x380f, (vts & 0xff) as u16)])?;

        // Enable media links only after sensor responded
        {
            let media_fd = open_dev("/dev/media0", libc::O_RDWR)?;
            enable_media_link(media_fd.as_raw_fd(), entities, route.csiphy, 1, route.csid)?;
            enable_media_link(media_fd.as_raw_fd(), entities, route.csid, ONE_PIX_CSID_SOURCE_PAD, route.vfe)?;
        }

        // Configure subdev formats
        {
            let fd = open_entity(entities, route.csiphy, libc::O_RDWR)?;
            set_subdev_fmt(fd.as_raw_fd(), 0, FRAME_WIDTH, FRAME_HEIGHT, MEDIA_BUS_FMT_SBGGR12_1X12)?;
            set_subdev_fmt(fd.as_raw_fd(), 1, FRAME_WIDTH, FRAME_HEIGHT, MEDIA_BUS_FMT_SBGGR12_1X12)?;
        }
        {
            let fd = open_entity(entities, route.csid, libc::O_RDWR)?;
            set_subdev_fmt(fd.as_raw_fd(), 0, FRAME_WIDTH, FRAME_HEIGHT, MEDIA_BUS_FMT_SBGGR12_1X12)?;
            set_subdev_fmt(fd.as_raw_fd(), ONE_PIX_CSID_SOURCE_PAD as u32, FRAME_WIDTH, FRAME_HEIGHT, MEDIA_BUS_FMT_SBGGR12_1X12)?;
        }
        set_subdev_fmt(sensor_fd.as_raw_fd(), 0, FRAME_WIDTH, FRAME_HEIGHT, MEDIA_BUS_FMT_SBGGR12_1X12)?;
        {
            let fd = open_entity(entities, route.vfe, libc::O_RDWR)?;
            set_subdev_fmt(fd.as_raw_fd(), 0, FRAME_WIDTH, FRAME_HEIGHT, MEDIA_BUS_FMT_SBGGR12_1X12)?;
            let mut sel = V4l2SubdevSelection::default();
            sel.which = V4L2_SUBDEV_FORMAT_ACTIVE;
            sel.pad = 0;
            sel.target = V4L2_SEL_TGT_COMPOSE;
            sel.r.width = OUT_WIDTH;
            sel.r.height = OUT_HEIGHT;
            ioctl_eintr(fd.as_raw_fd(), VIDIOC_SUBDEV_S_SELECTION, &mut sel)?;
            set_subdev_fmt(fd.as_raw_fd(), 1, OUT_WIDTH, OUT_HEIGHT, MEDIA_BUS_FMT_YUYV8_1_5X8)?;
        }

        let (vipc_stride, vipc_yh, _, vipc_yuv_size) = get_nv12_info(OUT_WIDTH, OUT_HEIGHT);
        let vipc_uv_offset = vipc_stride * vipc_yh;
        let mut stride = vipc_stride;
        let mut yuv_size = stride * OUT_HEIGHT * 3 / 2;

        let mut vfmt = V4l2FormatMplane::default();
        vfmt.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        vfmt.pix_mp.width = OUT_WIDTH;
        vfmt.pix_mp.height = OUT_HEIGHT;
        vfmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12;
        vfmt.pix_mp.num_planes = 1;
        vfmt.pix_mp.plane_fmt[0].bytesperline = stride;
        vfmt.pix_mp.plane_fmt[0].sizeimage = yuv_size;
        ioctl_eintr(video_fd.as_raw_fd(), VIDIOC_S_FMT, &mut vfmt)?;
        if vfmt.pix_mp.pixelformat != V4L2_PIX_FMT_NV12
            || vfmt.pix_mp.num_planes != 1
            || vfmt.pix_mp.width != OUT_WIDTH
            || vfmt.pix_mp.height != OUT_HEIGHT
        {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "VFE PIX NV12 rejected"));
        }
        stride = vfmt.pix_mp.plane_fmt[0].bytesperline;
        yuv_size = vfmt.pix_mp.plane_fmt[0].sizeimage;
        let uv_offset = stride * OUT_HEIGHT;

        // Allocate shared VisionIPC-compatible DMA-BUF ring
        let mut ring_bufs = Vec::with_capacity(N_RING_BUFS);
        for _ in 0..N_RING_BUFS {
            ring_bufs.push(DmaBuf::allocate(vipc_yuv_size as usize)?);
        }

        // Try direct zero-copy into the shared ring first
        let mut zero_copy = false;
        let mut n_vfe_bufs = VFE_QUEUE_DEPTH;
        let mut vfe_bufs = Vec::new();
        let mut uv_arg = vipc_uv_offset;
        if stride == vipc_stride && ioctl_eintr(video_fd.as_raw_fd(), VFE_SET_UV_OFFSET, &mut uv_arg).is_ok() {
            let mut req = V4l2RequestBuffers {
                count: N_RING_BUFS as u32,
                kind: V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                memory: V4L2_MEMORY_DMABUF,
                ..Default::default()
            };
            if ioctl_eintr(video_fd.as_raw_fd(), VIDIOC_REQBUFS, &mut req).is_ok() && req.count as usize == N_RING_BUFS {
                zero_copy = true;
                n_vfe_bufs = N_RING_BUFS;
            } else {
                let mut free_req = V4l2RequestBuffers {
                    count: 0,
                    kind: V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                    memory: V4L2_MEMORY_DMABUF,
                    ..Default::default()
                };
                let _ = ioctl_eintr(video_fd.as_raw_fd(), VIDIOC_REQBUFS, &mut free_req);
                let mut zero = 0u32;
                let _ = ioctl_eintr(video_fd.as_raw_fd(), VFE_SET_UV_OFFSET, &mut zero);
            }
        }
        if !zero_copy {
            let mut req = V4l2RequestBuffers {
                count: VFE_QUEUE_DEPTH as u32,
                kind: V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                memory: V4L2_MEMORY_DMABUF,
                ..Default::default()
            };
            ioctl_eintr(video_fd.as_raw_fd(), VIDIOC_REQBUFS, &mut req)?;
            n_vfe_bufs = req.count as usize;
            for _ in 0..n_vfe_bufs {
                vfe_bufs.push(DmaBuf::allocate(yuv_size as usize)?);
            }
        }

        let ev_scale = if route.driver { 150.0 } else { 150.0 * 354.0 / 340.0 };
        let exposure_time_max = (vts - 8) as i32;
        let ae = AutoExposure::new(route.cam_num, exposure_time_max, ev_scale);
        let init_exp = exposure_regs(ae.exposure_time, ae.gain_idx);
        let _ = write_sensor_regs(sensor_fd.as_raw_fd(), &init_exp);
        let fl_pix = route.focal_len / PIXEL_SIZE_MM / OUT_SCALE as f32;
        let ae_rect = get_exposure_rect(route.cam_num, fl_pix, OUT_WIDTH as usize, OUT_HEIGHT as usize);
        let frame_id = if route.cam_num == 0 { 1 } else { 0 };
        let readout_time_ns = if route.driver { 32_934_000 } else { 34_234_000 };

        eprintln!(
            "camd: cam {} opened ({}x{}, stride={}, uv_off={}, zero_copy={})",
            route.cam_num, OUT_WIDTH, OUT_HEIGHT, vipc_stride, vipc_uv_offset, zero_copy
        );

        Ok(Self {
            route,
            video_fd,
            sensor_fd,
            streaming: false,
            zero_copy,
            ring_bufs,
            vfe_bufs,
            n_vfe_bufs,
            next_queue_idx: 0,
            next_ring_idx: 0,
            stride,
            uv_offset,
            yuv_size,
            vipc_stride,
            vipc_uv_offset,
            vipc_yuv_size,
            readout_time_ns,
            ae,
            ae_rect,
            frame_id,
            publish: true,
            last_frame_ns: boottime_ns(),
            last_capture_eof: 0,
            last_capture_ts: 0,
        })
    }

    fn stream_info(&self) -> StreamInfo {
        StreamInfo {
            cam_num: self.route.cam_num as u32,
            n_bufs: self.ring_bufs.len() as u32,
            width: OUT_WIDTH,
            height: OUT_HEIGHT,
            stride: self.vipc_stride,
            uv_offset: self.vipc_uv_offset,
            yuv_size: self.vipc_yuv_size,
            mmap_len: self.ring_bufs[0].mmap_len as u32,
        }
    }

    fn queue_frame(&self, idx: usize) -> io::Result<()> {
        let mut plane = V4l2Plane::default();
        if self.zero_copy {
            plane.m_val = self.ring_bufs[idx].fd.as_raw_fd() as u32 as u64;
            plane.length = self.vipc_yuv_size;
        } else {
            plane.m_val = self.vfe_bufs[idx].fd.as_raw_fd() as u32 as u64;
            plane.length = self.yuv_size;
        }
        let mut buf = V4l2Buffer::default();
        buf.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        buf.memory = V4L2_MEMORY_DMABUF;
        buf.index = idx as u32;
        buf.length = 1;
        buf.m_planes = &mut plane;
        ioctl_eintr(self.video_fd.as_raw_fd(), VIDIOC_QBUF, &mut buf)
    }

    fn queue_all(&mut self) -> io::Result<()> {
        let count = if self.zero_copy {
            VFE_QUEUE_DEPTH.min(self.n_vfe_bufs)
        } else {
            self.n_vfe_bufs
        };
        for i in 0..count {
            self.queue_frame(i)?;
        }
        self.next_queue_idx = count % self.n_vfe_bufs;
        Ok(())
    }

    fn queue_next(&mut self, dequeued: usize) {
        if self.zero_copy {
            let _ = self.queue_frame(self.next_queue_idx);
            self.next_queue_idx = (self.next_queue_idx + 1) % self.n_vfe_bufs;
        } else {
            let _ = self.queue_frame(dequeued);
        }
    }

    fn apply_vfe_tuning(&self) -> io::Result<()> {
        let regs = build_vfe_regs(self.route.vignetting, OUT_WIDTH, OUT_HEIGHT);
        for chunk in regs.chunks(1024) {
            let mut cmd = VfeWriteRegsCmd {
                regs: chunk.as_ptr() as u64,
                count: chunk.len() as u32,
                pad: 0,
            };
            ioctl_eintr(self.video_fd.as_raw_fd(), VFE_WRITE_REGS, &mut cmd)?;
        }
        ioctl_eintr_noarg(self.video_fd.as_raw_fd(), VFE_REG_UPDATE)?;

        let gamma = build_gamma_lut();
        let luts: [(u8, &[u32]); 6] = [
            (9, &LINEARIZATION_LUT),
            (14, &VIGNETTING_LUT),
            (15, &VIGNETTING_LUT),
            (26, &gamma),
            (28, &gamma),
            (30, &gamma),
        ];
        for (bank, vals) in luts {
            let mut cmd = VfeDmiCmd {
                dmi_cfg_offset: 0xc24,
                ram_select: bank,
                pad: [0; 3],
                count: vals.len() as u32,
                _pad2: 0,
                data: vals.as_ptr() as u64,
            };
            ioctl_eintr(self.video_fd.as_raw_fd(), VFE_WRITE_DMI, &mut cmd)?;
        }
        ioctl_eintr_noarg(self.video_fd.as_raw_fd(), VFE_REG_UPDATE)
    }

    fn stream_on(&mut self) -> io::Result<()> {
        let mut kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        ioctl_eintr(self.video_fd.as_raw_fd(), VIDIOC_STREAMON, &mut kind)?;
        if let Err(e) = write_sensor_regs(self.sensor_fd.as_raw_fd(), START_REGS) {
            let _ = ioctl_eintr(self.video_fd.as_raw_fd(), VIDIOC_STREAMOFF, &mut kind);
            return Err(e);
        }
        if let Err(e) = self.apply_vfe_tuning() {
            let _ = write_sensor_regs(self.sensor_fd.as_raw_fd(), STOP_REGS);
            let _ = ioctl_eintr(self.video_fd.as_raw_fd(), VIDIOC_STREAMOFF, &mut kind);
            return Err(e);
        }
        self.streaming = true;
        Ok(())
    }

    fn stop_streaming(&mut self) {
        if self.streaming {
            let _ = write_sensor_regs(self.sensor_fd.as_raw_fd(), STOP_REGS);
            let mut kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
            let _ = ioctl_eintr(self.video_fd.as_raw_fd(), VIDIOC_STREAMOFF, &mut kind);
            self.streaming = false;
        }
    }

    fn dequeue_frame(&mut self) -> Result<(usize, u64), i32> {
        let mut plane = V4l2Plane::default();
        let mut buf = V4l2Buffer::default();
        buf.kind = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
        buf.memory = V4L2_MEMORY_DMABUF;
        buf.length = 1;
        buf.m_planes = &mut plane;
        let ret = unsafe { libc::ioctl(self.video_fd.as_raw_fd(), VIDIOC_DQBUF as _, &mut buf) };
        if ret != 0 {
            return Err(io::Error::last_os_error().raw_os_error().unwrap_or(libc::EIO));
        }
        let ts = (buf.tv_sec as u64) * 1_000_000_000 + (buf.tv_usec as u64) * 1_000;
        if self.last_capture_ts != 0 && (ts <= self.last_capture_ts || ts - self.last_capture_ts > 75_000_000) {
            eprintln!(
                "camd: cam {} capture gap {:.2} ms seq={}",
                self.route.cam_num,
                (ts as i64 - self.last_capture_ts as i64) as f64 / 1e6,
                buf.sequence
            );
        }
        self.last_capture_ts = ts;
        Ok((buf.index as usize, ts))
    }
}

impl Drop for ActiveCamera {
    fn drop(&mut self) {
        self.stop_streaming();
    }
}

struct Subscriber {
    stream: UnixStream,
    cam_mask: u32,
    sent_info: bool,
}

fn send_stream_info(sub: &mut Subscriber, cams: &[ActiveCamera]) -> io::Result<()> {
    let mut active_mask = 0u16;
    for cam in cams {
        let bit = 1u32 << cam.route.cam_num;
        if (sub.cam_mask & bit) == 0 {
            continue;
        }
        active_mask |= bit as u16;
        let info = cam.stream_info().to_bytes();
        let hdr = FrameHeader {
            len: info.len() as u32,
            opcode: OP_STREAM_INFO,
            flags: cam.route.cam_num as u16,
        }
        .to_bytes();
        let mut msg = [0u8; 40];
        msg[..8].copy_from_slice(&hdr);
        msg[8..40].copy_from_slice(&info);
        let fds: Vec<RawFd> = cam.ring_bufs.iter().map(|b| b.fd.as_raw_fd()).collect();
        let n = send_with_fds(sub.stream.as_raw_fd(), &msg, &fds)?;
        if n != msg.len() {
            return Err(io::Error::new(io::ErrorKind::WriteZero, "short SCM_RIGHTS send"));
        }
    }
    write_frame(&mut sub.stream, OP_READY, active_mask, &[])?;
    sub.sent_info = true;
    Ok(())
}

fn pin_cpu6() {
    unsafe {
        let mut set: libc::cpu_set_t = std::mem::zeroed();
        libc::CPU_SET(6, &mut set);
        let _ = libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
    }
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn camera_worker(
    subs: Arc<Mutex<Vec<Subscriber>>>,
    sub_count: Arc<AtomicUsize>,
    wake: Arc<(Mutex<()>, Condvar)>,
) {
    pin_cpu6();
    let frame_sync_enabled = std::env::var("CAMERAD_NO_FRAME_SYNC").is_err();

    while !STOP.load(Ordering::Relaxed) {
        if sub_count.load(Ordering::Relaxed) == 0 {
            let guard = wake.0.lock().unwrap();
            let _ = wake.1.wait_timeout(guard, Duration::from_millis(250));
            continue;
        }
        // Re-apply CPU 6 affinity on every stream start (CPU 6 may have been offline while idle).
        pin_cpu6();

        let media_fd = match open_dev("/dev/media0", libc::O_RDWR) {
            Ok(f) => f,
            Err(e) => {
                eprintln!("camd: failed to open /dev/media0: {e}");
                thread::sleep(Duration::from_millis(1000));
                continue;
            }
        };
        let entities = reset_media_graph(media_fd.as_raw_fd());
        drop(media_fd);

        let mut cams: Vec<ActiveCamera> = Vec::new();
        for route in &ROUTES {
            match ActiveCamera::open(route, &entities, frame_sync_enabled) {
                Ok(c) => cams.push(c),
                Err(e) => eprintln!("camd: cam {} disabled: {e}", route.cam_num),
            }
        }
        if cams.is_empty() {
            eprintln!("camd: no cameras available");
            subs.lock().unwrap().clear();
            sub_count.store(0, Ordering::Relaxed);
            thread::sleep(Duration::from_millis(1000));
            continue;
        }

        for cam in &mut cams {
            let _ = cam.queue_all();
        }
        // Start in reverse order (driver -> road -> wide) with 38 ms stagger matching camera_v0.cc
        let n_cams = cams.len();
        for idx in (0..n_cams).rev() {
            if let Err(e) = cams[idx].stream_on() {
                eprintln!("camd: cam {} stream_on failed: {e}", cams[idx].route.cam_num);
            }
            if idx > 0 {
                thread::sleep(Duration::from_millis(38));
            }
        }
        // Re-apply CPU 6 affinity after sensor startup in case powerd brought CPU 6 online
        // concurrently with camerad subscribing.
        pin_cpu6();
        cams.retain(|c| c.streaming);
        if cams.is_empty() {
            subs.lock().unwrap().clear();
            sub_count.store(0, Ordering::Relaxed);
            continue;
        }

        let road_pos = cams.iter().position(|c| c.route.cam_num == 1);
        let wide_pos = cams.iter().position(|c| c.route.cam_num == 0);
        let driver_pos = cams.iter().position(|c| c.route.cam_num == 2);
        let sync_on = road_pos.is_some() && wide_pos.is_some() && frame_sync_enabled;
        let mut sync = FrameSync::new(sync_on, driver_pos.is_some());
        if sync_on {
            if let Some(p) = road_pos {
                cams[p].publish = false;
            }
            if let Some(p) = wide_pos {
                cams[p].publish = false;
            }
            if let Some(p) = driver_pos {
                cams[p].publish = false;
            }
            eprintln!("camd: frame clock lock enabled");
        }
        let mut driver_held = 0i32;
        let mut pair_started = false;
        let mut pair_first_id = 0u32;

        let start_ns = boottime_ns();
        for cam in &mut cams {
            cam.last_frame_ns = start_ns;
        }

        let mut poll_fds: Vec<libc::pollfd> = cams
            .iter()
            .map(|c| libc::pollfd {
                fd: c.video_fd.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            })
            .collect();
        let mut deferred_regs: Vec<(Option<usize>, Vec<(u16, u16)>)> =
            (0..cams.len()).map(|_| (None, Vec::with_capacity(16))).collect();
        let mut ready_frames: Vec<(usize, usize, u64, u64, bool)> = Vec::with_capacity(cams.len());

        let mut need_restart = false;

        while !STOP.load(Ordering::Relaxed) && sub_count.load(Ordering::Relaxed) > 0 && !need_restart {
            // Announce ring FDs to any newly connected subscriber before polling
            {
                let mut guard = subs.lock().unwrap();
                guard.retain_mut(|sub| {
                    if !sub.sent_info {
                        send_stream_info(sub, &cams).is_ok()
                    } else {
                        true
                    }
                });
                sub_count.store(guard.len(), Ordering::Relaxed);
                if guard.is_empty() {
                    break;
                }
            }

            let ret = unsafe { libc::poll(poll_fds.as_mut_ptr(), poll_fds.len() as _, 200) };
            if ret < 0 {
                continue;
            }
            if ret == 0 {
                // Prune disconnected clients on idle timeout
                let mut guard = subs.lock().unwrap();
                guard.retain(|sub| {
                    let mut sp = libc::pollfd {
                        fd: sub.stream.as_raw_fd(),
                        events: libc::POLLHUP | libc::POLLERR,
                        revents: 0,
                    };
                    let r = unsafe { libc::poll(&mut sp, 1, 0) };
                    r == 0 && (sp.revents & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL)) == 0
                });
                sub_count.store(guard.len(), Ordering::Relaxed);
            }

            let poll_now = boottime_ns();
            let mut has_deferred = false;

            for pass in 0..2 {
                if pass == 1 {
                    if !has_deferred {
                        break;
                    }
                    let r = unsafe { libc::poll(poll_fds.as_mut_ptr(), poll_fds.len() as _, 0) };
                    if r <= 0 {
                        break;
                    }
                }
                ready_frames.clear();

                // Phase 1: dequeue, frame sync, cache sync, and zero-copy push to subscribers
                for i in 0..cams.len() {
                    if pass == 0 && poll_now.saturating_sub(cams[i].last_frame_ns) >= CAMERA_RECONNECT_TIMEOUT_NS {
                        eprintln!("camd: cam {} stalled 30s; restarting pipeline", cams[i].route.cam_num);
                        need_restart = true;
                        break;
                    }
                    if (poll_fds[i].revents & (libc::POLLIN | libc::POLLERR | libc::POLLHUP | libc::POLLNVAL)) == 0 {
                        continue;
                    }
                    let dq = if (poll_fds[i].revents & libc::POLLIN) != 0 {
                        cams[i].dequeue_frame()
                    } else {
                        Err(libc::EIO)
                    };
                    let (buf_idx, ts) = match dq {
                        Ok(v) => v,
                        Err(e) => {
                            if e != libc::EAGAIN && e != libc::ETIMEDOUT {
                                thread::sleep(Duration::from_millis(1));
                            }
                            continue;
                        }
                    };

                    let now_boot = boottime_ns();
                    cams[i].last_frame_ns = now_boot;
                    let sof_raw_ns = monotonic_raw_ns() as i64
                        - (now_boot as i64 - ts as i64)
                        - cams[i].readout_time_ns as i64;

                    let lock_idx = if Some(i) == road_pos {
                        Some(FrameSync::ROAD)
                    } else if Some(i) == wide_pos {
                        Some(FrameSync::WIDE)
                    } else {
                        None
                    };
                    let mut publish_after = false;
                    let regs_before = deferred_regs[i].1.len();

                    if let Some(lidx) = lock_idx {
                        if sync.enabled {
                            sync.on_frame(lidx, sof_raw_ns, &mut deferred_regs[i].1);
                            if deferred_regs[i].1.len() > regs_before {
                                deferred_regs[i].0 = Some(lidx);
                            }
                            if !pair_started && !sync.acquiring() {
                                let other_pos = if lidx == FrameSync::ROAD { wide_pos.unwrap() } else { road_pos.unwrap() };
                                let other_eof = cams[other_pos].last_capture_eof;
                                let other_delivered = (ts as i64 - other_eof as i64).abs() < PERIOD_NS / 2;
                                let mut pair_id = if other_delivered {
                                    cams[other_pos].frame_id
                                } else {
                                    cams[i].frame_id + 1
                                };
                                if let Some(dp) = driver_pos {
                                    if cams[dp].last_capture_eof != 0 {
                                        let lag = PERIOD_NS / 2 + cams[dp].readout_time_ns as i64 - cams[i].readout_time_ns as i64;
                                        let since_drv = ts as i64 - cams[dp].last_capture_eof as i64;
                                        pair_id = cams[dp].frame_id.wrapping_add(
                                            ((since_drv + lag) as f64 / PERIOD_NS as f64).round() as i32 as u32,
                                        );
                                    }
                                }
                                cams[i].frame_id = pair_id.wrapping_sub(1);
                                if other_delivered {
                                    cams[other_pos].frame_id = pair_id;
                                    publish_after = true;
                                } else {
                                    cams[other_pos].frame_id = pair_id.wrapping_sub(1);
                                    cams[road_pos.unwrap()].publish = true;
                                    cams[wide_pos.unwrap()].publish = true;
                                }
                                pair_started = true;
                                pair_first_id = pair_id + if publish_after { 1 } else { 0 };
                                eprintln!("camd: frame clock publishing road/wide from frame {pair_first_id}");
                            }
                        }
                    } else if Some(i) == driver_pos && sync.enabled {
                        let phase = sync.on_driver_frame(sof_raw_ns, &mut deferred_regs[i].1);
                        if deferred_regs[i].1.len() > regs_before {
                            deferred_regs[i].0 = Some(2);
                        }
                        if !cams[i].publish {
                            let ready = sync.driver.locked && pair_started && cams[i].frame_id + 1 >= pair_first_id;
                            driver_held += 1;
                            if ready || sync.driver.failed || driver_held >= 2 * FrameSync::ACQUIRE_TIMEOUT_FRAMES {
                                cams[i].publish = true;
                                if ready {
                                    eprintln!("camd: driver locked; publishing from frame {}", cams[i].frame_id + 1);
                                } else {
                                    eprintln!("camd: driver unlocked (phase {:.3} ms); publishing", phase as f64 / 1e6);
                                }
                            }
                        }
                    }

                    if sync.enabled && cams[i].publish && cams[i].last_capture_eof != 0 {
                        let periods = ((ts as i64 - cams[i].last_capture_eof as i64) as f64 / PERIOD_NS as f64).round() as i64;
                        if periods > 1 && periods < 100 {
                            cams[i].frame_id = cams[i].frame_id.wrapping_add((periods - 1) as u32);
                            eprintln!("camd: cam {} lost {} frame(s)", cams[i].route.cam_num, periods - 1);
                        }
                    }
                    cams[i].last_capture_eof = ts;
                    let was_published = cams[i].publish;
                    cams[i].frame_id = cams[i].frame_id.wrapping_add(1);
                    let fid = cams[i].frame_id;
                    let sof = ts.saturating_sub(cams[i].readout_time_ns);

                    if cams[i].zero_copy {
                        let _ = cams[i].ring_bufs[buf_idx].sync_from_device();
                        if was_published {
                            cams[i].ring_bufs[buf_idx].set_frame_id(fid as u64);
                            let ev = FrameEvent {
                                timestamp_sof: sof,
                                timestamp_eof: ts,
                                frame_id: fid,
                                cam_num: cams[i].route.cam_num as u32,
                                buf_idx: buf_idx as u32,
                                integ_lines: cams[i].ae.exposure_time as u32,
                                gain: cams[i].ae.total_gain(),
                                measured_grey: cams[i].ae.measured_grey_fraction,
                                target_grey: cams[i].ae.target_grey_fraction,
                                exposure_val_pct: cams[i].ae.exposure_val_percent(fid),
                                high_conv_gain: if cams[i].ae.dc_gain_enabled { 1 } else { 0 },
                                _pad: [0; 7],
                            };
                            let bytes = ev.to_bytes();
                            let cam_bit = 1u32 << cams[i].route.cam_num;
                            let mut guard = subs.lock().unwrap();
                            guard.retain_mut(|sub| {
                                if !sub.sent_info || (sub.cam_mask & cam_bit) == 0 {
                                    return true;
                                }
                                write_frame(&mut sub.stream, OP_FRAME, 0, &bytes).is_ok()
                            });
                            sub_count.store(guard.len(), Ordering::Relaxed);
                        }
                    } else {
                        let _ = cams[i].vfe_bufs[buf_idx].sync_from_device();
                    }

                    if publish_after {
                        if let Some(rp) = road_pos {
                            cams[rp].publish = true;
                        }
                        if let Some(wp) = wide_pos {
                            cams[wp].publish = true;
                        }
                    }
                    ready_frames.push((i, buf_idx, sof, ts, was_published));
                }

                if need_restart {
                    break;
                }

                // Phase 2: AE histogram, non-zero-copy fallback copy/push, and QBUF requeue
                for &(i, buf_idx, sof, ts, was_published) in &ready_frames {
                    let cam = &mut cams[i];
                    let nv12 = if cam.zero_copy {
                        cam.ring_bufs[buf_idx].as_slice()
                    } else {
                        cam.vfe_bufs[buf_idx].as_slice()
                    };
                    let y_skip = if cam.route.driver { 4 } else { 2 };
                    let grey = calculate_exposure_value_fast(nv12, cam.stride as usize, cam.ae_rect, 2, y_skip);
                    if cam.ae.update(grey, cam.frame_id) {
                        let regs = exposure_regs(cam.ae.exposure_time, cam.ae.gain_idx);
                        deferred_regs[i].1.extend_from_slice(&regs);
                    }
                    if was_published && !cam.zero_copy {
                        let ridx = cam.next_ring_idx;
                        cam.next_ring_idx = (ridx + 1) % cam.ring_bufs.len();
                        unsafe {
                            let dst = cam.ring_bufs[ridx].addr;
                            let src = cam.vfe_bufs[buf_idx].addr;
                            if cam.stride == cam.vipc_stride {
                                std::ptr::copy_nonoverlapping(src, dst, (cam.stride * OUT_HEIGHT) as usize);
                                std::ptr::copy_nonoverlapping(
                                    src.add(cam.uv_offset as usize),
                                    dst.add(cam.vipc_uv_offset as usize),
                                    (cam.stride * OUT_HEIGHT / 2) as usize,
                                );
                            } else {
                                for y in 0..OUT_HEIGHT {
                                    std::ptr::copy_nonoverlapping(
                                        src.add((y * cam.stride) as usize),
                                        dst.add((y * cam.vipc_stride) as usize),
                                        OUT_WIDTH as usize,
                                    );
                                }
                                for y in 0..(OUT_HEIGHT / 2) {
                                    std::ptr::copy_nonoverlapping(
                                        src.add((cam.uv_offset + y * cam.stride) as usize),
                                        dst.add((cam.vipc_uv_offset + y * cam.vipc_stride) as usize),
                                        OUT_WIDTH as usize,
                                    );
                                }
                            }
                        }
                        let _ = cam.ring_bufs[ridx].sync_to_device();
                        cam.ring_bufs[ridx].set_frame_id(cam.frame_id as u64);
                        let ev = FrameEvent {
                            timestamp_sof: sof,
                            timestamp_eof: ts,
                            frame_id: cam.frame_id,
                            cam_num: cam.route.cam_num as u32,
                            buf_idx: ridx as u32,
                            integ_lines: cam.ae.exposure_time as u32,
                            gain: cam.ae.total_gain(),
                            measured_grey: cam.ae.measured_grey_fraction,
                            target_grey: cam.ae.target_grey_fraction,
                            exposure_val_pct: cam.ae.exposure_val_percent(cam.frame_id),
                            high_conv_gain: if cam.ae.dc_gain_enabled { 1 } else { 0 },
                            _pad: [0; 7],
                        };
                        let bytes = ev.to_bytes();
                        let cam_bit = 1u32 << cam.route.cam_num;
                        let mut guard = subs.lock().unwrap();
                        guard.retain_mut(|sub| {
                            if !sub.sent_info || (sub.cam_mask & cam_bit) == 0 {
                                return true;
                            }
                            write_frame(&mut sub.stream, OP_FRAME, 0, &bytes).is_ok()
                        });
                        sub_count.store(guard.len(), Ordering::Relaxed);
                    }
                    cam.queue_next(buf_idx);
                    has_deferred |= !deferred_regs[i].1.is_empty();
                }
            }

            // Phase 3: flush deferred VTS + exposure sensor writes after frame delivery
            if has_deferred {
                for (i, (lock_tag, regs)) in deferred_regs.iter_mut().enumerate() {
                    if regs.is_empty() {
                        continue;
                    }
                    if write_sensor_regs(cams[i].sensor_fd.as_raw_fd(), regs).is_err() {
                        if let Some(tag) = *lock_tag {
                            match tag {
                                0 => sync.cam[0].fail("VTS"),
                                1 => sync.cam[1].fail("VTS"),
                                2 => sync.driver.fail("VTS"),
                                _ => {}
                            }
                        }
                    }
                    regs.clear();
                    *lock_tag = None;
                }
            }
        }

        // Clean stop: drop all ActiveCameras (sends 0x0100=0, STREAMOFF, closes FDs, frees DMA-BUFs)
        drop(cams);
        if need_restart {
            // Disconnect subscribers so they cleanly re-subscribe to the rebuilt ring
            subs.lock().unwrap().clear();
            sub_count.store(0, Ordering::Relaxed);
            thread::sleep(Duration::from_millis(200));
        }
        eprintln!("camd: streaming stopped");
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

    let subs: Arc<Mutex<Vec<Subscriber>>> = Arc::new(Mutex::new(Vec::new()));
    let sub_count = Arc::new(AtomicUsize::new(0));
    let wake = Arc::new((Mutex::new(()), Condvar::new()));

    let listener = bind_unix_listener(&socket_path, 0o660, Some("video"))?;
    listener.set_nonblocking(true)?;

    let w_subs = Arc::clone(&subs);
    let w_cnt = Arc::clone(&sub_count);
    let w_wake = Arc::clone(&wake);
    let worker = thread::spawn(move || camera_worker(w_subs, w_cnt, w_wake));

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
                    thread::spawn(move || {
                        let mut req = Vec::with_capacity(16);
                        if let Ok(Some(hdr)) = read_frame(&mut stream, &mut req) {
                            if hdr.opcode == OP_SUBSCRIBE {
                                let cam_mask = if req.len() >= 4 {
                                    u32::from_le_bytes([req[0], req[1], req[2], req[3]])
                                } else {
                                    0b111
                                };
                                let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
                                let mut guard = s_subs.lock().unwrap();
                                guard.push(Subscriber {
                                    stream,
                                    cam_mask,
                                    sent_info: false,
                                });
                                s_cnt.store(guard.len(), Ordering::Relaxed);
                                drop(guard);
                                s_wake.1.notify_all();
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
