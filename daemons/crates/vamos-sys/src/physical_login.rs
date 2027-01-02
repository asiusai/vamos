//! Apply the manual default USB/UART password setting (`physical-login`).
//! Replaces `/usr/lib/vamos/physical_login.py`.

use std::fs::{self, File};
use std::io::Read;
use std::path::Path;
use std::process::Command;

use crate::util::{atomic_write_bytes, touch_file};

const PARAM: &str = "/data/vamos/settings/PhysicalPasswordLogin";
const POLICY: &str = "/run/vamos-physical-ssh.conf";
const UART_ENABLED: &str = "/run/vamos-physical-login-enabled";

pub fn enabled_at(param: &Path) -> bool {
    match File::open(param) {
        Ok(mut f) => {
            let mut buf = [0u8; 2];
            match f.read(&mut buf) {
                Ok(n) => &buf[..n] == b"1",
                Err(_) => false,
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => true,
        Err(_) => false,
    }
}

pub fn apply_at(param: &Path, policy: &Path, uart_enabled: &Path) -> std::io::Result<bool> {
    let allow = enabled_at(param);
    let content: &[u8] = if allow {
        b"PasswordAuthentication yes\n"
    } else {
        b"PasswordAuthentication no\n"
    };
    if let Ok(existing) = fs::read(policy) {
        if existing == content && uart_enabled.exists() == allow {
            return Ok(false);
        }
    }
    atomic_write_bytes(policy, content, 0o644, None, false)?;
    if allow {
        touch_file(uart_enabled, 0o600)?;
    } else {
        let _ = fs::remove_file(uart_enabled);
    }
    Ok(true)
}

pub fn run(args: &[String]) -> i32 {
    let mut reload = false;
    for a in args {
        match a.as_str() {
            "--reload" => reload = true,
            other => {
                eprintln!("physical-login: unknown argument '{other}'");
                return 2;
            }
        }
    }
    if unsafe { libc::geteuid() } != 0 {
        eprintln!("Root is required to apply the login policy");
        return 1;
    }
    let changed = match apply_at(Path::new(PARAM), Path::new(POLICY), Path::new(UART_ENABLED)) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("physical-login: {e}");
            return 1;
        }
    };
    if changed && reload {
        for (service, action) in [
            ("sshd", "hup"),
            ("agetty-ttyMSM0", "restart"),
            ("agetty-ttyAMA0", "restart"),
        ] {
            let svc_path = Path::new("/var/service").join(service);
            if svc_path.exists() {
                match Command::new("sv").args([action, &svc_path.to_string_lossy()]).status() {
                    Ok(st) if st.success() => {}
                    Ok(st) => {
                        eprintln!("physical-login: sv {action} {service} exited {st}");
                        return 1;
                    }
                    Err(e) => {
                        eprintln!("physical-login: sv {action} {service} failed: {e}");
                        return 1;
                    }
                }
            }
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn toggle_and_idempotency() {
        let dir = std::env::temp_dir().join(format!("vamos-pl-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let param = dir.join("PhysicalPasswordLogin");
        let policy = dir.join("ssh.conf");
        let uart = dir.join("uart");

        // Missing file defaults to enabled
        assert!(enabled_at(&param));
        assert!(apply_at(&param, &policy, &uart).unwrap());
        assert_eq!(fs::read_to_string(&policy).unwrap(), "PasswordAuthentication yes\n");
        assert!(uart.exists());
        assert!(!apply_at(&param, &policy, &uart).unwrap());

        // Disable
        fs::write(&param, "0").unwrap();
        assert!(!enabled_at(&param));
        assert!(apply_at(&param, &policy, &uart).unwrap());
        assert_eq!(fs::read_to_string(&policy).unwrap(), "PasswordAuthentication no\n");
        assert!(!uart.exists());
        assert!(!apply_at(&param, &policy, &uart).unwrap());

        // Corrupt value -> disabled
        fs::write(&param, "10").unwrap();
        assert!(!enabled_at(&param));

        // Re-enable
        fs::write(&param, "1").unwrap();
        assert!(enabled_at(&param));
        assert!(apply_at(&param, &policy, &uart).unwrap());
        assert!(uart.exists());

        let _ = fs::remove_dir_all(&dir);
    }
}
