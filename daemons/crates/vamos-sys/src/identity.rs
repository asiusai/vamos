//! Device root-secret provisioning and read-only `/persist` mount (`vamos-identity`).
//! Replaces `/usr/lib/vamos/identity.py`.

use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::json;
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

use crate::util::{atomic_write_bytes, chown_path, is_mountpoint, lookup_user, touch_file};

const PERSIST: &str = "/persist";
const KEY: &str = "/persist/asius/identity.seed";
const MARKER: &str = "/persist/.provisioned";
const READY: &str = "/run/vamos-identity-ready";
const LOCK: &str = "/run/vamos-identity.lock";

const ROOT_MAGIC: &[u8; 8] = b"ASIUSID\x01";
const ROOT_BYTES: usize = 64;
const ROOT_FILE_BYTES: usize = ROOT_MAGIC.len() + ROOT_BYTES + 32;
const SIZE: u64 = 64 * 1024 * 1024;
const OFFSET: u64 = (20 * 1024 + 512 + 1) * 1024 * 1024;

const VAMOSD_USER: &str = "vamosd";
const KEY_DIR_MODE: u32 = 0o700;
const KEY_MODE: u32 = 0o400;

fn run_cmd(prog: &str, args: &[&str]) -> Result<String, String> {
    let out = Command::new(prog)
        .args(args)
        .output()
        .map_err(|e| format!("{prog} failed: {e}"))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
        return Err(format!("{prog} exited with {}: {err}", out.status));
    }
    Ok(String::from_utf8_lossy(&out.stdout).trim().to_string())
}

pub fn load_key(path: &Path) -> Result<[u8; ROOT_BYTES], String> {
    let mut f = File::open(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let mut data = Vec::with_capacity(ROOT_FILE_BYTES + 1);
    f.by_ref()
        .take((ROOT_FILE_BYTES + 1) as u64)
        .read_to_end(&mut data)
        .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    if data.len() != ROOT_FILE_BYTES || &data[..ROOT_MAGIC.len()] != ROOT_MAGIC {
        return Err("Invalid device root-secret format".into());
    }
    let body = &data[..ROOT_FILE_BYTES - 32];
    let checksum = &data[ROOT_FILE_BYTES - 32..];
    let expected = Sha256::digest(body);
    if expected.as_slice().ct_eq(checksum).unwrap_u8() != 1 {
        return Err("Device root-secret checksum mismatch".into());
    }
    let mut seed = [0u8; ROOT_BYTES];
    seed.copy_from_slice(&data[ROOT_MAGIC.len()..ROOT_FILE_BYTES - 32]);
    Ok(seed)
}

pub fn encode_key(seed: &[u8; ROOT_BYTES]) -> Vec<u8> {
    let mut out = Vec::with_capacity(ROOT_FILE_BYTES);
    out.extend_from_slice(ROOT_MAGIC);
    out.extend_from_slice(seed);
    let digest = Sha256::digest(&out);
    out.extend_from_slice(&digest);
    out
}

fn secure_key() -> Result<[u8; ROOT_BYTES], String> {
    let mut seed = [0u8; ROOT_BYTES];
    getrandom::getrandom(&mut seed).map_err(|e| format!("Secure randomness unavailable: {e}"))?;
    Ok(seed)
}

fn is_symlink_path(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
}

fn provision_at(
    key_path: &Path,
    marker_path: &Path,
    uid: u32,
    gid: u32,
    replacement: Option<[u8; ROOT_BYTES]>,
) -> Result<[u8; ROOT_BYTES], String> {
    let key_dir = key_path
        .parent()
        .ok_or_else(|| "invalid identity key path".to_string())?;
    if is_symlink_path(key_path) || is_symlink_path(key_dir) || is_symlink_path(marker_path) {
        return Err("Identity paths must not be symlinks".into());
    }
    let key = if replacement.is_none() && key_path.exists() {
        load_key(key_path)?
    } else if replacement.is_none() && marker_path.exists() {
        return Err("Device identity is missing; explicit replacement is required".into());
    } else {
        let seed = match replacement {
            Some(s) => s,
            None => secure_key()?,
        };
        let encoded = encode_key(&seed);
        fs::create_dir_all(key_dir).map_err(|e| format!("mkdir {}: {e}", key_dir.display()))?;
        chown_path(key_dir, uid, gid).map_err(|e| format!("chown {}: {e}", key_dir.display()))?;
        fs::set_permissions(key_dir, fs::Permissions::from_mode(KEY_DIR_MODE))
            .map_err(|e| format!("chmod {}: {e}", key_dir.display()))?;
        atomic_write_bytes(key_path, &encoded, KEY_MODE, Some((uid, gid)), true)
            .map_err(|e| format!("write {}: {e}", key_path.display()))?;
        seed
    };
    if !marker_path.exists() {
        atomic_write_bytes(marker_path, b"asius-root-identity-v1\n", 0o600, Some((0, 0)), true)
            .map_err(|e| format!("write {}: {e}", marker_path.display()))?;
    }
    Ok(key)
}

fn key_access_ok(key_path: &Path, uid: u32, gid: u32) -> bool {
    let Some(key_dir) = key_path.parent() else {
        return false;
    };
    for (p, mode) in [(key_dir, KEY_DIR_MODE), (key_path, KEY_MODE)] {
        let Ok(st) = fs::symlink_metadata(p) else {
            return false;
        };
        if st.uid() != uid || st.gid() != gid || (st.mode() & 0o7777) != mode {
            return false;
        }
    }
    true
}

fn fix_key_access(key_path: &Path, uid: u32, gid: u32) -> Result<(), String> {
    let key_dir = key_path
        .parent()
        .ok_or_else(|| "invalid identity key path".to_string())?;
    if is_symlink_path(key_path) || is_symlink_path(key_dir) {
        return Err("Identity paths must not be symlinks".into());
    }
    chown_path(key_dir, uid, gid).map_err(|e| format!("chown {}: {e}", key_dir.display()))?;
    fs::set_permissions(key_dir, fs::Permissions::from_mode(KEY_DIR_MODE))
        .map_err(|e| format!("chmod {}: {e}", key_dir.display()))?;
    chown_path(key_path, uid, gid).map_err(|e| format!("chown {}: {e}", key_path.display()))?;
    fs::set_permissions(key_path, fs::Permissions::from_mode(KEY_MODE))
        .map_err(|e| format!("chmod {}: {e}", key_path.display()))?;
    if let Ok(d) = File::open(key_dir) {
        let _ = d.sync_all();
    }
    Ok(())
}

fn device_identity(seed_path: &Path) -> Result<String, String> {
    let s = seed_path.to_string_lossy();
    run_cmd("/usr/bin/vamosd", &["--print-identity", &s])
}

fn identity_device_sysfs() -> Option<PathBuf> {
    let disk_name = if let Ok(ovr) = std::env::var("VAMOS_DISK") {
        if ovr.is_empty() {
            return None;
        }
        Path::new(&ovr).file_name()?.to_str()?.to_string()
    } else {
        let root_dev = fs::read_to_string("/run/vamos-root-device").ok()?;
        let root_dev = root_dev.trim();
        if !root_dev.starts_with("/dev/") {
            return None;
        }
        let part_name = Path::new(root_dev).file_name()?.to_str()?;
        part_name.trim_end_matches(|c: char| c.is_ascii_digit()).to_string()
    };
    let rest = disk_name.strip_prefix("sd")?;
    if rest.is_empty() || !rest.bytes().all(|b| b.is_ascii_alphabetic()) {
        return None;
    }
    let part = format!("{disk_name}6");
    let sys_part = Path::new("/sys/class/block").join(&part);
    let start: u64 = fs::read_to_string(sys_part.join("start")).ok()?.trim().parse().ok()?;
    let size: u64 = fs::read_to_string(sys_part.join("size")).ok()?.trim().parse().ok()?;
    let uevent = fs::read_to_string(sys_part.join("uevent")).ok()?;
    if !uevent.lines().any(|l| l == "PARTNAME=persist") {
        return None;
    }
    if start.checked_mul(512) != Some(OFFSET) || size.checked_mul(512) != Some(SIZE) {
        return None;
    }
    let dev = Path::new("/dev").join(part);
    let meta = fs::metadata(&dev).ok()?;
    if meta.file_type().is_block_device() {
        Some(dev)
    } else {
        None
    }
}

fn resolve_os_disk() -> PathBuf {
    if let Ok(ovr) = std::env::var("VAMOS_DISK") {
        if !ovr.is_empty() {
            return PathBuf::from(ovr);
        }
    }
    let root = fs::read_to_string("/run/vamos-root-device")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| run_cmd("findmnt", &["-n", "-o", "SOURCE", "/"]).ok())
        .unwrap_or_default();
    if let Some(base) = root.strip_prefix("/dev/") {
        let trimmed = base.trim_end_matches(|c: char| c.is_ascii_digit());
        let disk_name = if trimmed.ends_with('p')
            && trimmed.len() > 1
            && trimmed.as_bytes()[trimmed.len() - 2].is_ascii_digit()
        {
            &trimmed[..trimmed.len() - 1]
        } else {
            trimmed
        };
        if !disk_name.is_empty() {
            let p = Path::new("/dev").join(disk_name);
            if p.exists() {
                return p;
            }
        }
    }
    PathBuf::from("/dev/sda")
}

fn disk_partition(disk: &Path, number: u32) -> PathBuf {
    let s = disk.to_string_lossy();
    let last_digit = s.bytes().last().is_some_and(|b| b.is_ascii_digit());
    if last_digit {
        PathBuf::from(format!("{s}p{number}"))
    } else {
        PathBuf::from(format!("{s}{number}"))
    }
}

fn identity_device() -> Result<PathBuf, String> {
    if let Some(fast) = identity_device_sysfs() {
        return Ok(fast);
    }
    let disk = resolve_os_disk();
    let expected = disk_partition(&disk, 6);
    let raw = run_cmd("sfdisk", &["--json", &disk.to_string_lossy()])?;
    let val: serde_json::Value =
        serde_json::from_str(&raw).map_err(|e| format!("bad sfdisk json: {e}"))?;
    let pt = val
        .get("partitiontable")
        .ok_or_else(|| "missing partitiontable in sfdisk output".to_string())?;
    let sector = pt
        .get("sectorsize")
        .and_then(|v| v.as_u64())
        .unwrap_or(512);
    let parts = pt
        .get("partitions")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "missing partitions in sfdisk output".to_string())?;
    let matches: Vec<&serde_json::Value> = parts
        .iter()
        .filter(|p| p.get("name").and_then(|v| v.as_str()) == Some("persist"))
        .collect();
    if matches.len() != 1 {
        return Err(format!(
            "Missing dedicated persist partition on {}; factory provisioning is required",
            disk.display()
        ));
    }
    let part = matches[0];
    let node = part
        .get("node")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "persist partition missing node".to_string())?;
    let start = part.get("start").and_then(|v| v.as_u64()).unwrap_or(0);
    let size = part.get("size").and_then(|v| v.as_u64()).unwrap_or(0);
    let node_canon = fs::canonicalize(node).unwrap_or_else(|_| PathBuf::from(node));
    let exp_canon = fs::canonicalize(&expected).unwrap_or_else(|_| expected.clone());
    if node_canon != exp_canon
        || start.checked_mul(sector) != Some(OFFSET)
        || size.checked_mul(sector) != Some(SIZE)
    {
        return Err("Unexpected persist partition geometry".into());
    }
    Ok(expected)
}

fn ext4_identity_volume(device: &Path) -> bool {
    let Ok(mut f) = File::open(device) else {
        return false;
    };
    if f.seek(SeekFrom::Start(1024)).is_err() {
        return false;
    }
    let mut sb = [0u8; 136];
    if f.read_exact(&mut sb).is_err() {
        return false;
    }
    let magic = u16::from_le_bytes([sb[0x38], sb[0x39]]);
    let raw_label = &sb[0x78..0x88];
    let label_end = raw_label.iter().position(|&b| b == 0).unwrap_or(raw_label.len());
    magic == 0xEF53 && &raw_label[..label_end] == b"VAMOS-IDENTITY"
}

fn verify_erased_64m(device: &Path) -> Result<(), String> {
    let mut f = File::open(device).map_err(|e| format!("open {}: {e}", device.display()))?;
    let mut buf = vec![0u8; 1024 * 1024];
    for _ in 0..(SIZE / (1024 * 1024)) {
        f.read_exact(&mut buf)
            .map_err(|_| "Identity storage is not empty; refusing to format it".to_string())?;
        if buf.iter().any(|&b| b != 0) {
            return Err("Identity storage is not empty; refusing to format it".into());
        }
    }
    Ok(())
}

fn mount_identity() -> Result<(), String> {
    let device = identity_device()?;
    let persist = Path::new(PERSIST);
    if is_mountpoint(persist) {
        let source = run_cmd("findmnt", &["-n", "-o", "SOURCE", PERSIST])?;
        let src_canon = fs::canonicalize(&source).unwrap_or_else(|_| PathBuf::from(&source));
        let dev_canon = fs::canonicalize(&device).unwrap_or_else(|_| device.clone());
        if src_canon != dev_canon {
            return Err("/persist is mounted from the wrong device".into());
        }
        run_cmd("mount", &["-o", "remount,ro", PERSIST])?;
        return Ok(());
    }
    fs::create_dir_all(persist).map_err(|e| format!("mkdir {PERSIST}: {e}"))?;
    if !ext4_identity_volume(&device) {
        let dev_s = device.to_string_lossy().to_string();
        let out = Command::new("blkid")
            .args(["-p", "-o", "export", &dev_s])
            .output()
            .map_err(|e| format!("blkid failed: {e}"))?;
        let stdout = String::from_utf8_lossy(&out.stdout);
        let mut fs_type: Option<&str> = None;
        let mut label: Option<&str> = None;
        for line in stdout.lines() {
            if let Some((k, v)) = line.split_once('=') {
                match k {
                    "TYPE" => fs_type = Some(v),
                    "LABEL" => label = Some(v),
                    _ => {}
                }
            }
        }
        match fs_type {
            None => {
                verify_erased_64m(&device)?;
                run_cmd("mkfs.ext4", &["-F", "-m", "0", "-L", "VAMOS-IDENTITY", &dev_s])?;
            }
            Some("ext4") if label == Some("VAMOS-IDENTITY") => {}
            _ => {
                return Err("Unexpected identity filesystem; refusing to format it".into());
            }
        }
    }
    let dev_s = device.to_string_lossy().to_string();
    run_cmd("mount", &["-t", "ext4", "-o", "ro,nosuid,nodev,noexec", &dev_s, PERSIST])?;
    Ok(())
}

struct RemountRoGuard(bool);
impl Drop for RemountRoGuard {
    fn drop(&mut self) {
        if self.0 {
            let _ = run_cmd("mount", &["-o", "remount,ro", PERSIST]);
        }
    }
}

fn acquire_identity_lock() -> Result<File, String> {
    let f = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .mode(0o600)
        .open(LOCK)
        .map_err(|e| format!("cannot open {LOCK}: {e}"))?;
    let rc = unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX) };
    if rc != 0 {
        return Err(format!("flock {LOCK}: {}", std::io::Error::last_os_error()));
    }
    Ok(f)
}

fn run_inner(args: &[String]) -> Result<(), String> {
    let mut action: Option<&str> = None;
    let mut from_file: Option<PathBuf> = None;
    let mut confirm = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "initialize" | "status" | "replace" if action.is_none() => {
                action = Some(&args[i]);
                i += 1;
            }
            "--from-file" if i + 1 < args.len() => {
                from_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--confirm-identity-change" => {
                confirm = true;
                i += 1;
            }
            other => {
                return Err(format!("unexpected argument: {other}"));
            }
        }
    }
    let Some(action) = action else {
        return Err("usage: vamos-identity <initialize|status|replace> [--from-file PATH] [--confirm-identity-change]".into());
    };
    if unsafe { libc::geteuid() } != 0 {
        return Err("Run as root".into());
    }
    if action != "replace" && (from_file.is_some() || confirm) {
        return Err("Replacement options require replace".into());
    }
    if action == "replace" && !confirm {
        return Err("Replacement requires --confirm-identity-change".into());
    }

    let _lock = acquire_identity_lock()?;
    mount_identity()?;
    let key_path = Path::new(KEY);
    let marker_path = Path::new(MARKER);
    let ready_path = Path::new(READY);

    if action == "status" {
        load_key(key_path)?;
        let opts = run_cmd("findmnt", &["-n", "-o", "OPTIONS", PERSIST])?;
        let id = device_identity(key_path)?;
        println!(
            "{}",
            json!({
                "key": KEY,
                "mount": opts,
                "ready": ready_path.exists(),
                "identity": id,
            })
        );
        return Ok(());
    }

    let _ = fs::remove_file(ready_path);
    let replacement = if action == "replace" {
        Some(match from_file {
            Some(ref p) => load_key(p)?,
            None => secure_key()?,
        })
    } else {
        None
    };
    let (uid, gid) = lookup_user(VAMOSD_USER).map_err(|e| format!("{e}"))?;

    {
        let mut ro_guard = RemountRoGuard(false);
        if replacement.is_some() || !key_path.exists() || !marker_path.exists() {
            run_cmd("mount", &["-o", "remount,rw", PERSIST])?;
            ro_guard.0 = true;
            provision_at(key_path, marker_path, uid, gid, replacement)?;
        } else {
            load_key(key_path)?;
            if !key_access_ok(key_path, uid, gid) {
                run_cmd("mount", &["-o", "remount,rw", PERSIST])?;
                ro_guard.0 = true;
                fix_key_access(key_path, uid, gid)?;
            }
        }
    }

    if action == "replace" {
        println!("Identity replaced. Reboot the device now.");
    } else {
        touch_file(ready_path, 0o600).map_err(|e| format!("touch {READY}: {e}"))?;
    }
    Ok(())
}

pub fn run(args: &[String]) -> i32 {
    match run_inner(args) {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("Device identity unavailable: {e}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encode_load_and_detect_corruption() {
        let dir = std::env::temp_dir().join(format!("vamos-id-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let p = dir.join("identity.seed");
        let seed = [0x42u8; ROOT_BYTES];
        let encoded = encode_key(&seed);
        assert_eq!(encoded.len(), ROOT_FILE_BYTES);
        fs::write(&p, &encoded).unwrap();
        assert_eq!(load_key(&p).unwrap(), seed);

        // Corrupt one byte -> checksum fails
        let mut bad = encoded.clone();
        bad[10] ^= 1;
        fs::write(&p, &bad).unwrap();
        assert!(load_key(&p).is_err());

        // Superblock check
        let img = dir.join("ext4.img");
        let mut buf = vec![0u8; 2048];
        buf[1024 + 0x38] = 0x53;
        buf[1024 + 0x39] = 0xEF;
        buf[1024 + 0x78..1024 + 0x78 + 14].copy_from_slice(b"VAMOS-IDENTITY");
        fs::write(&img, &buf).unwrap();
        assert!(ext4_identity_volume(&img));
        buf[1024 + 0x78] = b'X';
        fs::write(&img, &buf).unwrap();
        assert!(!ext4_identity_volume(&img));

        let _ = fs::remove_dir_all(&dir);
    }
}
