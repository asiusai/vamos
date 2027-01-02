//! Zero-allocation Linux `/dev/spidev0.0` transport implementing Panda's SPI protocol
//! (identical wire format and retry semantics to `openpilot/selfdrive/pandad/spi.cc`).

use std::ffi::CString;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;

pub const SPI_DEVICE: &str = "/dev/spidev0.0";
pub const SPI_SPEED_HZ: u32 = 50_000_000;
pub const SPI_ROM_SPEED_HZ: u32 = 1_000_000;
pub const SPI_BUF_SIZE: usize = 4096;
pub const SPI_CRC_SIZE: usize = 4;
pub const SPI_XFER_SIZE: usize = SPI_BUF_SIZE - 0x40;
pub const SPI_FIRST_READ_SIZE: usize = 1024 - SPI_RESP_HDR_LEN - SPI_CRC_SIZE;

pub const SPI_SLAVE_READY: u8 = 0x3C;
pub const SPI_ACK: u8 = 0xC3;
pub const SPI_NACK: u8 = 0x5A;
pub const SPI_POLL: u8 = 0xFF;

pub const SPI_REQ_HDR_LEN: usize = 9;
pub const SPI_RESP_HDR_LEN: usize = 7;

pub const ERR_IO: i32 = -1;
pub const ERR_NACK: i32 = -2;
pub const ERR_ACK_TIMEOUT: i32 = -3;
pub const ERR_SILENT: i32 = -4;

const SPI_MIN_TIMEOUT_MS: u32 = 100;
const SPI_SILENT_TIMEOUT_MS: f64 = 1000.0;

// Linux <linux/spi/spidev.h> ioctl constants (same on aarch64 and x86_64)
const SPI_IOC_WR_MODE: libc::c_ulong = 0x40016B01;
const SPI_IOC_WR_BITS_PER_WORD: libc::c_ulong = 0x40016B03;
const SPI_IOC_WR_MAX_SPEED_HZ: libc::c_ulong = 0x40046B04;
const SPI_IOC_MESSAGE_1: libc::c_ulong = 0x40206B00;

#[repr(C)]
#[derive(Default)]
struct SpiIocTransfer {
    tx_buf: u64,
    rx_buf: u64,
    len: u32,
    speed_hz: u32,
    delay_usecs: u16,
    bits_per_word: u8,
    cs_change: u8,
    tx_nbits: u8,
    rx_nbits: u8,
    word_delay_usecs: u8,
    pad: u8,
}

const _: () = assert!(std::mem::size_of::<SpiIocTransfer>() == 32);

/// Precomputed IEEE CRC-32 lookup table (matches zlib crc32 / spi.cc).
const CRC32_TABLE: [u32; 256] = {
    let mut table = [0u32; 256];
    let mut i = 0;
    while i < 256 {
        let mut c = i as u32;
        let mut j = 0;
        while j < 8 {
            if (c & 1) != 0 {
                c = 0xEDB88320 ^ (c >> 1);
            } else {
                c >>= 1;
            }
            j += 1;
        }
        table[i] = c;
        i += 1;
    }
    table
};

pub fn crc32(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in data {
        crc = CRC32_TABLE[((crc ^ (b as u32)) & 0xFF) as usize] ^ (crc >> 8);
    }
    crc ^ 0xFFFF_FFFF
}

/// Fast xorshift32 PRNG seeded from monotonic clock + pid for unique SPI request IDs.
struct FastRng(u32);

impl FastRng {
    fn new() -> Self {
        let t = vamos_ipc::clock::monotonic_ns();
        let pid = std::process::id();
        let seed = ((t as u32) ^ ((t >> 32) as u32) ^ pid.wrapping_mul(0x9E37_79B9)) | 1;
        Self(seed)
    }

    fn next_u32(&mut self) -> u32 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        self.0 = x;
        x
    }
}

pub struct PandaSpi {
    fd: OwnedFd,
    tx_buf: [u8; SPI_BUF_SIZE],
    rx_buf: [u8; SPI_BUF_SIZE],
    poll_buf: [u8; SPI_BUF_SIZE],
    rng: FastRng,
}

impl PandaSpi {
    pub fn open(device: &str, speed_hz: u32) -> io::Result<Self> {
        let cpath = CString::new(device)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid spi path"))?;
        let fd = unsafe { libc::open(cpath.as_ptr(), libc::O_RDWR | libc::O_CLOEXEC) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let owned = unsafe { OwnedFd::from_raw_fd(fd) };

        let mode: u8 = 0; // SPI_MODE_0
        let bits: u8 = 8;
        let speed: u32 = speed_hz;
        unsafe {
            if libc::ioctl(owned.as_raw_fd(), SPI_IOC_WR_MODE as _, &mode) < 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::ioctl(owned.as_raw_fd(), SPI_IOC_WR_MAX_SPEED_HZ as _, &speed) < 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::ioctl(owned.as_raw_fd(), SPI_IOC_WR_BITS_PER_WORD as _, &bits) < 0 {
                return Err(io::Error::last_os_error());
            }
        }

        Ok(Self {
            fd: owned,
            tx_buf: [0u8; SPI_BUF_SIZE],
            rx_buf: [0u8; SPI_BUF_SIZE],
            poll_buf: [SPI_POLL; SPI_BUF_SIZE],
            rng: FastRng::new(),
        })
    }

    pub fn raw_xfer(&mut self, tx: &[u8], rx: &mut [u8], speed_hz: u32) -> io::Result<()> {
        debug_assert_eq!(tx.len(), rx.len());
        let xfer = SpiIocTransfer {
            tx_buf: tx.as_ptr() as u64,
            rx_buf: rx.as_mut_ptr() as u64,
            len: tx.len() as u32,
            speed_hz,
            bits_per_word: 8,
            ..Default::default()
        };
        let ret = loop {
            let r = unsafe {
                libc::ioctl(
                    self.fd.as_raw_fd(),
                    SPI_IOC_MESSAGE_1 as _,
                    &xfer as *const SpiIocTransfer,
                )
            };
            if r >= 0 {
                break r;
            }
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::Interrupted {
                return Err(err);
            }
        };
        if ret as usize != tx.len() {
            return Err(io::Error::new(io::ErrorKind::Other, "short SPI transfer"));
        }
        Ok(())
    }

    fn ll_xfer_tx(&mut self, len: usize) -> i32 {
        let xfer = SpiIocTransfer {
            tx_buf: self.tx_buf.as_ptr() as u64,
            rx_buf: self.rx_buf.as_mut_ptr() as u64,
            len: len as u32,
            speed_hz: SPI_SPEED_HZ,
            bits_per_word: 8,
            ..Default::default()
        };
        loop {
            let r = unsafe {
                libc::ioctl(
                    self.fd.as_raw_fd(),
                    SPI_IOC_MESSAGE_1 as _,
                    &xfer as *const SpiIocTransfer,
                )
            };
            if r >= 0 {
                return r;
            }
            if io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
                return ERR_IO;
            }
        }
    }

    fn ll_xfer_poll(&mut self, len: usize) -> i32 {
        let xfer = SpiIocTransfer {
            tx_buf: self.poll_buf.as_ptr() as u64,
            rx_buf: self.rx_buf.as_mut_ptr() as u64,
            len: len as u32,
            speed_hz: SPI_SPEED_HZ,
            bits_per_word: 8,
            ..Default::default()
        };
        loop {
            let r = unsafe {
                libc::ioctl(
                    self.fd.as_raw_fd(),
                    SPI_IOC_MESSAGE_1 as _,
                    &xfer as *const SpiIocTransfer,
                )
            };
            if r >= 0 {
                return r;
            }
            if io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
                return ERR_IO;
            }
        }
    }

    /// Single request/response exchange with CRC-32 validation (matching `spi.cc`).
    /// `mcud` exclusively owns `/dev/spidev0.0` behind `SharedPanda`'s mutex, so no
    /// per-transfer `flock()` syscall is needed.
    pub fn transfer_once(
        &mut self,
        endpoint: u8,
        id: u32,
        tx_data: &[u8],
        rx_out: Option<&mut [u8]>,
        max_rx_len: usize,
        deadline_ms: f64,
        expect_disconnect: bool,
    ) -> i32 {
        let rx_len = SPI_RESP_HDR_LEN + max_rx_len + SPI_CRC_SIZE;
        let req_len = SPI_REQ_HDR_LEN + tx_data.len();
        if req_len + SPI_CRC_SIZE > SPI_BUF_SIZE || rx_len > SPI_BUF_SIZE {
            return ERR_IO;
        }

        // Build packet once in tx_buf
        self.tx_buf[0] = endpoint;
        self.tx_buf[1..5].copy_from_slice(&id.to_le_bytes());
        self.tx_buf[5..7].copy_from_slice(&(tx_data.len() as u16).to_le_bytes());
        self.tx_buf[7..9].copy_from_slice(&(rx_len as u16).to_le_bytes());
        if !tx_data.is_empty() {
            self.tx_buf[SPI_REQ_HDR_LEN..req_len].copy_from_slice(tx_data);
        }
        let req_crc = crc32(&self.tx_buf[..req_len]);
        self.tx_buf[req_len..req_len + SPI_CRC_SIZE].copy_from_slice(&req_crc.to_le_bytes());

        self.transfer_once_locked(
            id,
            req_len + SPI_CRC_SIZE,
            rx_out,
            max_rx_len,
            rx_len,
            deadline_ms,
            expect_disconnect,
        )
    }

    fn transfer_once_locked(
        &mut self,
        id: u32,
        total_tx_len: usize,
        mut rx_out: Option<&mut [u8]>,
        max_rx_len: usize,
        rx_len: usize,
        deadline_ms: f64,
        expect_disconnect: bool,
    ) -> i32 {
        let mut alive = monotonic_ms();
        loop {
            if self.ll_xfer_tx(total_tx_len) >= 0 && self.rx_buf[0] == SPI_SLAVE_READY {
                if expect_disconnect {
                    return 0;
                }
                alive = monotonic_ms();
                loop {
                    if self.ll_xfer_poll(rx_len) < 0 {
                        break;
                    }
                    if self.rx_buf[0] == SPI_SLAVE_READY {
                        alive = monotonic_ms();
                        break;
                    }
                    let status = self.rx_buf[0];
                    let resp_id = u32::from_le_bytes([
                        self.rx_buf[1],
                        self.rx_buf[2],
                        self.rx_buf[3],
                        self.rx_buf[4],
                    ]);
                    let resp_len = u16::from_le_bytes([self.rx_buf[5], self.rx_buf[6]]) as usize;
                    let end = SPI_RESP_HDR_LEN + resp_len;
                    if (status == SPI_ACK || status == SPI_NACK)
                        && resp_len <= max_rx_len
                        && end + SPI_CRC_SIZE <= SPI_BUF_SIZE
                    {
                        let wire_crc = u32::from_le_bytes([
                            self.rx_buf[end],
                            self.rx_buf[end + 1],
                            self.rx_buf[end + 2],
                            self.rx_buf[end + 3],
                        ]);
                        if wire_crc == crc32(&self.rx_buf[..end]) {
                            if resp_id == id {
                                if status == SPI_NACK {
                                    return ERR_NACK;
                                }
                                if let Some(dst) = rx_out.as_deref_mut() {
                                    dst[..resp_len]
                                        .copy_from_slice(&self.rx_buf[SPI_RESP_HDR_LEN..end]);
                                }
                                return resp_len as i32;
                            }
                            alive = monotonic_ms();
                            break;
                        }
                    }
                    let now = monotonic_ms();
                    if now >= deadline_ms.min(alive + SPI_SILENT_TIMEOUT_MS) {
                        break;
                    }
                }
            }

            let now = monotonic_ms();
            if now > deadline_ms {
                return ERR_ACK_TIMEOUT;
            }
            if now > alive + SPI_SILENT_TIMEOUT_MS {
                return ERR_SILENT;
            }
        }
    }

    pub fn transfer_retry(
        &mut self,
        endpoint: u8,
        tx_data: &[u8],
        mut rx_out: Option<&mut [u8]>,
        max_rx_len: usize,
        timeout_ms: u32,
        expect_disconnect: bool,
    ) -> i32 {
        let deadline = if timeout_ms == 0 {
            f64::INFINITY
        } else {
            monotonic_ms() + (timeout_ms.max(SPI_MIN_TIMEOUT_MS) as f64)
        };

        let mut id = self.rng.next_u32();
        let mut nack_count: u32 = 0;
        loop {
            let ret = self.transfer_once(
                endpoint,
                id,
                tx_data,
                rx_out.as_deref_mut(),
                max_rx_len,
                deadline,
                expect_disconnect,
            );
            if ret >= 0 {
                return ret;
            }
            if ret == ERR_NACK {
                id = self.rng.next_u32();
                nack_count = nack_count.saturating_add(1);
                if nack_count > 3 {
                    let us = (nack_count.min(200) * 10).clamp(200, 2000) as u64;
                    std::thread::sleep(Duration::from_micros(us));
                }
            } else if ret == ERR_SILENT {
                std::thread::sleep(Duration::from_millis(10));
                if monotonic_ms() > deadline {
                    return ret;
                }
            } else if monotonic_ms() > deadline {
                return ret;
            }
            std::thread::yield_now();
        }
    }

    pub fn control_write(&mut self, request: u8, p1: u16, p2: u16, timeout_ms: u32) -> i32 {
        let mut pkt = [0u8; 7];
        pkt[0] = request;
        pkt[1..3].copy_from_slice(&p1.to_le_bytes());
        pkt[3..5].copy_from_slice(&p2.to_le_bytes());
        pkt[5..7].copy_from_slice(&0u16.to_le_bytes());
        self.transfer_retry(0, &pkt, None, 0, timeout_ms, false)
    }

    pub fn control_write_disconnect(
        &mut self,
        request: u8,
        p1: u16,
        p2: u16,
        timeout_ms: u32,
    ) -> i32 {
        let mut pkt = [0u8; 7];
        pkt[0] = request;
        pkt[1..3].copy_from_slice(&p1.to_le_bytes());
        pkt[3..5].copy_from_slice(&p2.to_le_bytes());
        pkt[5..7].copy_from_slice(&0u16.to_le_bytes());
        self.transfer_retry(0, &pkt, None, 0, timeout_ms, true)
    }

    pub fn control_read(
        &mut self,
        request: u8,
        p1: u16,
        p2: u16,
        out: &mut [u8],
        timeout_ms: u32,
    ) -> i32 {
        let mut pkt = [0u8; 7];
        pkt[0] = request;
        pkt[1..3].copy_from_slice(&p1.to_le_bytes());
        pkt[3..5].copy_from_slice(&p2.to_le_bytes());
        pkt[5..7].copy_from_slice(&(out.len() as u16).to_le_bytes());
        let max_len = out.len();
        self.transfer_retry(0, &pkt, Some(out), max_len, timeout_ms, false)
    }

    pub fn bulk_write(&mut self, endpoint: u8, data: &[u8], timeout_ms: u32) -> i32 {
        let mut pos = 0;
        while pos < data.len() {
            let chunk_len = SPI_XFER_SIZE.min(data.len() - pos);
            let ret = self.transfer_retry(
                endpoint,
                &data[pos..pos + chunk_len],
                None,
                0,
                timeout_ms,
                false,
            );
            if ret < 0 {
                return ret;
            }
            pos += chunk_len;
        }
        data.len() as i32
    }

    pub fn bulk_read(&mut self, endpoint: u8, out: &mut [u8], timeout_ms: u32) -> i32 {
        let mut pos = 0;
        while pos < out.len() {
            let to_read = if pos == 0 {
                SPI_FIRST_READ_SIZE.min(out.len() - pos)
            } else {
                SPI_XFER_SIZE.min(out.len() - pos)
            };
            let ret = self.transfer_retry(
                endpoint,
                &[],
                Some(&mut out[pos..pos + to_read]),
                to_read,
                timeout_ms,
                false,
            );
            if ret < 0 {
                return ret;
            }
            let n = ret as usize;
            pos += n;
            if n < to_read {
                break;
            }
        }
        pos as i32
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crc32_matches_standard_vector() {
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
        assert_eq!(crc32(b""), 0x0000_0000);
    }
}
