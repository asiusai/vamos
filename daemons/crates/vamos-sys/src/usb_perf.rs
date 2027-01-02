//! Keep SuperSpeed USB host interrupts out of deep-idle wake latency (`usb-performance`).
//! Replaces `/usr/lib/vamos/usb-performance`.

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

const MAX_IDLE_LATENCY_US: i64 = 100;

struct UsbPerfPaths {
    sys: PathBuf,
    proc: PathBuf,
    run: PathBuf,
}

impl UsbPerfPaths {
    fn from_env() -> Self {
        Self {
            sys: PathBuf::from(
                std::env::var("VAMOS_USB_PERF_SYS").unwrap_or_else(|_| "/sys".to_string()),
            ),
            proc: PathBuf::from(
                std::env::var("VAMOS_USB_PERF_PROC").unwrap_or_else(|_| "/proc".to_string()),
            ),
            run: PathBuf::from(
                std::env::var("VAMOS_USB_PERF_RUN").unwrap_or_else(|_| "/run".to_string()),
            ),
        }
    }

    fn usb_devices(&self) -> PathBuf {
        self.sys.join("bus/usb/devices")
    }

    fn cpus(&self) -> PathBuf {
        self.sys.join("devices/system/cpu")
    }

    fn state(&self) -> PathBuf {
        self.run.join("vamos-usb-performance")
    }
}

fn read_trim(path: &Path) -> String {
    fs::read_to_string(path)
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

fn write_str(path: &Path, val: &str) -> bool {
    fs::write(path, val).is_ok()
}

fn bus_number(name: &str) -> Option<u32> {
    let rest = name.strip_prefix("usb")?;
    if !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit()) {
        rest.parse().ok()
    } else {
        None
    }
}

fn is_usb_device_name(name: &str) -> bool {
    let Some((bus, _)) = name.split_once('-') else {
        return false;
    };
    !bus.is_empty() && bus.bytes().all(|b| b.is_ascii_digit())
}

fn superspeed_controllers(p: &UsbPerfPaths) -> BTreeMap<PathBuf, String> {
    let mut controllers = BTreeMap::new();
    let Ok(rd) = fs::read_dir(p.usb_devices()) else {
        return controllers;
    };
    for entry in rd.flatten() {
        let name = entry.file_name();
        let Some(name_s) = name.to_str() else {
            continue;
        };
        if bus_number(name_s).is_none() {
            continue;
        }
        let root = entry.path();
        let Ok(speed) = read_trim(&root.join("speed")).parse::<i64>() else {
            continue;
        };
        if speed < 5000 {
            continue;
        }
        let Ok(resolved) = fs::canonicalize(&root) else {
            continue;
        };
        let Some(controller) = resolved.parent().map(Path::to_path_buf) else {
            continue;
        };
        let mut best: Option<(u32, String)> = None;
        if let Ok(crd) = fs::read_dir(&controller) {
            for cent in crd.flatten() {
                if let Some(cs) = cent.file_name().to_str() {
                    if let Some(num) = bus_number(cs) {
                        if best.as_ref().is_none_or(|(bn, _)| num < *bn) {
                            best = Some((num, cs.to_string()));
                        }
                    }
                }
            }
        }
        if let Some((_, root_name)) = best {
            controllers.insert(controller, root_name);
        }
    }
    controllers
}

fn active_superspeed_controllers(
    p: &UsbPerfPaths,
    removed_device: Option<&str>,
) -> HashSet<PathBuf> {
    let mut active = HashSet::new();
    let Ok(rd) = fs::read_dir(p.usb_devices()) else {
        return active;
    };
    for entry in rd.flatten() {
        let name = entry.file_name();
        let Some(name_s) = name.to_str() else {
            continue;
        };
        if !is_usb_device_name(name_s) {
            continue;
        }
        if let Some(rem) = removed_device {
            if name_s == rem || name_s.starts_with(&format!("{rem}.")) {
                continue;
            }
        }
        let dev_path = entry.path();
        let Ok(speed) = read_trim(&dev_path.join("speed")).parse::<i64>() else {
            continue;
        };
        if speed < 5000 {
            continue;
        }
        let Some(bus_str) = name_s.split('-').next() else {
            continue;
        };
        let Ok(bus) = bus_str.parse::<u32>() else {
            continue;
        };
        let root = p.usb_devices().join(format!("usb{bus}"));
        if let Ok(resolved) = fs::canonicalize(&root) {
            if let Some(controller) = resolved.parent() {
                active.insert(controller.to_path_buf());
            }
        }
    }
    active
}

fn irq_for_root(p: &UsbPerfPaths, root_name: &str) -> Option<u32> {
    let suffix = format!("xhci-hcd:{root_name}");
    let text = read_trim(&p.proc.join("interrupts"));
    for line in text.lines() {
        if line.trim_end().ends_with(&suffix) {
            let num_part = line.split(':').next()?.trim();
            return num_part.parse().ok();
        }
    }
    None
}

fn performance_cpu(p: &UsbPerfPaths) -> Option<u32> {
    let mut candidates: Vec<(u32, u32)> = Vec::new();
    let Ok(rd) = fs::read_dir(p.cpus()) else {
        return None;
    };
    for entry in rd.flatten() {
        let name = entry.file_name();
        let Some(name_s) = name.to_str() else {
            continue;
        };
        let Some(rest) = name_s.strip_prefix("cpu") else {
            continue;
        };
        if rest.is_empty() || !rest.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let Ok(cpu) = rest.parse::<u32>() else {
            continue;
        };
        let cp = entry.path();
        if read_trim(&cp.join("online")) == "0" {
            continue;
        }
        let cap_str = read_trim(&cp.join("cpu_capacity"));
        let cap = if cap_str.is_empty() {
            cpu
        } else {
            match cap_str.parse::<u32>() {
                Ok(c) => c,
                Err(_) => continue,
            }
        };
        candidates.push((cap, cpu));
    }
    candidates.sort();
    if candidates.is_empty() {
        return None;
    }
    let idx = if candidates.len() > 1 {
        candidates.len() - 2
    } else {
        candidates.len() - 1
    };
    Some(candidates[idx].1)
}

fn set_idle_latency(p: &UsbPerfPaths, cpu: u32, active: bool) {
    let idle_dir = p.cpus().join(format!("cpu{cpu}/cpuidle"));
    let Ok(rd) = fs::read_dir(idle_dir) else {
        return;
    };
    for entry in rd.flatten() {
        let name = entry.file_name();
        let Some(ns) = name.to_str() else {
            continue;
        };
        let Some(rest) = ns.strip_prefix("state") else {
            continue;
        };
        if rest.is_empty() || !rest.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let st_path = entry.path();
        let Ok(latency) = read_trim(&st_path.join("latency")).parse::<i64>() else {
            continue;
        };
        if latency > MAX_IDLE_LATENCY_US {
            write_str(&st_path.join("disable"), if active { "1" } else { "0" });
        }
    }
}

fn log_msg(msg: &str) {
    let _ = Command::new("logger")
        .args(["-t", "usb-performance", msg])
        .status();
}

fn run_with_paths(p: &UsbPerfPaths, args: &[String]) -> i32 {
    let removed_device = if args.len() >= 2 && args[0] == "remove" {
        Some(args[1].as_str())
    } else {
        None
    };

    let controllers = superspeed_controllers(p);
    let active_controllers = active_superspeed_controllers(p, removed_device);
    let cpu = performance_cpu(p);
    let previous = read_trim(&p.state());
    let previous_cpu = previous.parse::<u32>().ok();

    if controllers.is_empty() || cpu.is_none() {
        if let Some(prev) = previous_cpu {
            set_idle_latency(p, prev, false);
        }
        let _ = fs::remove_file(p.state());
        return 0;
    }
    let cpu = cpu.unwrap();

    let mut tuned_irqs = Vec::new();
    let online_str = {
        let s = read_trim(&p.cpus().join("online"));
        if s.is_empty() {
            "0".to_string()
        } else {
            s
        }
    };

    for (controller, root_name) in &controllers {
        let Some(irq) = irq_for_root(p, root_name) else {
            continue;
        };
        let is_active = active_controllers.contains(controller);
        let irq_path = p.proc.join(format!("irq/{irq}/smp_affinity_list"));
        if is_active {
            if write_str(&irq_path, &cpu.to_string()) {
                tuned_irqs.push(irq);
            }
        } else if !write_str(&irq_path, "0-1") {
            write_str(&irq_path, &online_str);
        }
    }

    let active = !tuned_irqs.is_empty();
    if let Some(prev) = previous_cpu {
        if !active || prev != cpu {
            set_idle_latency(p, prev, false);
        }
    }
    set_idle_latency(p, cpu, active);

    if active {
        let _ = fs::write(p.state(), cpu.to_string());
    } else {
        let _ = fs::remove_file(p.state());
    }

    let current = if active { cpu.to_string() } else { String::new() };
    if current != previous {
        let detail = if active {
            let irqs = tuned_irqs
                .iter()
                .map(|i| i.to_string())
                .collect::<Vec<_>>()
                .join(",");
            format!("CPU {cpu}, IRQs {irqs}")
        } else {
            "inactive".to_string()
        };
        log_msg(&detail);
    }
    0
}

pub fn run(args: &[String]) -> i32 {
    let p = UsbPerfPaths::from_env();
    run_with_paths(&p, args)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn tunes_and_restores_superspeed_irq_and_cpuidle() {
        let root = std::env::temp_dir().join(format!("vamos-usbperf-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let p = UsbPerfPaths {
            sys: root.join("sys"),
            proc: root.join("proc"),
            run: root.join("run"),
        };
        fs::create_dir_all(&p.run).unwrap();
        let ctrl = p.sys.join("devices/xhci0");
        fs::create_dir_all(ctrl.join("usb1")).unwrap();
        fs::create_dir_all(ctrl.join("usb2")).unwrap();
        fs::write(ctrl.join("usb1/speed"), "480\n").unwrap();
        fs::write(ctrl.join("usb2/speed"), "5000\n").unwrap();

        let bus = p.usb_devices();
        fs::create_dir_all(&bus).unwrap();
        symlink(ctrl.join("usb1"), bus.join("usb1")).unwrap();
        symlink(ctrl.join("usb2"), bus.join("usb2")).unwrap();
        fs::create_dir_all(bus.join("2-1")).unwrap();
        fs::write(bus.join("2-1/speed"), "5000\n").unwrap();

        for (cpu, cap) in [(0, 400), (6, 900), (7, 1024)] {
            let cdir = p.cpus().join(format!("cpu{cpu}"));
            fs::create_dir_all(cdir.join("cpuidle/state0")).unwrap();
            fs::create_dir_all(cdir.join("cpuidle/state1")).unwrap();
            fs::write(cdir.join("online"), "1\n").unwrap();
            fs::write(cdir.join("cpu_capacity"), format!("{cap}\n")).unwrap();
            fs::write(cdir.join("cpuidle/state0/latency"), "10\n").unwrap();
            fs::write(cdir.join("cpuidle/state0/disable"), "0\n").unwrap();
            fs::write(cdir.join("cpuidle/state1/latency"), "500\n").unwrap();
            fs::write(cdir.join("cpuidle/state1/disable"), "0\n").unwrap();
        }
        fs::write(p.cpus().join("online"), "0,6,7\n").unwrap();

        fs::create_dir_all(p.proc.join("irq/88")).unwrap();
        fs::write(p.proc.join("irq/88/smp_affinity_list"), "0-1").unwrap();
        fs::write(
            p.proc.join("interrupts"),
            " 88: 0 0 GICv3 100 Level xhci-hcd:usb1\n",
        )
        .unwrap();

        // Add -> picks second-fastest CPU (6), pins IRQ 88, disables deep idle state1
        assert_eq!(run_with_paths(&p, &["add".into(), "2-1".into()]), 0);
        assert_eq!(fs::read_to_string(p.proc.join("irq/88/smp_affinity_list")).unwrap(), "6");
        assert_eq!(fs::read_to_string(p.cpus().join("cpu6/cpuidle/state0/disable")).unwrap().trim(), "0");
        assert_eq!(fs::read_to_string(p.cpus().join("cpu6/cpuidle/state1/disable")).unwrap().trim(), "1");
        assert_eq!(fs::read_to_string(p.state()).unwrap(), "6");

        // Remove -> restores IRQ 88 to 0-1 and re-enables state1
        assert_eq!(run_with_paths(&p, &["remove".into(), "2-1".into()]), 0);
        assert_eq!(fs::read_to_string(p.proc.join("irq/88/smp_affinity_list")).unwrap(), "0-1");
        assert_eq!(fs::read_to_string(p.cpus().join("cpu6/cpuidle/state1/disable")).unwrap().trim(), "0");
        assert!(!p.state().exists());

        let _ = fs::remove_dir_all(&root);
    }
}
