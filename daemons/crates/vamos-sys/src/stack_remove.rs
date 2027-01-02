//! Remove a non-reserved stack entry in `/data` on behalf of `vamosd` (`stack-remove`).
//! Replaces `/usr/lib/vamos/stack_remove.py` and `/usr/lib/vamos/stack-remove`.

use std::ffi::{CStr, CString};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

const DATA: &str = "/data";

const RESERVED: &[&str] = &[
    "github-runner",
    "gnss",
    "launch.sh",
    "log",
    "lost+found",
    "media",
    "params",
    "persist",
    "safe_staging",
    "scons_cache",
    "ssh",
    "stats",
    "tmp",
    "vamos",
];

pub fn is_valid_stack_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    if bytes.is_empty() || bytes.len() > 100 {
        return false;
    }
    if !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    if !bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    {
        return false;
    }
    !RESERVED.contains(&name)
}

fn rmtree_one_fs(parent_fd: i32, name: &CStr, root_dev: libc::dev_t) -> Result<(), String> {
    let fd = unsafe {
        libc::openat(
            parent_fd,
            name.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(format!(
            "openat {:?}: {}",
            name,
            io::Error::last_os_error()
        ));
    }

    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstat(fd, &mut st) } != 0 {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(format!("fstat {:?}: {err}", name));
    }
    if st.st_dev != root_dev {
        unsafe { libc::close(fd) };
        return Err(format!(
            "Refusing to cross filesystem boundary at {:?}",
            name
        ));
    }

    let dir = unsafe { libc::fdopendir(fd) };
    if dir.is_null() {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(format!("fdopendir {:?}: {err}", name));
    }

    let mut children: Vec<CString> = Vec::new();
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
    let mut res: Result<(), String> = Ok(());
    for child in &children {
        let mut cst: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstatat(dfd, child.as_ptr(), &mut cst, libc::AT_SYMLINK_NOFOLLOW) } != 0 {
            res = Err(format!(
                "fstatat {:?}: {}",
                child,
                io::Error::last_os_error()
            ));
            break;
        }
        let ftype = cst.st_mode & libc::S_IFMT;
        if ftype == libc::S_IFDIR {
            if let Err(e) = rmtree_one_fs(dfd, child, root_dev) {
                res = Err(e);
                break;
            }
        } else if unsafe { libc::unlinkat(dfd, child.as_ptr(), 0) } != 0 {
            res = Err(format!(
                "unlinkat {:?}: {}",
                child,
                io::Error::last_os_error()
            ));
            break;
        }
    }

    unsafe { libc::closedir(dir) };
    res?;

    if unsafe { libc::unlinkat(parent_fd, name.as_ptr(), libc::AT_REMOVEDIR) } != 0 {
        return Err(format!(
            "rmdir {:?}: {}",
            name,
            io::Error::last_os_error()
        ));
    }
    Ok(())
}

pub fn remove_stack_entry(name: &str, data_dir: &Path) -> Result<bool, String> {
    if !is_valid_stack_name(name) {
        return Err(format!(
            "Refusing to remove reserved or invalid /data entry: '{name}'"
        ));
    }
    let cdata =
        CString::new(data_dir.as_os_str().as_bytes()).map_err(|_| "invalid data path".to_string())?;
    let cname = CString::new(name).map_err(|_| "invalid entry name".to_string())?;

    let data_fd = unsafe {
        libc::open(
            cdata.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if data_fd < 0 {
        return Err(format!(
            "open {}: {}",
            data_dir.display(),
            io::Error::last_os_error()
        ));
    }

    let res = (|| -> Result<bool, String> {
        let mut data_st: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstat(data_fd, &mut data_st) } != 0 {
            return Err(format!("fstat data: {}", io::Error::last_os_error()));
        }
        let data_dev = data_st.st_dev;

        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstatat(data_fd, cname.as_ptr(), &mut st, libc::AT_SYMLINK_NOFOLLOW) }
            != 0
        {
            let err = io::Error::last_os_error();
            if err.raw_os_error() == Some(libc::ENOENT) {
                return Ok(false);
            }
            return Err(format!("lstat {name}: {err}"));
        }

        let ftype = st.st_mode & libc::S_IFMT;
        if ftype != libc::S_IFDIR {
            if unsafe { libc::unlinkat(data_fd, cname.as_ptr(), 0) } != 0 {
                return Err(format!("unlink {name}: {}", io::Error::last_os_error()));
            }
            return Ok(true);
        }
        if st.st_dev != data_dev {
            return Err(format!("/data/{name} is on a different filesystem"));
        }
        rmtree_one_fs(data_fd, &cname, data_dev)?;
        Ok(true)
    })();

    unsafe { libc::close(data_fd) };
    res
}

pub fn run(args: &[String]) -> i32 {
    if args.len() != 1 {
        eprintln!("usage: stack-remove <name>");
        return 2;
    }
    match remove_stack_entry(&args[0], Path::new(DATA)) {
        Ok(_) => 0,
        Err(e) => {
            eprintln!("stack-remove: {e}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::symlink;

    #[test]
    fn name_validation_and_safe_removal() {
        assert!(is_valid_stack_name("openpilot"));
        assert!(is_valid_stack_name("my_stack-1.2"));
        assert!(!is_valid_stack_name("vamos"));
        assert!(!is_valid_stack_name("safe_staging"));
        assert!(!is_valid_stack_name(".."));
        assert!(!is_valid_stack_name(".hidden"));
        assert!(!is_valid_stack_name("a/b"));

        let root = std::env::temp_dir().join(format!("vamos-srm-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let data = root.join("data");
        let outside = root.join("outside");
        fs::create_dir_all(data.join("openpilot/sub")).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("keep.txt"), "safe").unwrap();
        fs::write(data.join("openpilot/sub/file.txt"), "rm").unwrap();
        symlink(&outside, data.join("openpilot/escape_link")).unwrap();

        assert_eq!(remove_stack_entry("openpilot", &data).unwrap(), true);
        assert!(!data.join("openpilot").exists());
        assert!(outside.join("keep.txt").exists());
        assert_eq!(remove_stack_entry("openpilot", &data).unwrap(), false);
        assert!(remove_stack_entry("vamos", &data).is_err());

        let _ = fs::remove_dir_all(&root);
    }
}
