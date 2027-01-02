//! Preserve the password of user `vamos` across OS slots (`persist-password`).
//! Replaces `/usr/lib/vamos/persist-password`.

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use crate::util::{atomic_write_bytes, FileLock};

const SHADOW: &str = "/etc/shadow";
const SAVED: &str = "/data/vamos/etc/shadow";
const LOCK: &str = "/run/vamos-password.lock";

fn extract_entry(text: &str) -> Result<String, String> {
    let matches: Vec<&str> = text.lines().filter(|l| l.starts_with("vamos:")).collect();
    if matches.len() != 1 {
        return Err("Invalid vamos password record".into());
    }
    let parts: Vec<&str> = matches[0].split(':').collect();
    if parts.len() != 9 || parts[1].is_empty() {
        return Err("Invalid vamos password record".into());
    }
    Ok(matches[0].to_string())
}

pub fn persist_at(shadow: &Path, saved: &Path, lock: &Path, restore: bool) -> Result<(), String> {
    if let Some(parent) = saved.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir {}: {e}", parent.display()))?;
        let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
    }
    let _lock = FileLock::lock(lock, false).map_err(|e| format!("lock {}: {e}", lock.display()))?;
    let current =
        fs::read_to_string(shadow).map_err(|e| format!("read {}: {e}", shadow.display()))?;
    let current_entry = extract_entry(&current)?;

    if restore && saved.exists() {
        let saved_text =
            fs::read_to_string(saved).map_err(|e| format!("read {}: {e}", saved.display()))?;
        let saved_entry = extract_entry(&saved_text)?;
        if saved_text != format!("{saved_entry}\n") {
            return Err("Invalid saved password record".into());
        }
        if saved_entry != current_entry {
            let mut updated = current
                .lines()
                .map(|line| {
                    if line == current_entry {
                        saved_entry.as_str()
                    } else {
                        line
                    }
                })
                .collect::<Vec<_>>()
                .join("\n");
            updated.push('\n');
            atomic_write_bytes(shadow, updated.as_bytes(), 0o600, None, true)
                .map_err(|e| format!("write {}: {e}", shadow.display()))?;
        }
    } else {
        let want = format!("{current_entry}\n");
        let existing = fs::read_to_string(saved).ok();
        if existing.as_deref() != Some(want.as_str()) {
            atomic_write_bytes(saved, want.as_bytes(), 0o600, None, true)
                .map_err(|e| format!("write {}: {e}", saved.display()))?;
        }
    }
    Ok(())
}

pub fn persist_default(restore: bool) -> Result<(), String> {
    persist_at(Path::new(SHADOW), Path::new(SAVED), Path::new(LOCK), restore)
}

pub fn run(args: &[String]) -> i32 {
    if unsafe { libc::geteuid() } != 0 {
        eprintln!("Password persistence requires root");
        return 1;
    }
    if args.len() == 1 && args[0] == "restore" {
        if let Err(e) = persist_default(true) {
            eprintln!("persist-password: {e}");
            return 1;
        }
        return 0;
    }
    if args.is_empty() {
        let pam_type = std::env::var("PAM_TYPE").unwrap_or_default();
        let pam_user = std::env::var("PAM_USER").unwrap_or_default();
        if pam_type == "password" && pam_user == "vamos" {
            if let Err(e) = persist_default(false) {
                eprintln!("persist-password: {e}");
                return 1;
            }
        }
        return 0;
    }
    eprintln!("Usage: persist-password [restore]");
    1
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn save_and_restore_vamos_shadow() {
        let dir = std::env::temp_dir().join(format!("vamos-pw-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let shadow = dir.join("shadow");
        let saved = dir.join("saved/shadow");
        let lock = dir.join("pw.lock");

        let v1 = "root:!:19000:0:99999:7:::\nvamos:$6$hash1:19000:0:99999:7:::\n";
        fs::write(&shadow, v1).unwrap();
        persist_at(&shadow, &saved, &lock, false).unwrap();
        assert_eq!(
            fs::read_to_string(&saved).unwrap(),
            "vamos:$6$hash1:19000:0:99999:7:::\n"
        );

        // Simulate new slot with default hash -> restore puts saved hash back
        let v2 = "root:!:19000:0:99999:7:::\nvamos:$6$default:19000:0:99999:7:::\n";
        fs::write(&shadow, v2).unwrap();
        persist_at(&shadow, &saved, &lock, true).unwrap();
        assert_eq!(fs::read_to_string(&shadow).unwrap(), v1);

        // Reject corrupt saved shadow with extra lines
        fs::write(&saved, "vamos:$6$hash1:19000:0:99999:7:::\nextra\n").unwrap();
        assert!(persist_at(&shadow, &saved, &lock, true).is_err());

        let _ = fs::remove_dir_all(&dir);
    }
}
