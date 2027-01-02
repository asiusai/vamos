//! Shared low-overhead Unix IPC, monotonic clocks, socket permissions, and Linux ioctl helpers
//! for VamOS native hardware daemons.

pub mod clock;
pub mod gpio;
pub mod socket;
pub mod v4l2;

use std::io;

/// Shared protocol framing for binary VamOS hardware sockets.
/// Wire format (little-endian):
///   u32 payload_len (max MAX_FRAME_BYTES)
///   u16 opcode
///   u16 flags
///   [u8; payload_len]
pub const FRAME_HEADER_LEN: usize = 8;
pub const MAX_FRAME_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameHeader {
    pub len: u32,
    pub opcode: u16,
    pub flags: u16,
}

impl FrameHeader {
    pub fn to_bytes(self) -> [u8; FRAME_HEADER_LEN] {
        let mut out = [0u8; FRAME_HEADER_LEN];
        out[0..4].copy_from_slice(&self.len.to_le_bytes());
        out[4..6].copy_from_slice(&self.opcode.to_le_bytes());
        out[6..8].copy_from_slice(&self.flags.to_le_bytes());
        out
    }

    pub fn from_bytes(buf: [u8; FRAME_HEADER_LEN]) -> io::Result<Self> {
        Self::from_bytes_limit(buf, MAX_FRAME_BYTES)
    }

    pub fn from_bytes_limit(buf: [u8; FRAME_HEADER_LEN], max_bytes: usize) -> io::Result<Self> {
        let len = u32::from_le_bytes([buf[0], buf[1], buf[2], buf[3]]);
        if len as usize > max_bytes {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("frame too large: {len} bytes (max {max_bytes})"),
            ));
        }
        let opcode = u16::from_le_bytes([buf[4], buf[5]]);
        let flags = u16::from_le_bytes([buf[6], buf[7]]);
        Ok(Self { len, opcode, flags })
    }
}

/// Read an exact binary frame into `payload` (reusing allocation).
/// Returns `Ok(None)` on clean EOF before the header starts.
pub fn read_frame<R: io::Read>(
    reader: &mut R,
    payload: &mut Vec<u8>,
) -> io::Result<Option<FrameHeader>> {
    read_frame_limit(reader, payload, MAX_FRAME_BYTES)
}

pub fn read_frame_limit<R: io::Read>(
    reader: &mut R,
    payload: &mut Vec<u8>,
    max_bytes: usize,
) -> io::Result<Option<FrameHeader>> {
    let mut hdr_buf = [0u8; FRAME_HEADER_LEN];
    let mut read_total = 0;
    while read_total < FRAME_HEADER_LEN {
        match reader.read(&mut hdr_buf[read_total..]) {
            Ok(0) if read_total == 0 => return Ok(None),
            Ok(0) => {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "truncated frame header",
                ))
            }
            Ok(n) => read_total += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    let hdr = FrameHeader::from_bytes_limit(hdr_buf, max_bytes)?;
    let len = hdr.len as usize;
    payload.resize(len, 0);
    if len > 0 {
        reader.read_exact(payload)?;
    }
    Ok(Some(hdr))
}

/// Write a binary frame in as few syscalls as possible (coalesced for small payloads).
pub fn write_frame<W: io::Write>(
    writer: &mut W,
    opcode: u16,
    flags: u16,
    payload: &[u8],
) -> io::Result<()> {
    write_frame_limit(writer, opcode, flags, payload, MAX_FRAME_BYTES)
}

pub fn write_frame_limit<W: io::Write>(
    writer: &mut W,
    opcode: u16,
    flags: u16,
    payload: &[u8],
    max_bytes: usize,
) -> io::Result<()> {
    if payload.len() > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("frame too large: {} bytes (max {max_bytes})", payload.len()),
        ));
    }
    let hdr = FrameHeader {
        len: payload.len() as u32,
        opcode,
        flags,
    }
    .to_bytes();

    if payload.len() <= 4096 {
        let mut stack = [0u8; FRAME_HEADER_LEN + 4096];
        stack[..FRAME_HEADER_LEN].copy_from_slice(&hdr);
        stack[FRAME_HEADER_LEN..FRAME_HEADER_LEN + payload.len()].copy_from_slice(payload);
        writer.write_all(&stack[..FRAME_HEADER_LEN + payload.len()])
    } else {
        writer.write_all(&hdr)?;
        writer.write_all(payload)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn frame_roundtrip() {
        let mut wire = Vec::new();
        write_frame(&mut wire, 0x1234, 0x0001, b"hello").unwrap();
        write_frame(&mut wire, 0x0002, 0, b"").unwrap();

        let mut cur = Cursor::new(wire);
        let mut buf = Vec::new();
        let h1 = read_frame(&mut cur, &mut buf).unwrap().unwrap();
        assert_eq!(h1.opcode, 0x1234);
        assert_eq!(h1.flags, 0x0001);
        assert_eq!(buf, b"hello");

        let h2 = read_frame(&mut cur, &mut buf).unwrap().unwrap();
        assert_eq!(h2.opcode, 0x0002);
        assert!(buf.is_empty());

        assert!(read_frame(&mut cur, &mut buf).unwrap().is_none());
    }

    #[test]
    fn rejects_oversized_header() {
        let bad = (MAX_FRAME_BYTES as u32 + 1).to_le_bytes();
        let mut hdr = [0u8; 8];
        hdr[..4].copy_from_slice(&bad);
        assert!(FrameHeader::from_bytes(hdr).is_err());
    }
}
