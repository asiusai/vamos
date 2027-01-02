//! STM32H7 Panda reset, ROM bootloader recovery (AN4286), and bootstub SPI flashing.
//! Matches `vamos/userspace/root/usr/lib/vamos/hardware.py` and `panda/python/dfu.py`.

use std::fs;
use std::io;
use std::path::Path;
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::gpio::GpioOutput;

use crate::protocol::{
    EP_FLASH, EP_INFO, REQ_ENTER_BOOTLOADER, REQ_FW_SIG_1, REQ_FW_SIG_2, REQ_HEARTBEAT,
    REQ_RESET_ST,
};
use crate::spi::{PandaSpi, SPI_DEVICE, SPI_ROM_SPEED_HZ, SPI_SPEED_HZ};

const PANDA_BOOT_GPIO: u32 = 28;
const PANDA_RESET_GPIO: u32 = 31;

pub const PANDA_PID_APP: u8 = 0xCC;
pub const PANDA_PID_BOOTSTUB: u8 = 0xEE;

const PANDA_FLASH_MAGIC: [u8; 4] = [0xDE, 0xAD, 0xD0, 0x0D];
const PANDA_H7_IDCODE: u16 = 0x0483;
const PANDA_H7_BOOTSTUB_ADDR: u32 = 0x0800_0000;
const PANDA_H7_SECTOR_SIZE: usize = 0x2_0000;
const PANDA_H7_MAX_APP_SECTORS: usize = 6;
const PANDA_SIG_LEN: usize = 128;

const ST_SYNC: u8 = 0x5A;
const ST_ACK: u8 = 0x79;
const ST_NACK: u8 = 0x1F;

pub const BOOTKICK_CLEARED_PATH: &str = "/run/vamos/panda-bootkick-cleared";

#[derive(Debug, Clone)]
pub struct PandaInfo {
    pub uid: [u8; 12],
    pub hw_type: u8,
    pub pid: u8,
}

impl PandaInfo {
    pub fn uid_hex(&self) -> String {
        let mut s = String::with_capacity(24);
        for b in self.uid {
            use std::fmt::Write;
            let _ = write!(&mut s, "{b:02x}");
        }
        s
    }
}

/// Hardware reset of the Panda STM32H7 via TLMM GPIO28 (BOOT0) and GPIO31 (RESET, active high).
pub fn reset_panda(bootloader: bool) -> io::Result<()> {
    let boot_val = if bootloader { 1u8 } else { 0u8 };
    // Hold RESET high first, set BOOT0, release RESET, then release BOOT0.
    let lines = GpioOutput::request(
        "mcud-panda-reset",
        &[(PANDA_BOOT_GPIO, boot_val), (PANDA_RESET_GPIO, 1)],
    )?;
    std::thread::sleep(Duration::from_millis(20));
    lines.set(&[boot_val, 0])?;
    std::thread::sleep(Duration::from_millis(20));
    let _ = lines.set(&[0, 0]);
    Ok(())
}

pub fn probe_panda_present() -> bool {
    let Ok(mut spi) = PandaSpi::open(SPI_DEVICE, SPI_SPEED_HZ) else {
        return false;
    };
    get_panda_info(&mut spi, 100).is_some()
}

pub fn get_panda_info(spi: &mut PandaSpi, timeout_ms: u32) -> Option<PandaInfo> {
    let mut buf = [0u8; 14];
    let n = spi.transfer_retry(EP_INFO, &[], Some(&mut buf), 14, timeout_ms, false);
    if n < 14 {
        return None;
    }
    let mut uid = [0u8; 12];
    uid.copy_from_slice(&buf[..12]);
    Some(PandaInfo {
        uid,
        hw_type: buf[12],
        pid: buf[13],
    })
}

pub fn read_running_signature(spi: &mut PandaSpi) -> Option<[u8; PANDA_SIG_LEN]> {
    let mut sig = [0u8; PANDA_SIG_LEN];
    let r1 = spi.control_read(REQ_FW_SIG_1, 0, 0, &mut sig[..64], 500);
    let r2 = spi.control_read(REQ_FW_SIG_2, 0, 0, &mut sig[64..], 500);
    if r1 == 64 && r2 == 64 {
        Some(sig)
    } else {
        None
    }
}

pub fn expected_signature(app_fw_bytes: &[u8]) -> Option<&[u8]> {
    if app_fw_bytes.len() < PANDA_SIG_LEN {
        return None;
    }
    Some(&app_fw_bytes[app_fw_bytes.len() - PANDA_SIG_LEN..])
}

fn st_checksum(data: &[u8]) -> u8 {
    if data.len() == 1 {
        data[0] ^ 0xFF
    } else {
        data.iter().fold(0u8, |acc, &b| acc ^ b)
    }
}

fn st_get_ack(spi: &mut PandaSpi, timeout_ms: f64) -> io::Result<()> {
    let deadline = monotonic_ms() + timeout_ms;
    let mut rx = [0u8; 1];
    let zero = [0u8; 1];
    while rx[0] != ST_ACK && rx[0] != ST_NACK && monotonic_ms() < deadline {
        spi.raw_xfer(&zero, &mut rx, SPI_ROM_SPEED_HZ)?;
    }
    let mut dummy = [0u8; 1];
    spi.raw_xfer(&[ST_ACK], &mut dummy, SPI_ROM_SPEED_HZ)?;
    if rx[0] != ST_ACK {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            format!("STM32 ROM bootloader ACK failed: 0x{:02x}", rx[0]),
        ));
    }
    Ok(())
}

fn st_rom_cmd(
    spi: &mut PandaSpi,
    cmd: u8,
    predata: Option<&[u8]>,
    chunks: &[&[u8]],
    read_bytes: usize,
) -> io::Result<Vec<u8>> {
    let mut last_err = None;
    for _ in 0..5 {
        let attempt = (|| -> io::Result<Vec<u8>> {
            let mut rx1 = [0u8; 1];
            spi.raw_xfer(&[ST_SYNC], &mut rx1, SPI_ROM_SPEED_HZ)?;
            let mut rx2 = [0u8; 2];
            spi.raw_xfer(&[cmd, cmd ^ 0xFF], &mut rx2, SPI_ROM_SPEED_HZ)?;
            st_get_ack(spi, 100.0)?;

            if let Some(pre) = predata {
                let mut rx = vec![0u8; pre.len()];
                spi.raw_xfer(pre, &mut rx, SPI_ROM_SPEED_HZ)?;
                st_get_ack(spi, 1000.0)?;
            }

            for chunk in chunks {
                let mut buf = Vec::with_capacity(chunk.len() + 1);
                buf.extend_from_slice(chunk);
                let chk = if let Some(pre) = predata {
                    let mut combined = Vec::with_capacity(pre.len() + chunk.len());
                    combined.extend_from_slice(pre);
                    combined.extend_from_slice(chunk);
                    st_checksum(&combined)
                } else {
                    st_checksum(chunk)
                };
                buf.push(chk);
                let mut rx = vec![0u8; buf.len()];
                spi.raw_xfer(&buf, &mut rx, SPI_ROM_SPEED_HZ)?;
                st_get_ack(spi, 20_000.0)?;
            }

            if read_bytes > 0 {
                let tx = vec![0u8; read_bytes + 1];
                let mut rx = vec![0u8; read_bytes + 1];
                spi.raw_xfer(&tx, &mut rx, SPI_ROM_SPEED_HZ)?;
                if chunks.is_empty() {
                    st_get_ack(spi, 1000.0)?;
                }
                return Ok(rx[1..].to_vec());
            }
            Ok(Vec::new())
        })();

        match attempt {
            Ok(v) => return Ok(v),
            Err(e) => last_err = Some(e),
        }
    }
    Err(last_err.unwrap())
}

/// Recover a blank or bricked STM32H7 by flashing `bootstub.panda_h7.bin` via AN4286 SPI ROM.
pub fn recover_panda_rom(bootstub: &[u8]) -> io::Result<()> {
    if bootstub.is_empty() || bootstub.len() > PANDA_H7_SECTOR_SIZE {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid bootstub length",
        ));
    }
    reset_panda(true)?;
    std::thread::sleep(Duration::from_millis(50));

    let res = (|| -> io::Result<()> {
        let mut spi = PandaSpi::open(SPI_DEVICE, SPI_ROM_SPEED_HZ)?;
        let mut rx1 = [0u8; 1];
        spi.raw_xfer(&[ST_SYNC], &mut rx1, SPI_ROM_SPEED_HZ)?;
        let _ = st_get_ack(&mut spi, 100.0);

        let chip_reply = st_rom_cmd(&mut spi, 0x02, None, &[], 3)?;
        if chip_reply.len() != 3 || chip_reply[0] != 1 {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                "invalid STM32 chip ID reply",
            ));
        }
        let chip_id = u16::from_be_bytes([chip_reply[1], chip_reply[2]]);
        if chip_id != PANDA_H7_IDCODE {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                format!("unexpected STM32 chip id 0x{chip_id:03x}"),
            ));
        }

        // Erase sectors 0 (bootstub) and 1 (first app sector)
        let pre = 0u16.to_be_bytes();
        for sector in [0u16, 1u16] {
            let sec = sector.to_be_bytes();
            st_rom_cmd(&mut spi, 0x44, Some(&pre), &[&sec], 0)?;
        }

        // Pad to 256-byte boundary and write
        let pad_rem = (256 - (bootstub.len() % 256)) % 256;
        let mut padded = Vec::with_capacity(bootstub.len() + pad_rem);
        padded.extend_from_slice(bootstub);
        padded.resize(bootstub.len() + pad_rem, 0xFF);

        for (idx, block) in padded.chunks(256).enumerate() {
            let addr = (PANDA_H7_BOOTSTUB_ADDR + (idx * 256) as u32).to_be_bytes();
            let mut payload = Vec::with_capacity(1 + block.len());
            payload.push((block.len() - 1) as u8);
            payload.extend_from_slice(block);
            st_rom_cmd(&mut spi, 0x31, None, &[&addr, &payload], 0)?;
        }
        Ok(())
    })();

    let _ = reset_panda(false);
    res
}

/// Flash signed Panda H7 application firmware while Panda is in bootstub (`PID == 0xEE`).
pub fn flash_panda_app(spi: &mut PandaSpi, fw_bytes: &[u8]) -> io::Result<()> {
    if fw_bytes.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "empty Panda app firmware",
        ));
    }
    let last_sector = (fw_bytes.len() / PANDA_H7_SECTOR_SIZE) + 1;
    if !(1..=PANDA_H7_MAX_APP_SECTORS).contains(&last_sector) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("Panda app firmware spans invalid sector count: {last_sector}"),
        ));
    }
    let erased_size = last_sector * PANDA_H7_SECTOR_SIZE;
    let mut padded = Vec::with_capacity(erased_size);
    padded.extend_from_slice(fw_bytes);
    while padded.len() < erased_size {
        padded.push(if (padded.len() - fw_bytes.len()) % 2 == 0 {
            0xFF
        } else {
            0xDE
        });
    }

    let mut magic = [0u8; 0x0C];
    if spi.control_read(0xB0, 0, 0, &mut magic, 1000) < 8 || magic[4..8] != PANDA_FLASH_MAGIC {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            "Panda bootstub flash magic mismatch",
        ));
    }
    if spi.control_write(0xB1, 0, 0, 1000) < 0 {
        return Err(io::Error::new(io::ErrorKind::Other, "flash unlock failed"));
    }
    for sector in 1..=(last_sector as u16) {
        if spi.control_write(0xB2, sector, 0, 10_000) < 0 {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                format!("sector {sector} erase failed"),
            ));
        }
    }
    for chunk in padded.chunks(0x200) {
        if spi.transfer_retry(EP_FLASH, chunk, None, 0, 2000, false) < 0 {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                "flash chunk write failed",
            ));
        }
    }
    let _ = spi.control_write_disconnect(REQ_RESET_ST, 0, 0, 1000);
    Ok(())
}

fn mark_bootkick_cleared() {
    let p = Path::new(BOOTKICK_CLEARED_PATH);
    if let Some(parent) = p.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let _ = fs::write(p, b"1\n");
}

/// Ensure Panda is awake, running the exact firmware in `fw_dir` (auto-flashing on OS
/// upgrade/rollback or blank MCU), and clear stock `BOOT_BOOTKICK`.
pub fn ensure_panda_ready(
    fw_dir: &Path,
    skip_flash: bool,
) -> io::Result<(PandaSpi, PandaInfo)> {
    let mut spi = PandaSpi::open(SPI_DEVICE, SPI_SPEED_HZ)?;
    let bootstub_path = fw_dir.join("bootstub.panda_h7.bin");
    let app_path = fw_dir.join("panda_h7.bin.signed");
    let app_fw = if !skip_flash && app_path.is_file() {
        Some(fs::read(&app_path)?)
    } else {
        None
    };

    let mut info = get_panda_info(&mut spi, 200);
    if info.is_none() {
        eprintln!("mcud: panda not answering on SPI; resetting");
        let _ = reset_panda(false);
        std::thread::sleep(Duration::from_millis(100));
        info = get_panda_info(&mut spi, 1000);
    }

    // Blank / stuck in ROM: recover bootstub over AN4286
    if info.is_none() && !skip_flash && bootstub_path.is_file() {
        eprintln!("mcud: panda silent after reset; attempting STM32H7 ROM recovery");
        drop(spi);
        let bootstub = fs::read(&bootstub_path)?;
        recover_panda_rom(&bootstub)?;
        std::thread::sleep(Duration::from_millis(100));
        spi = PandaSpi::open(SPI_DEVICE, SPI_SPEED_HZ)?;
        info = get_panda_info(&mut spi, 2000);
    }

    // If running app with mismatched firmware signature, enter softloader and flash
    if let (Some(inf), Some(fw)) = (&info, &app_fw) {
        if inf.pid == PANDA_PID_APP {
            if let (Some(running), Some(expected)) =
                (read_running_signature(&mut spi), expected_signature(fw))
            {
                if running.as_slice() != expected {
                    eprintln!("mcud: panda firmware signature differs from VamOS image; reflashing");
                    let _ = spi.control_write_disconnect(REQ_ENTER_BOOTLOADER, 1, 0, 1000);
                    std::thread::sleep(Duration::from_millis(150));
                    info = get_panda_info(&mut spi, 2000);
                }
            }
        }
    }

    // If in bootstub, flash bundled app firmware
    if let (Some(inf), Some(fw)) = (&info, &app_fw) {
        if inf.pid == PANDA_PID_BOOTSTUB {
            eprintln!("mcud: flashing Panda H7 app ({} bytes)", fw.len());
            flash_panda_app(&mut spi, fw)?;
            std::thread::sleep(Duration::from_millis(200));
            info = get_panda_info(&mut spi, 2000);
        }
    }

    let info = info.ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::NotConnected,
            "panda did not respond on SPI after recovery",
        )
    })?;
    if info.pid != PANDA_PID_APP {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            format!("panda stuck in pid 0x{:02x}", info.pid),
        ));
    }

    // Clear BOOT_BOOTKICK (two heartbeats ~0.55 s apart on first boot, matching hardware.py)
    if spi.control_write(REQ_HEARTBEAT, 0, 0, 500) < 0 {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            "initial panda heartbeat failed",
        ));
    }
    if !Path::new(BOOTKICK_CLEARED_PATH).exists() {
        std::thread::sleep(Duration::from_millis(550));
        let _ = spi.control_write(REQ_HEARTBEAT, 0, 0, 500);
        mark_bootkick_cleared();
    }

    Ok((spi, info))
}
