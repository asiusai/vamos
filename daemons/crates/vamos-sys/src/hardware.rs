//! CLI helper for VamOS `powerd` (`/run/vamos/powerd.sock`), replacing `/usr/lib/vamos/hardware.py`.

use std::io;
use std::os::unix::net::UnixStream;
use std::time::Duration;

use serde_json::json;
use vamos_ipc::{read_frame, write_frame};

const POWERD_SOCK: &str = "/run/vamos/powerd.sock";
const OP_GET_STATE: u16 = 0x0001;
const OP_SET_PROFILE: u16 = 0x0002;

#[repr(C)]
#[derive(Clone, Copy)]
struct PowerStateWire {
    sample_mono_ms: u64,
    cpu_temps: [f32; 8],
    gpu_temps: [f32; 2],
    dsp_temp: f32,
    ddr_temp: f32,
    max_temp: f32,
    voltage_mv: u32,
    current_ma: u32,
    fan_rpm: u16,
    fan_pct: u8,
    thermal_status: u8,
    ignition: u8,
    profile: u8,
    ssh_active: u8,
    busy: u8,
    serial_len: u8,
    serial: [u8; 23],
    _pad: [u8; 4],
}
const _: () = assert!(std::mem::size_of::<PowerStateWire>() == 104);

fn rpc(opcode: u16, payload: &[u8]) -> io::Result<Vec<u8>> {
    let mut stream = UnixStream::connect(POWERD_SOCK)?;
    stream.set_read_timeout(Some(Duration::from_secs(2)))?;
    stream.set_write_timeout(Some(Duration::from_secs(2)))?;
    write_frame(&mut stream, opcode, 0, payload)?;
    let mut resp = Vec::new();
    match read_frame(&mut stream, &mut resp)? {
        Some(_) => Ok(resp),
        None => Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "powerd closed connection",
        )),
    }
}

pub fn run(args: &[String]) -> i32 {
    let Some(cmd) = args.first().map(|s| s.as_str()) else {
        eprintln!("usage: vamos-hardware <power-save <on|idle|off|active|full|build>|status>");
        return 2;
    };
    match cmd {
        "power-save" => {
            let Some(state) = args.get(1).map(|s| s.as_str()) else {
                eprintln!("usage: vamos-hardware power-save <on|idle|off|active|full|build>");
                return 2;
            };
            let code: u8 = match state {
                "on" | "idle" => 0,
                "off" | "active" => 1,
                "full" | "build" => 2,
                _ => {
                    eprintln!("vamos-hardware: invalid power-save state '{state}'");
                    return 2;
                }
            };
            if let Err(e) = rpc(OP_SET_PROFILE, &[code]) {
                eprintln!("vamos-hardware: {e}");
                return 1;
            }
            0
        }
        "status" => match rpc(OP_GET_STATE, &[]) {
            Ok(raw) if raw.len() >= std::mem::size_of::<PowerStateWire>() => {
                let st: PowerStateWire =
                    unsafe { std::ptr::read_unaligned(raw.as_ptr() as *const PowerStateWire) };
                let slen = (st.serial_len as usize).min(23);
                let serial = String::from_utf8_lossy(&st.serial[..slen]).into_owned();
                let max_temp = (st.max_temp as f64 * 100.0).round() / 100.0;
                println!(
                    "{}",
                    json!({
                        "maxTempC": max_temp,
                        "voltageMv": st.voltage_mv,
                        "currentMa": st.current_ma,
                        "fanRpm": st.fan_rpm,
                        "fanPct": st.fan_pct,
                        "thermalStatus": st.thermal_status,
                        "ignition": st.ignition != 0,
                        "profile": st.profile,
                        "sshActive": st.ssh_active != 0,
                        "busy": st.busy != 0,
                        "serial": serial,
                    })
                );
                0
            }
            Ok(_) => {
                eprintln!("vamos-hardware: truncated powerd reply");
                1
            }
            Err(e) => {
                eprintln!("vamos-hardware: {e}");
                1
            }
        },
        _ => {
            eprintln!("vamos-hardware: unknown command '{cmd}'");
            2
        }
    }
}
