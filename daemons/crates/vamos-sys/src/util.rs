use std::ffi::CString;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;

pub struct FileLock(File);

impl FileLock {
    pub fn lock(path: &Path, nonblocking: bool) -> io::Result<Self> {
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let f = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .mode(0o600)
            .open(path)?;
        let op = if nonblocking {
            libc::LOCK_EX | libc::LOCK_NB
        } else {
            libc::LOCK_EX
        };
        let rc = unsafe { libc::flock(f.as_raw_fd(), op) };
        if rc != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self(f))
    }
}

impl Drop for FileLock {
    fn drop(&mut self) {
        unsafe {
            libc::flock(self.0.as_raw_fd(), libc::LOCK_UN);
        }
    }
}

pub fn atomic_write_bytes(
    path: &Path,
    data: &[u8],
    mode: u32,
    uid_gid: Option<(u32, u32)>,
    fsync_persist: bool,
) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "path has no parent"))?;
    fs::create_dir_all(parent)?;
    let fname = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("tmp");
    let pid = std::process::id();
    let mut rnd = [0u8; 4];
    let _ = getrandom::getrandom(&mut rnd);
    let tmp_name = format!(
        ".{fname}.{pid}.{:02x}{:02x}{:02x}{:02x}.tmp",
        rnd[0], rnd[1], rnd[2], rnd[3]
    );
    let tmp_path = parent.join(tmp_name);

    let write_res = (|| -> io::Result<()> {
        let mut f = OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(mode)
            .open(&tmp_path)?;
        unsafe {
            if libc::fchmod(f.as_raw_fd(), mode as libc::mode_t) != 0 {
                return Err(io::Error::last_os_error());
            }
            if let Some((u, g)) = uid_gid {
                if libc::fchown(f.as_raw_fd(), u, g) != 0 {
                    return Err(io::Error::last_os_error());
                }
            }
        }
        f.write_all(data)?;
        f.flush()?;
        if fsync_persist {
            f.sync_all()?;
        }
        drop(f);
        fs::rename(&tmp_path, path)?;
        if fsync_persist {
            let cparent = CString::new(parent.as_os_str().as_bytes())
                .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid parent path"))?;
            let dfd = unsafe { libc::open(cparent.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC) };
            if dfd >= 0 {
                unsafe {
                    libc::fsync(dfd);
                    libc::close(dfd);
                }
            }
        }
        Ok(())
    })();

    if write_res.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    write_res
}

pub fn touch_file(path: &Path, mode: u32) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let f = OpenOptions::new()
        .create(true)
        .write(true)
        .mode(mode)
        .open(path)?;
    drop(f);
    fs::set_permissions(path, fs::Permissions::from_mode(mode))
}

pub fn is_mountpoint(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    let Some(parent) = path.parent() else {
        return true;
    };
    let Ok(pmeta) = fs::symlink_metadata(parent) else {
        return false;
    };
    meta.dev() != pmeta.dev() || meta.ino() == pmeta.ino()
}

pub fn lookup_user(name: &str) -> io::Result<(u32, u32)> {
    let cname = CString::new(name)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid user name"))?;
    unsafe {
        let pw = libc::getpwnam(cname.as_ptr());
        if pw.is_null() {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("user not found: {name}"),
            ));
        }
        Ok(((*pw).pw_uid, (*pw).pw_gid))
    }
}

pub fn lookup_group(name: &str) -> io::Result<u32> {
    let cname = CString::new(name)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid group name"))?;
    unsafe {
        let gr = libc::getgrnam(cname.as_ptr());
        if gr.is_null() {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("group not found: {name}"),
            ));
        }
        Ok((*gr).gr_gid)
    }
}

pub fn lchown_path(path: &Path, uid: u32, gid: u32) -> io::Result<()> {
    let cpath = CString::new(path.as_os_str().as_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid path"))?;
    let rc = unsafe { libc::lchown(cpath.as_ptr(), uid, gid) };
    if rc != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

pub fn chown_path(path: &Path, uid: u32, gid: u32) -> io::Result<()> {
    let cpath = CString::new(path.as_os_str().as_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid path"))?;
    let rc = unsafe { libc::chown(cpath.as_ptr(), uid, gid) };
    if rc != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

pub fn sh_quote(s: &str) -> String {
    if !s.is_empty()
        && s.bytes().all(|b| {
            b.is_ascii_alphanumeric() || matches!(b, b'_' | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-')
        })
    {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len() + 2);
    out.push('\'');
    for ch in s.chars() {
        if ch == '\'' {
            out.push_str("'\"'\"'");
        } else {
            out.push(ch);
        }
    }
    out.push('\'');
    out
}

pub fn realtime_s() -> f64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    unsafe {
        libc::clock_gettime(libc::CLOCK_REALTIME, &mut ts);
    }
    ts.tv_sec as f64 + (ts.tv_nsec as f64) * 1e-9
}
