//! Runit resource policy using the native cgroup v2 hierarchy (`vamos-resources`).
//! Replaces `/usr/lib/vamos/resources.py`.

use std::collections::BTreeSet;
use std::ffi::CString;
use std::fs;
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use crate::util::{sh_quote, touch_file};

pub const DEFAULT_CGROUP: &str = "/sys/fs/cgroup";
pub const DEFAULT_PROC: &str = "/proc";
pub const DEFAULT_READY: &str = "/run/vamos-resources-ready";
pub const DEFAULT_ERROR: &str = "/run/vamos-resources-error";
const TOOL: &str = "/usr/bin/vamos-resources";
const IONICE: &str = "ionice";

const CONTROLLERS: &[&str] = &["cpu", "cpuset", "memory", "pids"];
const BACKGROUND: &[(&str, &str)] = &[
    ("cpuset.cpus", "0-1"),
    ("cpu.weight", "6"),
    ("memory.max", "536870912"), // 512 MiB
    ("memory.swap.max", "0"),
    ("pids.max", "512"),
];
const SERVICE: &[(&str, &str)] = &[
    ("memory.max", "134217728"), // 128 MiB
    ("memory.oom.group", "1"),
    ("pids.max", "128"),
];
const UNLIMITED: &[&str] = &[
    "stack",
    "vamosd",
    "github-runner",
    "agetty-ttyMSM0",
    "agetty-ttyAMA0",
    "vamos-boot-commit",
    "vamos-hypervisor-reboot",
    "vamos-boot-firmware",
    "mcud",
    "powerd",
    "lightd",
    "audiod",
    "gnssd",
    "imud",
    "camd",
    "encd",
];

pub struct ResourcePaths {
    pub cgroup: PathBuf,
    pub proc: PathBuf,
    pub ready: PathBuf,
    pub error: PathBuf,
}

impl Default for ResourcePaths {
    fn default() -> Self {
        Self {
            cgroup: PathBuf::from(DEFAULT_CGROUP),
            proc: PathBuf::from(DEFAULT_PROC),
            ready: PathBuf::from(DEFAULT_READY),
            error: PathBuf::from(DEFAULT_ERROR),
        }
    }
}

fn configure(path: &Path, values: &[(&str, &str)]) -> io::Result<()> {
    fs::create_dir_all(path)?;
    for (k, v) in values {
        fs::write(path.join(k), v)?;
    }
    Ok(())
}

fn enable_controllers(path: &Path) -> io::Result<()> {
    let text = fs::read_to_string(path.join("cgroup.controllers"))?;
    let available: BTreeSet<&str> = text.split_whitespace().collect();
    let missing: Vec<&str> = CONTROLLERS
        .iter()
        .copied()
        .filter(|c| !available.contains(c))
        .collect();
    if !missing.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            format!("missing cgroup v2 controllers: {:?}", missing),
        ));
    }
    let val = CONTROLLERS
        .iter()
        .map(|c| format!("+{c}"))
        .collect::<Vec<_>>()
        .join(" ");
    fs::write(path.join("cgroup.subtree_control"), val)
}

pub fn initialize_at(p: &ResourcePaths) -> io::Result<()> {
    let _ = fs::remove_file(&p.ready);
    let _ = fs::remove_file(&p.error);

    enable_controllers(&p.cgroup)?;
    let background = p.cgroup.join("background");
    configure(&background, BACKGROUND)?;
    enable_controllers(&background)?;
    for name in ["workload", "interactive", "stack"] {
        configure(
            &p.cgroup.join(name),
            &[("cpuset.cpus", ""), ("cpu.weight", "100")],
        )?;
    }

    fs::write(p.proc.join("irq/default_smp_affinity"), "3")?;
    if let Ok(entries) = fs::read_dir(p.proc.join("irq")) {
        for entry in entries.flatten() {
            let name = entry.file_name();
            let s = name.to_string_lossy();
            if s.bytes().all(|b| b.is_ascii_digit()) {
                let aff = entry.path().join("smp_affinity");
                if let Err(e) = fs::write(&aff, "3") {
                    let raw = e.raw_os_error().unwrap_or(0);
                    if !matches!(raw, libc::EIO | libc::EINVAL | libc::EPERM | libc::ENOENT) {
                        return Err(e);
                    }
                }
            }
        }
    }
    touch_file(&p.ready, 0o644)
}

pub fn healthy_at(p: &ResourcePaths) -> io::Result<()> {
    if !p.ready.exists() || p.error.exists() {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            "resource policy is not ready; see /run/vamos-resources-error",
        ));
    }
    let text = fs::read_to_string(p.cgroup.join("cgroup.subtree_control"))?;
    let enabled: BTreeSet<&str> = text.split_whitespace().collect();
    if !CONTROLLERS.iter().all(|c| enabled.contains(c)) {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            "resource controllers are disabled",
        ));
    }
    for (k, v) in BACKGROUND {
        let got = fs::read_to_string(p.cgroup.join("background").join(k))?;
        if got.trim() != *v {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                format!("background policy changed: {k}"),
            ));
        }
    }
    Ok(())
}

fn valid_service_name(name: &str) -> bool {
    let base = name.strip_suffix(".log").unwrap_or(name);
    !base.is_empty()
        && base
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

pub fn service_group_at(p: &ResourcePaths, name: &str) -> io::Result<PathBuf> {
    if !valid_service_name(name) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid service name",
        ));
    }
    let base = name.strip_suffix(".log").unwrap_or(name);
    if UNLIMITED.contains(&base) {
        return Ok(p.cgroup.join("workload"));
    }
    let group = p.cgroup.join("background").join(name);
    configure(&group, SERVICE)?;
    Ok(group)
}

fn set_ioprio(pid: i32, background: bool) -> io::Result<()> {
    // Linux ioprio_set(IOPRIO_WHO_PROCESS=1, pid, (class << 13) | data)
    // class 3 = IOPRIO_CLASS_IDLE (data 0); class 2 = IOPRIO_CLASS_BE (data 4)
    let ioprio: libc::c_int = if background {
        (3 << 13) | 0
    } else {
        (2 << 13) | 4
    };
    let rc = unsafe { libc::syscall(libc::SYS_ioprio_set, 1 as libc::c_int, pid, ioprio) };
    if rc != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn enter_at(p: &ResourcePaths, group: &Path, pid: i32, background: bool, protect: bool) -> io::Result<()> {
    fs::write(group.join("cgroup.procs"), pid.to_string())?;
    set_ioprio(pid, background)?;
    fs::write(
        p.proc.join(pid.to_string()).join("oom_score_adj"),
        if protect { "-500" } else { "0" },
    )
}

fn build_wrapper(p: &ResourcePaths, name: &str, group: &Path, original: &Path) -> String {
    let background = group.parent().and_then(|d| d.file_name()).and_then(|s| s.to_str()) == Some("background");
    let mut checks = Vec::new();
    for c in CONTROLLERS {
        checks.push(format!("enabled {c}"));
    }
    for (k, v) in BACKGROUND {
        let fp = p.cgroup.join("background").join(k);
        checks.push(format!(
            "same {} {}",
            sh_quote(&fp.to_string_lossy()),
            sh_quote(v)
        ));
    }
    let ionice_cmd = if background {
        format!("{IONICE} -c 3")
    } else {
        format!("{IONICE} -c 2 -n 4")
    };
    format!(
        "#!/bin/sh\n\
         # Written by vamos-resources prepare.\n\
         same() {{ value=; read -r value < \"$1\" || [ -n \"$value\" ] || return 1; [ \"$value\" = \"$2\" ]; }}\n\
         enabled() {{ case \" $controllers \" in *\" $1 \"*) return 0 ;; esac; return 1; }}\n\
         if [ -e {ready} ] && [ ! -e {error} ] && [ -d {group} ] &&\n\
            read -r controllers < {cgroup}/cgroup.subtree_control &&\n\
            {checks} &&\n\
            ( echo $$ > {group}/cgroup.procs ) 2>/dev/null &&\n\
            {ionice} -p $$ &&\n\
            echo 0 2>/dev/null > {proc}/$$/oom_score_adj; then\n\
           exec {original} \"$@\"\n\
         fi\n\
         exec {tool} service {name} {original} \"$@\"\n",
        ready = sh_quote(&p.ready.to_string_lossy()),
        error = sh_quote(&p.error.to_string_lossy()),
        group = sh_quote(&group.to_string_lossy()),
        cgroup = sh_quote(&p.cgroup.to_string_lossy()),
        checks = checks.join(" &&\n   "),
        ionice = ionice_cmd,
        proc = sh_quote(&p.proc.to_string_lossy()),
        original = sh_quote(&original.to_string_lossy()),
        tool = sh_quote(TOOL),
        name = sh_quote(name),
    )
}

pub fn prepare_at(p: &ResourcePaths, directory: &Path) -> io::Result<()> {
    let mut entries: Vec<PathBuf> = fs::read_dir(directory)?
        .flatten()
        .map(|e| e.path())
        .collect();
    entries.sort();

    for service in entries {
        if !service.is_dir() {
            continue;
        }
        let Some(svc_name) = service.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        let pairs = [
            (service.clone(), svc_name.to_string()),
            (service.join("log"), format!("{svc_name}.log")),
        ];
        for (folder, name) in pairs {
            let run = folder.join("run");
            let original = folder.join("run-service");
            if !run.is_file() || original.exists() {
                continue;
            }
            let group = service_group_at(p, &name)?;
            fs::rename(&run, &original)?;
            fs::write(&run, build_wrapper(p, &name, &group, &original))?;
            fs::set_permissions(&run, fs::Permissions::from_mode(0o755))?;
        }
    }
    Ok(())
}

pub fn prepare_default(directory: &Path) -> io::Result<()> {
    prepare_at(&ResourcePaths::default(), directory)
}

fn record_failure(p: &ResourcePaths, msg: &str) {
    let line = format!("vamos-resources: {msg}");
    eprintln!("{line}");
    let _ = fs::write(&p.error, format!("{line}\n"));
    let _ = fs::remove_file(&p.ready);
}

fn exec_command(cmd: &[String]) -> ! {
    let c_args: Vec<CString> = cmd
        .iter()
        .map(|s| CString::new(s.as_bytes()).unwrap_or_else(|_| CString::new("").unwrap()))
        .collect();
    let mut ptrs: Vec<*const libc::c_char> = c_args.iter().map(|s| s.as_ptr()).collect();
    ptrs.push(std::ptr::null());
    unsafe {
        libc::execvp(ptrs[0], ptrs.as_ptr());
    }
    let err = io::Error::last_os_error();
    eprintln!("vamos-resources: exec {} failed: {err}", cmd[0]);
    std::process::exit(127);
}

pub fn run(args: &[String]) -> i32 {
    let Some(action) = args.first().map(|s| s.as_str()) else {
        eprintln!("usage: vamos-resources <initialize|health|pam-session|prepare|service|stack>");
        return 2;
    };
    let p = ResourcePaths::default();
    let mut exec_after: Option<&[String]> = None;

    let res: io::Result<()> = match action {
        "initialize" => initialize_at(&p),
        "health" => healthy_at(&p),
        "prepare" => {
            if args.len() < 2 {
                eprintln!("usage: vamos-resources prepare <directory>");
                return 2;
            }
            prepare_at(&p, Path::new(&args[1]))
        }
        "pam-session" => {
            let ptype = std::env::var("PAM_TYPE").unwrap_or_default();
            let psvc = std::env::var("PAM_SERVICE").unwrap_or_default();
            if ptype == "open_session" && (psvc == "sshd" || psvc == "login") {
                healthy_at(&p).and_then(|_| {
                    let ppid = unsafe { libc::getppid() };
                    enter_at(&p, &p.cgroup.join("interactive"), ppid, false, false)
                })
            } else {
                Ok(())
            }
        }
        "service" => {
            if args.len() < 3 {
                eprintln!("usage: vamos-resources service <name> <command...>");
                return 2;
            }
            exec_after = Some(&args[2..]);
            healthy_at(&p).and_then(|_| {
                let group = service_group_at(&p, &args[1])?;
                let bg = group.parent().and_then(|d| d.file_name()).and_then(|s| s.to_str()) == Some("background");
                enter_at(&p, &group, std::process::id() as i32, bg, false)
            })
        }
        "stack" => {
            if args.len() < 2 {
                eprintln!("usage: vamos-resources stack <command...>");
                return 2;
            }
            exec_after = Some(&args[1..]);
            healthy_at(&p).and_then(|_| {
                enter_at(&p, &p.cgroup.join("stack"), std::process::id() as i32, false, true)
            })
        }
        _ => {
            eprintln!("vamos-resources: unknown action '{action}'");
            return 2;
        }
    };

    if let Err(e) = res {
        record_failure(&p, &e.to_string());
        if action != "service" && action != "pam-session" {
            return 1;
        }
    }
    if let Some(cmd) = exec_after {
        exec_command(cmd);
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn initialize_prepare_and_health_cycle() {
        let root = std::env::temp_dir().join(format!("vamos-res-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let p = ResourcePaths {
            cgroup: root.join("cg"),
            proc: root.join("proc"),
            ready: root.join("ready"),
            error: root.join("error"),
        };
        fs::create_dir_all(&p.cgroup).unwrap();
        fs::create_dir_all(p.cgroup.join("background")).unwrap();
        fs::create_dir_all(p.proc.join("irq/42")).unwrap();
        fs::write(p.cgroup.join("cgroup.controllers"), "cpuset cpu io memory pids\n").unwrap();
        fs::write(p.cgroup.join("background/cgroup.controllers"), "cpuset cpu memory pids\n").unwrap();

        initialize_at(&p).unwrap();
        assert!(p.ready.exists());
        assert!(!p.error.exists());
        assert_eq!(fs::read_to_string(p.proc.join("irq/default_smp_affinity")).unwrap(), "3");
        assert_eq!(fs::read_to_string(p.proc.join("irq/42/smp_affinity")).unwrap(), "3");

        // Emulate kernel reflecting subtree_control without leading '+'
        fs::write(p.cgroup.join("cgroup.subtree_control"), "cpuset cpu memory pids\n").unwrap();
        healthy_at(&p).unwrap();

        let svcs = root.join("sv");
        fs::create_dir_all(svcs.join("chronyd/log")).unwrap();
        fs::create_dir_all(svcs.join("mcud")).unwrap();
        fs::write(svcs.join("chronyd/run"), "#!/bin/sh\necho chrony\n").unwrap();
        fs::write(svcs.join("chronyd/log/run"), "#!/bin/sh\necho log\n").unwrap();
        fs::write(svcs.join("mcud/run"), "#!/bin/sh\necho mcud\n").unwrap();

        prepare_at(&p, &svcs).unwrap();
        assert!(svcs.join("chronyd/run-service").exists());
        assert!(p.cgroup.join("background/chronyd/memory.max").exists());
        assert!(p.cgroup.join("background/chronyd.log/memory.max").exists());
        assert!(!p.cgroup.join("background/mcud").exists());
        let mcud_wrap = fs::read_to_string(svcs.join("mcud/run")).unwrap();
        assert!(mcud_wrap.contains("/workload/cgroup.procs"));

        assert!(service_group_at(&p, "../bad").is_err());
        let _ = fs::remove_dir_all(&root);
    }
}
