//! Stage 1 setup tasks (`boot-setup`: `data-dirs`, `password`, `hostname`, `prepare-services`).
//! Replaces `/usr/lib/vamos/boot_setup.py` and `/usr/lib/vamos/stage1.py`.

use std::ffi::CString;
use std::fs;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{symlink, FileTypeExt, MetadataExt, PermissionsExt};
use std::path::Path;

use crate::password;
use crate::resources;
use crate::util::{chown_path, is_mountpoint, lchown_path, lookup_group, lookup_user, touch_file};

const DEVICE_NAME_FILE: &str = "/data/vamos/settings/DeviceName";
const HOSTNAME_PROC: &str = "/proc/sys/kernel/hostname";
const UID_MIGRATED_STAMP: &str = "/data/vamos/.uid-migrated";
const RUNSVDIR_DEFAULT: &str = "/etc/runit/runsvdir/default";
const RUNIT_SERVICE_DIR: &str = "/run/runit/service";
const SERVICES_PREPARED_MARKER: &str = "/run/vamos-services-prepared";
const STACK_PREPARED_MARKER: &str = "/run/vamos-stack-prepared";

const RESERVED_STACK_DIRS: &[&str] = &[
    "vamos",
    "ssh",
    "tmp",
    "media",
    "params",
    "log",
    "stats",
    "gnss",
    "persist",
    "safe_staging",
    "scons_cache",
    "github-runner",
    "lost+found",
];

fn ensure_dir(path: &Path, uid: u32, gid: u32, mode: u32) -> io::Result<()> {
    let st = match fs::symlink_metadata(path) {
        Ok(m) if m.is_dir() => m,
        _ => {
            fs::create_dir_all(path)?;
            fs::symlink_metadata(path)?
        }
    };
    if st.uid() != uid || st.gid() != gid {
        chown_path(path, uid, gid)?;
    }
    if (st.mode() & 0o7777) != mode {
        fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
    }
    Ok(())
}

fn walk_fix_settings(dir: &Path, uid: u32, gid: u32) -> io::Result<()> {
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let p = entry.path();
        let st = fs::symlink_metadata(&p)?;
        if st.uid() != uid || st.gid() != gid {
            lchown_path(&p, uid, gid)?;
        }
        if !st.file_type().is_symlink() {
            let cur = st.mode() & 0o7777;
            let want = if st.is_dir() {
                0o2750
            } else {
                (cur & 0o750) | 0o640
            };
            if cur != want {
                fs::set_permissions(&p, fs::Permissions::from_mode(want))?;
            }
            if st.is_dir() {
                walk_fix_settings(&p, uid, gid)?;
            }
        }
    }
    Ok(())
}

fn has_uid_1010_shallow(data: &Path) -> bool {
    let Ok(entries) = fs::read_dir(data) else {
        return false;
    };
    for entry in entries.flatten() {
        let p = entry.path();
        let Ok(st) = fs::symlink_metadata(&p) else {
            continue;
        };
        if st.uid() == 1010 || st.gid() == 1010 {
            return true;
        }
        if st.is_dir() && !st.file_type().is_symlink() {
            if let Ok(subs) = fs::read_dir(&p) {
                for sub in subs.flatten() {
                    if let Ok(sst) = fs::symlink_metadata(sub.path()) {
                        if sst.uid() == 1010 || sst.gid() == 1010 {
                            return true;
                        }
                    }
                }
            }
        }
    }
    false
}

fn migrate_uid_1010_recursive(dir: &Path, uid: u32, gid: u32) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let p = entry.path();
        let Ok(st) = fs::symlink_metadata(&p) else {
            continue;
        };
        if st.uid() == 1010 || st.gid() == 1010 {
            let _ = lchown_path(&p, uid, gid);
        }
        if st.is_dir() && !st.file_type().is_symlink() {
            migrate_uid_1010_recursive(&p, uid, gid);
        }
    }
}

fn root_owned_reset_active(data: &Path) -> bool {
    fs::symlink_metadata(data.join("__system_reset__"))
        .map(|st| st.is_file() && st.uid() == 0)
        .unwrap_or(false)
}

fn data_dirs() -> Result<(), String> {
    let (vamos_uid, _) = lookup_user("vamos").map_err(|e| format!("{e}"))?;
    let (vamosd_uid, _) = lookup_user("vamosd").map_err(|e| format!("{e}"))?;
    let (chrony_uid, _) = lookup_user("chrony").map_err(|e| format!("{e}"))?;
    let vamos_gid = lookup_group("vamos").map_err(|e| format!("{e}"))?;
    let vamosd_gid = lookup_group("vamosd").map_err(|e| format!("{e}"))?;
    let chrony_gid = lookup_group("chrony").map_err(|e| format!("{e}"))?;

    let data = Path::new("/data");
    ensure_dir(data, 0, vamos_gid, 0o1775).map_err(|e| format!("/data: {e}"))?;
    ensure_dir(&data.join("ssh"), vamos_uid, vamos_gid, 0o700)
        .map_err(|e| format!("/data/ssh: {e}"))?;
    let vamos_root = data.join("vamos");
    ensure_dir(&vamos_root, 0, vamosd_gid, 0o1775)
        .map_err(|e| format!("/data/vamos: {e}"))?;

    let entries: &[(&str, u32, u32, u32)] = &[
        ("root", 0, 0, 0o700),
        ("etc", 0, 0, 0o755),
        ("etc/NetworkManager/system-connections", 0, 0, 0o700),
        ("etc/ssh", 0, 0, 0o700),
        ("bluetooth", 0, 0, 0o700),
        ("chrony", chrony_uid, chrony_gid, 0o750),
        ("update", 0, 0, 0o755),
        ("boot", 0, 0, 0o755),
        ("boot-firmware", 0, 0, 0o700),
        ("clock", 0, 0, 0o755),
        ("hypervisor", 0, 0, 0o755),
        ("wifi", 0, 0, 0o700),
        ("gnss", 0, 0, 0o755),
        ("settings", vamosd_uid, vamos_gid, 0o2750),
    ];
    for &(rel, uid, gid, mode) in entries {
        ensure_dir(&vamos_root.join(rel), uid, gid, mode)
            .map_err(|e| format!("/data/vamos/{rel}: {e}"))?;
    }

    walk_fix_settings(&vamos_root.join("settings"), vamosd_uid, vamos_gid)
        .map_err(|e| format!("settings perms: {e}"))?;

    let auth_apps = vamos_root.join("authorized-apps.json");
    if let Ok(st) = fs::symlink_metadata(&auth_apps) {
        if st.is_file() {
            if st.uid() != vamosd_uid || st.gid() != vamos_gid {
                chown_path(&auth_apps, vamosd_uid, vamos_gid)
                    .map_err(|e| format!("authorized-apps chown: {e}"))?;
            }
            if (st.mode() & 0o7777) != 0o644 {
                fs::set_permissions(&auth_apps, fs::Permissions::from_mode(0o644))
                    .map_err(|e| format!("authorized-apps chmod: {e}"))?;
            }
        }
    }

    // Legacy stack.json migration
    let stack_json = vamos_root.join("stack.json");
    let launch = data.join("launch.sh");
    let launch_is_regular = fs::symlink_metadata(&launch)
        .map(|st| st.is_file() && !st.file_type().is_symlink())
        .unwrap_or(false);
    if launch_is_regular && stack_json.is_file() {
        if let Ok(text) = fs::read_to_string(&stack_json) {
            if let Ok(val) = serde_json::from_str::<serde_json::Value>(&text) {
                if let Some(p) = val.get("path").and_then(|v| v.as_str()) {
                    if let Some(legacy_name) = p.strip_prefix("/data/") {
                        if !legacy_name.is_empty() && !legacy_name.contains('/') {
                            let target = data.join(legacy_name).join("launch.sh");
                            if target.is_file() {
                                let _ = fs::set_permissions(
                                    &target,
                                    fs::Permissions::from_mode(0o755),
                                );
                                let _ = fs::remove_file(&launch);
                                let _ = symlink(format!("{legacy_name}/launch.sh"), &launch);
                                let _ = lchown_path(&launch, vamos_uid, vamos_gid);
                            }
                        }
                    }
                }
            }
        }
    }
    let _ = fs::remove_file(&stack_json);

    // Auto-link /data/launch.sh if absent and one stack folder has launch.sh
    if fs::symlink_metadata(&launch).is_err() {
        let mut candidates = Vec::new();
        if let Ok(rd) = fs::read_dir(data) {
            for entry in rd.flatten() {
                let name = entry.file_name();
                let Some(name_s) = name.to_str() else {
                    continue;
                };
                if RESERVED_STACK_DIRS.contains(&name_s) {
                    continue;
                }
                let p = entry.path();
                let Ok(st) = fs::symlink_metadata(&p) else {
                    continue;
                };
                if st.file_type().is_symlink() || !st.is_dir() {
                    continue;
                }
                let cand = p.join("launch.sh");
                if let Ok(cst) = fs::symlink_metadata(&cand) {
                    if cst.is_file() && !cst.file_type().is_symlink() {
                        candidates.push(name_s.to_string());
                    }
                }
            }
        }
        if candidates.len() == 1 {
            let name = &candidates[0];
            let _ = fs::set_permissions(
                data.join(name).join("launch.sh"),
                fs::Permissions::from_mode(0o755),
            );
            let _ = symlink(format!("{name}/launch.sh"), &launch);
            let _ = lchown_path(&launch, vamos_uid, vamos_gid);
        }
    }

    // One-time legacy UID 1010 migration check
    let stamp = Path::new(UID_MIGRATED_STAMP);
    if is_mountpoint(data) && !stamp.exists() {
        if has_uid_1010_shallow(data) {
            println!("=> Migrating legacy UID 1010 files on /data to vamos");
            migrate_uid_1010_recursive(data, vamos_uid, vamos_gid);
        }
        let _ = touch_file(stamp, 0o644);
    }

    // Pre-prepare /data/tmp and remote editor symlinks for service stack on first boot
    let home_vamos = Path::new("/home/vamos");
    if !root_owned_reset_active(data) && home_vamos.is_dir() {
        let tmp_dir = data.join("tmp");
        if let Ok(st) = fs::symlink_metadata(&tmp_dir) {
            if st.file_type().is_symlink() || !st.is_dir() {
                let _ = fs::remove_file(&tmp_dir);
            } else if let Ok(rd) = fs::read_dir(&tmp_dir) {
                for child in rd.flatten() {
                    let cp = child.path();
                    let Ok(cst) = fs::symlink_metadata(&cp) else {
                        continue;
                    };
                    if child.file_name() == "vscode-server"
                        && cst.is_dir()
                        && !cst.file_type().is_symlink()
                    {
                        continue;
                    }
                    if cst.is_dir() && !cst.file_type().is_symlink() {
                        let _ = fs::remove_dir_all(&cp);
                    } else {
                        let _ = fs::remove_file(&cp);
                    }
                }
            }
        }
        ensure_dir(&tmp_dir, 0, 0, 0o1777).map_err(|e| format!("/data/tmp: {e}"))?;
        ensure_dir(&tmp_dir.join("vscode-server"), vamos_uid, vamos_gid, 0o700)
            .map_err(|e| format!("/data/tmp/vscode-server: {e}"))?;

        for name in [".vscode-server", ".cursor-server", ".windsurf-server"] {
            let link = home_vamos.join(name);
            if let Ok(st) = fs::symlink_metadata(&link) {
                if st.file_type().is_symlink()
                    && fs::read_link(&link).ok().as_deref()
                        == Some(Path::new("/data/tmp/vscode-server"))
                {
                    if st.uid() != vamos_uid || st.gid() != vamos_gid {
                        let _ = lchown_path(&link, vamos_uid, vamos_gid);
                    }
                    continue;
                }
                if st.is_dir() && !st.file_type().is_symlink() {
                    let _ = fs::remove_dir_all(&link);
                } else {
                    let _ = fs::remove_file(&link);
                }
            }
            symlink("/data/tmp/vscode-server", &link)
                .map_err(|e| format!("symlink {name}: {e}"))?;
            let _ = lchown_path(&link, vamos_uid, vamos_gid);
        }
        let _ = touch_file(Path::new(STACK_PREPARED_MARKER), 0o644);
    }

    Ok(())
}

pub fn normalize_hostname(device_name: &str) -> String {
    let mut out = String::new();
    let mut last_dash = false;
    for ch in device_name.chars() {
        let low = ch.to_ascii_lowercase();
        if low.is_ascii_lowercase() || low.is_ascii_digit() {
            out.push(low);
            last_dash = false;
        } else if !last_dash {
            out.push('-');
            last_dash = true;
        }
    }
    let trimmed = out.trim_matches('-');
    let capped = if trimmed.len() > 63 {
        &trimmed[..63]
    } else {
        trimmed
    };
    let host = capped.trim_end_matches('-');
    if host.is_empty() {
        "asius-v0".to_string()
    } else {
        host.to_string()
    }
}

fn set_hostname() -> Result<(), String> {
    let raw = fs::read_to_string(DEVICE_NAME_FILE).unwrap_or_default();
    let host = normalize_hostname(&raw);
    println!("hostname: '{host}'");
    fs::write(HOSTNAME_PROC, format!("{host}\n"))
        .map_err(|e| format!("write {HOSTNAME_PROC}: {e}"))
}

fn copy_tree_symlinks(src: &Path, dst: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(src)?;
    if meta.file_type().is_symlink() {
        let target = fs::read_link(src)?;
        symlink(target, dst)?;
        return Ok(());
    }
    if meta.is_dir() {
        fs::create_dir_all(dst)?;
        fs::set_permissions(dst, fs::Permissions::from_mode(meta.mode() & 0o7777))?;
        for entry in fs::read_dir(src)? {
            let entry = entry?;
            copy_tree_symlinks(&entry.path(), &dst.join(entry.file_name()))?;
        }
        return Ok(());
    }
    fs::copy(src, dst)?;
    fs::set_permissions(dst, fs::Permissions::from_mode(meta.mode() & 0o7777))?;
    Ok(())
}

fn is_char_device(path: &Path) -> bool {
    fs::metadata(path)
        .map(|m| m.file_type().is_char_device())
        .unwrap_or(false)
}

fn set_utime_one(path: &Path) -> io::Result<()> {
    let cpath = CString::new(path.as_os_str().as_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid path"))?;
    let times = [
        libc::timespec {
            tv_sec: 1,
            tv_nsec: 0,
        },
        libc::timespec {
            tv_sec: 1,
            tv_nsec: 0,
        },
    ];
    let rc = unsafe { libc::utimensat(libc::AT_FDCWD, cpath.as_ptr(), times.as_ptr(), 0) };
    if rc != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn prepare_services() -> Result<(), String> {
    let reset_active = root_owned_reset_active(Path::new("/data"));
    let svc_dir = Path::new(RUNIT_SERVICE_DIR);
    fs::create_dir_all(svc_dir).map_err(|e| format!("mkdir {RUNIT_SERVICE_DIR}: {e}"))?;

    let mut entries: Vec<_> = fs::read_dir(RUNSVDIR_DEFAULT)
        .map_err(|e| format!("readdir {RUNSVDIR_DEFAULT}: {e}"))?
        .flatten()
        .collect();
    entries.sort_by_key(|e| e.file_name());

    let mut services = Vec::new();
    for entry in entries {
        let p = entry.path();
        let Ok(st) = fs::symlink_metadata(&p) else {
            continue;
        };
        if !st.file_type().is_symlink() {
            continue;
        }
        let name = entry.file_name();
        let Some(name_s) = name.to_str() else {
            continue;
        };
        if reset_active && !name_s.starts_with("agetty-") {
            continue;
        }
        if name_s == "agetty-ttyAMA0" && !is_char_device(Path::new("/dev/ttyAMA0")) {
            continue;
        }
        if name_s == "agetty-ttyMSM0" && !is_char_device(Path::new("/dev/ttyMSM0")) {
            continue;
        }
        services.push((name_s.to_string(), p));
    }

    for (name, link_path) in services {
        let dst = svc_dir.join(&name);
        if fs::symlink_metadata(&dst).is_ok() {
            let _ = fs::remove_dir_all(&dst);
            let _ = fs::remove_file(&dst);
        }
        let resolved = fs::canonicalize(&link_path)
            .map_err(|e| format!("resolve {}: {e}", link_path.display()))?;
        copy_tree_symlinks(&resolved, &dst)
            .map_err(|e| format!("copy service {name}: {e}"))?;
    }

    if Path::new("/data/github-runner/.runner").is_file() {
        let _ = fs::remove_file(svc_dir.join("github-runner/down"));
    }

    resources::prepare_default(svc_dir).map_err(|e| format!("resources prepare: {e}"))?;
    set_utime_one(svc_dir).map_err(|e| format!("utime {RUNIT_SERVICE_DIR}: {e}"))?;
    touch_file(Path::new(SERVICES_PREPARED_MARKER), 0o644)
        .map_err(|e| format!("touch {SERVICES_PREPARED_MARKER}: {e}"))?;
    Ok(())
}

pub fn run(args: &[String]) -> i32 {
    if args.is_empty() {
        eprintln!("usage: boot-setup <data-dirs|password|hostname|prepare-services>...");
        return 2;
    }
    for step in args {
        let res = match step.as_str() {
            "data-dirs" => data_dirs(),
            "password" => password::persist_default(true),
            "hostname" => set_hostname(),
            "prepare-services" => prepare_services(),
            other => {
                eprintln!("vamos-boot-setup: unknown step '{other}'");
                return 2;
            }
        };
        if let Err(e) = res {
            eprintln!("vamos-boot-setup: {step}: {e}");
            return 1;
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_hostname_rules() {
        assert_eq!(normalize_hostname(""), "asius-v0");
        assert_eq!(normalize_hostname("   ---  "), "asius-v0");
        assert_eq!(normalize_hostname("My Asius_v0! #1"), "my-asius-v0-1");
        assert_eq!(normalize_hostname("Four"), "four");
        let long = format!("{}---tail", "a".repeat(62));
        assert_eq!(normalize_hostname(&long), "a".repeat(62));
    }
}
