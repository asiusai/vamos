//! Update staging OverlayFS helper (`vamos-stack-overlay`: `mount`, `unmount`, `clean`).
//! Replaces `/usr/lib/vamos/stack_overlay.py` and `/usr/bin/vamos-stack-overlay`.

use std::ffi::{CStr, CString};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

use crate::util::lookup_user;

const DATA: &str = "/data";
const STAGING: &str = "safe_staging";
const STACK_USER: &str = "vamos";
const OVERLAY_MAGIC: u64 = 0x794C7630;

fn valid_folder_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    if bytes.is_empty() || bytes.len() > 100 || name == STAGING {
        return false;
    }
    bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|&b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

fn open_checked(
    parent: Option<i32>,
    name: &str,
    expected_uid: Option<u32>,
    o_path: bool,
) -> Result<OwnedFd, String> {
    let cname = CString::new(name).map_err(|_| format!("invalid name: {name}"))?;
    let flags = (if o_path { libc::O_PATH } else { libc::O_RDONLY })
        | libc::O_DIRECTORY
        | libc::O_NOFOLLOW
        | libc::O_CLOEXEC;
    let fd = match parent {
        Some(pfd) => unsafe { libc::openat(pfd, cname.as_ptr(), flags) },
        None => unsafe { libc::open(cname.as_ptr(), flags) },
    };
    if fd < 0 {
        return Err(format!("{name}: {}", io::Error::last_os_error()));
    }
    let owned = unsafe { OwnedFd::from_raw_fd(fd) };
    if let Some(uid) = expected_uid {
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstat(owned.as_raw_fd(), &mut st) } != 0 {
            return Err(format!("fstat {name}: {}", io::Error::last_os_error()));
        }
        if st.st_uid != uid {
            return Err(format!("{name} does not belong to user {STACK_USER}"));
        }
    }
    Ok(owned)
}

fn fs_type(fd: i32) -> Result<u64, String> {
    let mut sfs: libc::statfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstatfs(fd, &mut sfs) } != 0 {
        return Err(format!("fstatfs: {}", io::Error::last_os_error()));
    }
    Ok(sfs.f_type as u64)
}

fn rmtree_at(parent_fd: i32, name: &CStr) -> Result<(), String> {
    let fd = unsafe {
        libc::openat(
            parent_fd,
            name.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        let err = io::Error::last_os_error();
        if err.raw_os_error() == Some(libc::ENOENT) {
            return Ok(());
        }
        return Err(format!("openat {:?}: {err}", name));
    }
    let dir = unsafe { libc::fdopendir(fd) };
    if dir.is_null() {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(format!("fdopendir {:?}: {err}", name));
    }
    let mut children = Vec::new();
    loop {
        let ent = unsafe { libc::readdir(dir) };
        if ent.is_null() {
            break;
        }
        let cname = unsafe { CStr::from_ptr((*ent).d_name.as_ptr()) };
        let b = cname.to_bytes();
        if b == b"." || b == b".." {
            continue;
        }
        children.push(cname.to_owned());
    }
    let dfd = unsafe { libc::dirfd(dir) };
    let mut res = Ok(());
    for child in &children {
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstatat(dfd, child.as_ptr(), &mut st, libc::AT_SYMLINK_NOFOLLOW) } != 0 {
            res = Err(format!("fstatat {:?}: {}", child, io::Error::last_os_error()));
            break;
        }
        if (st.st_mode & libc::S_IFMT) == libc::S_IFDIR {
            if let Err(e) = rmtree_at(dfd, child) {
                res = Err(e);
                break;
            }
        } else if unsafe { libc::unlinkat(dfd, child.as_ptr(), 0) } != 0 {
            res = Err(format!("unlinkat {:?}: {}", child, io::Error::last_os_error()));
            break;
        }
    }
    unsafe { libc::closedir(dir) };
    res?;
    if unsafe { libc::unlinkat(parent_fd, name.as_ptr(), libc::AT_REMOVEDIR) } != 0 {
        return Err(format!("rmdir {:?}: {}", name, io::Error::last_os_error()));
    }
    Ok(())
}

struct Staging {
    uid: u32,
    data: OwnedFd,
    staging: OwnedFd,
}

impl Staging {
    fn open(data_path: &str) -> Result<Self, String> {
        let (uid, _) = lookup_user(STACK_USER).map_err(|e| format!("{e}"))?;
        let data = open_checked(None, data_path, Some(0), true)?;
        let staging = open_checked(Some(data.as_raw_fd()), STAGING, Some(uid), true)?;
        Ok(Self { uid, data, staging })
    }

    fn mounted(&self) -> Result<bool, String> {
        let merged = open_checked(Some(self.staging.as_raw_fd()), "merged", Some(self.uid), true)?;
        Ok(fs_type(merged.as_raw_fd())? == OVERLAY_MAGIC)
    }

    fn mount(&self, folder: &str) -> Result<(), String> {
        if !valid_folder_name(folder) {
            return Err(format!("invalid stack folder '{folder}'"));
        }
        if self.mounted()? {
            return Err("the staging overlay is already mounted".into());
        }
        let lower = open_checked(Some(self.data.as_raw_fd()), folder, Some(self.uid), true)?;
        let upper = open_checked(Some(self.staging.as_raw_fd()), "upper", Some(self.uid), true)?;
        let work = open_checked(Some(self.staging.as_raw_fd()), "metadata", Some(self.uid), true)?;
        let merged = open_checked(Some(self.staging.as_raw_fd()), "merged", Some(self.uid), true)?;

        let target = CString::new(format!("/proc/self/fd/{}", merged.as_raw_fd())).unwrap();
        let options = CString::new(format!(
            "lowerdir=/proc/self/fd/{},upperdir=/proc/self/fd/{},workdir=/proc/self/fd/{}",
            lower.as_raw_fd(),
            upper.as_raw_fd(),
            work.as_raw_fd(),
        ))
        .unwrap();

        let rc = unsafe {
            libc::mount(
                c"none".as_ptr(),
                target.as_ptr(),
                c"overlay".as_ptr(),
                0,
                options.as_ptr() as *const libc::c_void,
            )
        };
        if rc != 0 {
            return Err(format!("mount: {}", io::Error::last_os_error()));
        }

        // OverlayFS creates its work folder for root with mode 0. The program removes staging later.
        let work_dir = open_checked(Some(work.as_raw_fd()), ".", None, false)?;
        let inner = unsafe {
            libc::openat(
                work_dir.as_raw_fd(),
                c"work".as_ptr(),
                libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            )
        };
        if inner >= 0 {
            let rc = unsafe { libc::fchmod(inner, 0o755) };
            let err = io::Error::last_os_error();
            unsafe { libc::close(inner) };
            if rc != 0 {
                return Err(format!("fchmod work: {err}"));
            }
        }
        Ok(())
    }

    fn unmount(&self) -> Result<(), String> {
        let merged = open_checked(Some(self.staging.as_raw_fd()), "merged", Some(self.uid), true)?;
        if fs_type(merged.as_raw_fd())? != OVERLAY_MAGIC {
            return Ok(());
        }
        let target = CString::new(format!("/proc/self/fd/{}", merged.as_raw_fd())).unwrap();
        if unsafe { libc::umount2(target.as_ptr(), libc::MNT_DETACH) } != 0 {
            return Err(format!("umount: {}", io::Error::last_os_error()));
        }
        Ok(())
    }

    fn clean(&self) -> Result<(), String> {
        if self.mounted()? {
            return Err("unmount the staging overlay first".into());
        }
        let metadata = open_checked(Some(self.staging.as_raw_fd()), "metadata", Some(self.uid), false)?;
        rmtree_at(metadata.as_raw_fd(), c"work")
    }
}

pub fn run(args: &[String]) -> i32 {
    let Some(cmd) = args.first().map(String::as_str) else {
        eprintln!("usage: vamos-stack-overlay <mount <folder>|unmount|clean>");
        return 2;
    };
    let res = match cmd {
        "mount" => {
            if args.len() != 2 {
                eprintln!("usage: vamos-stack-overlay mount <folder>");
                return 2;
            }
            Staging::open(DATA).and_then(|s| s.mount(&args[1]))
        }
        "unmount" if args.len() == 1 => Staging::open(DATA).and_then(|s| s.unmount()),
        "clean" if args.len() == 1 => Staging::open(DATA).and_then(|s| s.clean()),
        _ => {
            eprintln!("usage: vamos-stack-overlay <mount <folder>|unmount|clean>");
            return 2;
        }
    };
    match res {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("vamos-stack-overlay: {e}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::ffi::OsStrExt;

    #[test]
    fn folder_validation_and_rmtree_at() {
        assert!(valid_folder_name("openpilot"));
        assert!(!valid_folder_name("safe_staging"));
        assert!(!valid_folder_name("../etc"));

        let root = std::env::temp_dir().join(format!("vamos-ovl-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("work/sub")).unwrap();
        fs::write(root.join("work/sub/a"), "x").unwrap();

        let croot = CString::new(root.as_os_str().as_bytes()).unwrap();
        let dfd = unsafe { libc::open(croot.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY) };
        assert!(dfd >= 0);
        rmtree_at(dfd, c"work").unwrap();
        assert!(!root.join("work").exists());
        // Calling again when absent succeeds
        rmtree_at(dfd, c"work").unwrap();
        unsafe { libc::close(dfd) };
        let _ = fs::remove_dir_all(&root);
    }
}
