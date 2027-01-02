//! Typed VamOS settings (`/data/vamos/settings/<Key>`, runtime `/run/vamos/vamosd/settings/<Key>`),
//! atomic writes, service host validation, hostname sync, and device type.

use std::fs;
use std::io::{self, Write};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::Value;
use url::Url;

pub const DEFAULT_API_HOST: &str = "https://api.asius.ai";
pub const DEFAULT_DEVICE_NAME: &str = "Asius v0";
pub const READABLE_SETTINGS: &[&str] = &[
    "ApiHost",
    "AppTerminalEnabled",
    "DeviceName",
    "GithubSshKeys",
    "GithubUsername",
    "PhysicalPasswordLogin",
    "SshEnabled",
];
pub const WRITABLE_SETTINGS: &[&str] = &["SshEnabled", "PhysicalPasswordLogin", "ApiHost"];
pub const LIVE_SETTINGS: &[&str] = &[
    "SshEnabled",
    "PhysicalPasswordLogin",
    "AppTerminalEnabled",
    "ApiHost",
];

pub fn data_root() -> PathBuf {
    std::env::var("VAMOS_DATA")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/data/vamos"))
}

pub fn run_root() -> PathBuf {
    std::env::var("VAMOSD_RUN")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/run/vamos/vamosd"))
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum SettingKind {
    Str,
    Bool,
    Int,
}

pub fn setting_meta(key: &str) -> Option<(SettingKind, bool)> {
    // (kind, runtime)
    match key {
        "ApiHost" => Some((SettingKind::Str, false)),
        "AppTerminalEnabled" => Some((SettingKind::Bool, true)),
        "BluetoothPairingUntil" => Some((SettingKind::Int, true)),
        "DeviceName" => Some((SettingKind::Str, false)),
        "GithubSshKeys" => Some((SettingKind::Str, false)),
        "GithubUsername" => Some((SettingKind::Str, false)),
        "PhysicalPasswordLogin" => Some((SettingKind::Bool, false)),
        "SshEnabled" => Some((SettingKind::Bool, false)),
        _ => None,
    }
}

pub fn setting_default(key: &str) -> Value {
    match key {
        "ApiHost" => Value::String(DEFAULT_API_HOST.into()),
        "AppTerminalEnabled" | "SshEnabled" => Value::Bool(false),
        "PhysicalPasswordLogin" => Value::Bool(true),
        _ => Value::Null,
    }
}

pub fn setting_path(key: &str) -> Option<PathBuf> {
    let (_, runtime) = setting_meta(key)?;
    let root = if runtime { run_root() } else { data_root() };
    Some(root.join("settings").join(key))
}

pub fn atomic_write(path: &Path, data: &[u8], mode: u32) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let fname = path.file_name().and_then(|n| n.to_str()).unwrap_or("file");
    let tmp = path.with_file_name(format!(".{fname}.tmp.{}", std::process::id()));
    {
        let mut f = fs::File::create(&tmp)?;
        f.set_permissions(fs::Permissions::from_mode(mode))?;
        f.write_all(data)?;
        f.sync_all()?;
    }
    fs::rename(&tmp, path)?;
    Ok(())
}

pub fn get_setting(key: &str, return_default: bool) -> Value {
    let Some((kind, _)) = setting_meta(key) else {
        return Value::Null;
    };
    let Some(path) = setting_path(key) else {
        return Value::Null;
    };
    match fs::read(&path) {
        Ok(raw) => match kind {
            SettingKind::Bool => Value::Bool(raw.first() == Some(&b'1')),
            SettingKind::Int => std::str::from_utf8(&raw)
                .ok()
                .and_then(|s| s.trim().parse::<i64>().ok())
                .map(|v| Value::Number(v.into()))
                .unwrap_or_else(|| if return_default { setting_default(key) } else { Value::Null }),
            SettingKind::Str => String::from_utf8(raw)
                .map(Value::String)
                .unwrap_or_else(|_| if return_default { setting_default(key) } else { Value::Null }),
        },
        Err(_) => {
            if return_default {
                setting_default(key)
            } else {
                Value::Null
            }
        }
    }
}

pub fn get_bool(key: &str) -> bool {
    get_setting(key, true).as_bool().unwrap_or(false)
}

pub fn get_str(key: &str) -> Option<String> {
    get_setting(key, true).as_str().map(ToString::to_string)
}

pub fn put_setting(key: &str, value: &Value) -> Result<(), String> {
    let (kind, _) = setting_meta(key).ok_or_else(|| format!("Unknown setting {key}"))?;
    let path = setting_path(key).unwrap();
    let bytes: Vec<u8> = match (kind, value) {
        (SettingKind::Bool, Value::Bool(b)) => if *b { b"1".to_vec() } else { b"0".to_vec() },
        (SettingKind::Int, Value::Number(n)) if n.is_i64() => n.as_i64().unwrap().to_string().into_bytes(),
        (SettingKind::Str, Value::String(s)) => s.as_bytes().to_vec(),
        _ => return Err(format!("Invalid type for {key}")),
    };
    atomic_write(&path, &bytes, 0o640).map_err(|e| format!("Failed to write {key}: {e}"))
}

pub fn remove_setting(key: &str) {
    if let Some(path) = setting_path(key) {
        let _ = fs::remove_file(path);
    }
}

pub fn service_host(value: &str, scheme: &str) -> Result<String, String> {
    let text = value.trim();
    if text.is_empty() {
        return Ok(String::new());
    }
    if text.bytes().any(|b| b < 0x20 || b == 0x7f || b.is_ascii_whitespace() || matches!(b, b'\\' | b'?' | b'#')) {
        return Err("Use a secure service URL without a path or credentials".into());
    }
    let parsed = Url::parse(text).map_err(|_| "Use a secure service URL without a path or credentials".to_string())?;
    if parsed.scheme() != scheme
        || parsed.host_str().is_none()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || (parsed.path() != "" && parsed.path() != "/")
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return Err("Use a secure service URL without a path or credentials".into());
    }
    let host = parsed.host_str().unwrap().to_ascii_lowercase();
    let default_port = match scheme {
        "https" => Some(443),
        "http" => Some(80),
        _ => None,
    };
    if let Some(port) = parsed.port() {
        if Some(port) != default_port {
            return Ok(format!("{scheme}://{host}:{port}"));
        }
    }
    Ok(format!("{scheme}://{host}"))
}

pub fn api_origin() -> Result<String, String> {
    let raw = get_str("ApiHost").unwrap_or_default();
    let origin = service_host(&raw, "https")?;
    if origin.is_empty() {
        return Err("Asius API is disabled. Use Bluetooth or select an API server in the app.".into());
    }
    Ok(origin)
}

pub fn relay_url(origin: &str) -> Result<String, String> {
    let o = service_host(origin, "https")?;
    if o.is_empty() {
        return Err("API URL must use https://".into());
    }
    Ok(format!("wss://{}", o.trim_start_matches("https://")))
}

pub fn get_device_name() -> String {
    match get_setting("DeviceName", false).as_str() {
        Some(s) if !s.is_empty() => s.to_string(),
        _ => DEFAULT_DEVICE_NAME.to_string(),
    }
}

pub fn device_hostname(name: &str) -> String {
    let mut out = String::new();
    let mut last_dash = true;
    for ch in name.chars() {
        let c = ch.to_ascii_lowercase();
        if c.is_ascii_alphanumeric() {
            out.push(c);
            last_dash = false;
        } else if !last_dash {
            out.push('-');
            last_dash = true;
        }
        if out.len() >= 63 {
            break;
        }
    }
    let trimmed = out.trim_matches('-');
    if trimmed.is_empty() {
        "asius-v0".into()
    } else {
        trimmed.into()
    }
}

pub fn sync_device_hostname(name: &str) {
    let host = device_hostname(name);
    let mut buf = [0u8; 256];
    let cur = unsafe {
        if libc::gethostname(buf.as_mut_ptr() as *mut libc::c_char, buf.len()) == 0 {
            let n = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
            String::from_utf8_lossy(&buf[..n]).to_string()
        } else {
            String::new()
        }
    };
    if cur != host {
        let _ = Command::new("sudo")
            .args(["-n", "/usr/bin/hostname", &host])
            .status();
    }
}

pub fn device_type() -> String {
    let raw = Command::new("/usr/bin/device-type")
        .output()
        .ok()
        .filter(|o| o.status.success())
        .and_then(|o| String::from_utf8(o.stdout).ok())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "v0".to_string());
    format!("asius-{raw}")
}
