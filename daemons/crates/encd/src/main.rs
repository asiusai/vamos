//! `encd`: VamOS isolated Qualcomm Venus hardware video encoder daemon.
//!
//! Runs separately from `camd` so Venus firmware faults restart only encoding without disrupting
//! live camera capture. Each client connection to `/run/vamos/encd.sock` owns one Venus M2M
//! encoder instance with sticky DMA-BUF slot import (zero per-frame SMMU remapping).

mod venus;

use std::fs;
use std::io::{self, BufReader};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

use vamos_ipc::socket::{bind_unix_listener, recv_with_fds, send_with_fds};
use vamos_ipc::{read_frame, write_frame, FrameHeader, FRAME_HEADER_LEN};
use venus::{EncFrameMeta, EncOpenReply, EncOpenReq, VenusSession};

const DEFAULT_SOCKET: &str = "/run/vamos/encd.sock";

pub const OP_OPEN_SESSION: u16 = 0x0001;
pub const OP_REGISTER_BUFS: u16 = 0x0002;
pub const OP_ENCODE_FRAME: u16 = 0x0003;
pub const OP_SET_BITRATE: u16 = 0x0004;
pub const OP_FORCE_KEYFRAME: u16 = 0x0005;
pub const OP_FLUSH: u16 = 0x0006;
pub const OP_FLUSH_DONE: u16 = 0x0011;
pub const OP_ERROR: u16 = 0x00ff;

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn handle_client(stream: UnixStream) {
    let writer = match stream.try_clone() {
        Ok(w) => Arc::new(Mutex::new(w)),
        Err(_) => return,
    };
    let reader = stream;
    let mut fast_reader: Option<BufReader<UnixStream>> = None;
    let mut session: Option<VenusSession> = None;
    let mut payload = Vec::with_capacity(256);

    while !STOP.load(Ordering::Relaxed) {
        let (hdr, fds) = if let Some(ref mut br) = fast_reader {
            // Fast path after OP_REGISTER_BUFS: 1 buffered read() syscall per frame, zero SCM_RIGHTS.
            match read_frame(br, &mut payload) {
                Ok(Some(h)) => (h, Vec::new()),
                _ => break,
            }
        } else {
            let mut hdr_buf = [0u8; FRAME_HEADER_LEN];
            let (n, mut fds) = match recv_with_fds(reader.as_raw_fd(), &mut hdr_buf, 32) {
                Ok((0, _)) => break,
                Ok(v) => v,
                Err(_) => break,
            };
            if n < FRAME_HEADER_LEN {
                let mut got = n;
                let mut ok = true;
                while got < FRAME_HEADER_LEN {
                    match recv_with_fds(reader.as_raw_fd(), &mut hdr_buf[got..], 32) {
                        Ok((0, _)) => {
                            ok = false;
                            break;
                        }
                        Ok((m, more)) => {
                            got += m;
                            fds.extend(more);
                        }
                        Err(_) => {
                            ok = false;
                            break;
                        }
                    }
                }
                if !ok {
                    break;
                }
            }
            let Ok(hdr) = FrameHeader::from_bytes(hdr_buf) else {
                break;
            };
            let plen = hdr.len as usize;
            payload.resize(plen, 0);
            if plen > 0 {
                let mut got = 0;
                let mut ok = true;
                while got < plen {
                    match recv_with_fds(reader.as_raw_fd(), &mut payload[got..], 32) {
                        Ok((0, _)) => {
                            ok = false;
                            break;
                        }
                        Ok((m, more)) => {
                            got += m;
                            fds.extend(more);
                        }
                        Err(_) => {
                            ok = false;
                            break;
                        }
                    }
                }
                if !ok {
                    break;
                }
            }
            (hdr, fds)
        };

        match hdr.opcode {
            OP_OPEN_SESSION => {
                if payload.len() != std::mem::size_of::<EncOpenReq>() {
                    let _ = write_frame(&mut *writer.lock().unwrap(), OP_ERROR, 0, b"bad req");
                    break;
                }
                let req: EncOpenReq = unsafe { std::ptr::read_unaligned(payload.as_ptr() as *const EncOpenReq) };
                match VenusSession::open(req, Arc::clone(&writer)) {
                    Ok((s, ring_fd)) => {
                        let reply = EncOpenReply {
                            input_stride: s.input_stride,
                            input_uv_offset: s.input_uv_offset,
                            input_size: s.input_size,
                            ring_size: s.ring_size,
                            direct_import: if s.direct_import { 1 } else { 0 },
                            _pad: [0; 3],
                        };
                        session = Some(s);
                        let rep_bytes = reply.to_bytes();
                        let fhdr = FrameHeader {
                            len: rep_bytes.len() as u32,
                            opcode: OP_OPEN_SESSION,
                            flags: 0,
                        }
                        .to_bytes();
                        let mut msg = [0u8; 28];
                        msg[..8].copy_from_slice(&fhdr);
                        msg[8..28].copy_from_slice(&rep_bytes);
                        let w = writer.lock().unwrap();
                        if send_with_fds(w.as_raw_fd(), &msg, &[ring_fd.as_raw_fd()]).is_err() {
                            break;
                        }
                    }
                    Err(e) => {
                        let msg = format!("{e}");
                        let _ = write_frame(&mut *writer.lock().unwrap(), OP_ERROR, 0, msg.as_bytes());
                        break;
                    }
                }
            }
            OP_REGISTER_BUFS => {
                let Some(ref mut s) = session else {
                    break;
                };
                match s.register_bufs(fds) {
                    Ok(()) => {
                        if let Ok(cloned) = reader.try_clone() {
                            fast_reader = Some(BufReader::with_capacity(512, cloned));
                        }
                        if write_frame(&mut *writer.lock().unwrap(), OP_REGISTER_BUFS, 0, &[]).is_err() {
                            break;
                        }
                    }
                    Err(e) => {
                        let msg = format!("{e}");
                        let _ = write_frame(&mut *writer.lock().unwrap(), OP_ERROR, 0, msg.as_bytes());
                        break;
                    }
                }
            }
            OP_ENCODE_FRAME => {
                let Some(ref mut s) = session else {
                    break;
                };
                if payload.len() >= std::mem::size_of::<EncFrameMeta>() {
                    let meta: EncFrameMeta =
                        unsafe { std::ptr::read_unaligned(payload.as_ptr() as *const EncFrameMeta) };
                    let _ = s.encode_frame(meta);
                }
            }
            OP_SET_BITRATE => {
                if let Some(ref mut s) = session {
                    if payload.len() >= 4 {
                        let br = i32::from_le_bytes([payload[0], payload[1], payload[2], payload[3]]);
                        s.set_bitrate(br);
                    }
                }
            }
            OP_FORCE_KEYFRAME => {
                if let Some(ref s) = session {
                    s.request_keyframe();
                }
            }
            OP_FLUSH => {
                if let Some(ref s) = session {
                    let force_kf = payload.first().copied().unwrap_or(0) != 0;
                    s.flush(force_kf);
                    if write_frame(&mut *writer.lock().unwrap(), OP_FLUSH_DONE, 0, &[]).is_err() {
                        break;
                    }
                }
            }
            _ => {
                // Keep unused read_frame referenced in module only if needed
                let _ = read_frame::<&[u8]>;
            }
        }
    }
    drop(session);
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

    let listener = bind_unix_listener(&socket_path, 0o660, Some("video"))?;
    listener.set_nonblocking(true)?;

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
                    thread::spawn(move || handle_client(stream));
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    let _ = fs::remove_file(&socket_path);
    Ok(())
}
