//! `vamos-sys`: multi-call native Rust binary replacing VamOS boot, clock, cgroup, identity,
//! password, login, local-video, stack-overlay, stack-remove, hardware CLI, journalctl, and
//! usb-performance Python scripts.

mod boot_setup;
mod clock;
mod hardware;
mod identity;
mod journalctl;
mod local_video;
mod password;
mod physical_login;
mod resources;
mod stack_overlay;
mod stack_remove;
mod usb_perf;
mod util;
mod watchdog;

use std::path::Path;

fn dispatch(applet: &str, args: &[String]) -> i32 {
    match applet {
        "vamos-clock" | "clock" => clock::run(args),
        "vamos-resources" | "resources" => resources::run(args),
        "vamos-hardware" | "hardware" => hardware::run(args),
        "vamos-identity" | "identity" => identity::run(args),
        "persist-password" | "password" => password::run(args),
        "physical-login" | "physical_login" => physical_login::run(args),
        "boot-setup" | "boot_setup" => boot_setup::run(args),
        "vamos-boot-watchdog" | "boot-watchdog" | "watchdog" => watchdog::run(args),
        "stack-remove" => stack_remove::run(args),
        "vamos-stack-overlay" | "stack-overlay" => stack_overlay::run(args),
        "vamos-local-video" | "local-video" => local_video::run(args),
        "journalctl" => journalctl::run(args),
        "usb-performance" => usb_perf::run(args),
        other => {
            eprintln!("vamos-sys: unknown applet '{other}'");
            2
        }
    }
}

fn main() {
    let raw_args: Vec<String> = std::env::args().collect();
    let prog = raw_args
        .first()
        .and_then(|s| Path::new(s).file_name())
        .and_then(|s| s.to_str())
        .unwrap_or("vamos-sys");

    let code = if prog == "vamos-sys" {
        if raw_args.len() < 2 {
            eprintln!(
                "usage: vamos-sys <applet> [args...]\n\
                 applets: vamos-clock, vamos-resources, vamos-hardware, vamos-identity, \
                 persist-password, physical-login, boot-setup, vamos-boot-watchdog, \
                 stack-remove, vamos-stack-overlay, vamos-local-video, journalctl, usb-performance"
            );
            2
        } else {
            dispatch(&raw_args[1], &raw_args[2..])
        }
    } else {
        dispatch(prog, &raw_args[1..])
    };
    std::process::exit(code);
}
