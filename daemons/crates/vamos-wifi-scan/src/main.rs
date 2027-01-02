//! Find saved Wi-Fi networks within seconds while the station is disconnected, at a low cost.
//!
//! Native Rust replacement for the Python `vamos-wifi-scan` daemon (saves ~17 MB RSS and drops
//! `jeepney`). Matches the exact scan policy, channel list, D-Bus signal waits (`InterfaceAdded`
//! and `ScanDone`), HCI Bluetooth link check, and `known-channels.json` persistence.

use std::collections::HashMap;
use std::fs;
use std::num::NonZeroUsize;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use futures_util::StreamExt;
use vamos_ipc::clock::monotonic_ms;
use zbus::{Connection, MatchRule, MessageStream, OwnedObjectPath, OwnedVariant, Proxy, Variant};

fn monotonic_s() -> f64 {
    monotonic_ms() / 1000.0
}

const INTERFACE: &str = "wlan0";
const AP_INTERFACE: &str = "asiusap0";
const PROFILES: &str = "/etc/NetworkManager/system-connections";
// Channels without radar detection: phones cannot run a hotspot on the others.
const CHANNELS: &[u32] = &[
    2412, 2417, 2422, 2427, 2432, 2437, 2442, 2447, 2452, 2457, 2462, 2467, 2472, 5180, 5200,
    5220, 5240, 5745, 5765, 5785, 5805, 5825,
];
const SCAN_TIMEOUT_S: f64 = 5.0;
const CHECK_S: f64 = 1.0;
const CONNECTED_CHECK_S: f64 = 10.0;
const RETRY_S: f64 = 0.2;
const WAIT_INTERFACE_S: f64 = 0.02;
const FAST_KNOWN_S: f64 = 2.0;
const FAST_FULL_S: f64 = 8.0;
const SLOW_KNOWN_S: f64 = 10.0;
const ATTENTION_S: f64 = 120.0;
const PHONE_CHECK_S: f64 = 2.0;
const STALE_S: u32 = 15;
const BOOT_WAIT_S: f64 = 30.0;
const PROFILE_CHECK_S: f64 = 10.0;
const KNOWN_PATH: &str = "/data/vamos/wifi/known-channels.json";
const KNOWN_MAX: usize = 6;

const WPAS_BUS: &str = "fi.w1.wpa_supplicant1";
const WPAS_ROOT_PATH: &str = "/fi/w1/wpa_supplicant1";
const WPAS_IFACE: &str = "fi.w1.wpa_supplicant1.Interface";
const WPAS_BSS: &str = "fi.w1.wpa_supplicant1.BSS";

fn is_idle_state(state: &str) -> bool {
    matches!(state, "disconnected" | "inactive")
}

pub fn load_known(path: &Path) -> Vec<u32> {
    let Ok(text) = fs::read_to_string(path) else {
        return Vec::new();
    };
    let Ok(list) = serde_json::from_str::<Vec<u32>>(&text) else {
        return Vec::new();
    };
    list.into_iter()
        .filter(|f| CHANNELS.contains(f))
        .take(KNOWN_MAX)
        .collect()
}

pub fn remember(mut known: Vec<u32>, frequency: u32, path: &Path) -> Vec<u32> {
    if !CHANNELS.contains(&frequency) || known.first().copied() == Some(frequency) {
        return known;
    }
    known.retain(|&f| f != frequency);
    known.insert(0, frequency);
    known.truncate(KNOWN_MAX);
    if let Some(parent) = path.parent() {
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true).mode(0o700);
        let _ = builder.create(parent);
    }
    if let Ok(json) = serde_json::to_string(&known) {
        let tmp = path.with_extension("tmp");
        if fs::write(&tmp, json).is_ok() {
            let _ = fs::rename(&tmp, path);
        }
    }
    known
}

pub fn saved_wifi_profile(dir: &Path) -> bool {
    let Ok(entries) = fs::read_dir(dir) else {
        return false;
    };
    for entry in entries.flatten() {
        let Ok(bytes) = fs::read(entry.path()) else {
            continue;
        };
        let text = String::from_utf8_lossy(&bytes);
        let mut is_wifi = false;
        let mut blocked = false;
        for raw in text.lines() {
            let line = raw.trim();
            if line == "type=wifi" || line == "type=802-11-wireless" {
                is_wifi = true;
            } else if line == "autoconnect=false" || line == "mode=ap" {
                blocked = true;
            }
        }
        if is_wifi && !blocked {
            return true;
        }
    }
    false
}

pub fn carrier(interface: &str) -> Option<bool> {
    let path = format!("/sys/class/net/{interface}/carrier");
    match fs::read_to_string(&path) {
        Ok(s) => Some(s.trim() == "1"),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(_) => Some(false), // interface is down
    }
}

pub fn bluetooth_connections() -> u16 {
    const AF_BLUETOOTH: libc::c_int = 31;
    const BTPROTO_HCI: libc::c_int = 1;
    const HCIGETCONNLIST: libc::c_ulong = 0x8004_48d4;
    let fd = unsafe { libc::socket(AF_BLUETOOTH, libc::SOCK_RAW | libc::SOCK_CLOEXEC, BTPROTO_HCI) };
    if fd < 0 {
        return 0;
    }
    // struct hci_conn_list_req { u16 dev_id; u16 conn_num; struct hci_conn_info conn_info[8]; }
    // Each hci_conn_info is 16 bytes -> 4 + 128 = 132 bytes.
    let mut buf = [0u8; 4 + 16 * 8];
    buf[0..2].copy_from_slice(&0u16.to_le_bytes()); // hci0
    buf[2..4].copy_from_slice(&8u16.to_le_bytes()); // room for 8 links
    let rc = unsafe { libc::ioctl(fd, HCIGETCONNLIST as _, buf.as_mut_ptr()) };
    unsafe { libc::close(fd) };
    if rc < 0 {
        0
    } else {
        u16::from_le_bytes([buf[2], buf[3]])
    }
}

pub fn should_scan(state: &str, profile: bool, hotspot: bool) -> bool {
    profile && !hotspot && is_idle_state(state)
}

#[derive(Debug)]
struct SupplicantError {
    msg: String,
}

impl SupplicantError {
    fn unknown_interface(&self) -> bool {
        self.msg.contains("knows nothing about this interface")
    }
}

impl From<zbus::Error> for SupplicantError {
    fn from(e: zbus::Error) -> Self {
        Self { msg: e.to_string() }
    }
}

trait SupplicantOps {
    fn clear_path(&mut self);
    fn has_path(&self) -> bool;
    async fn get_state(&mut self) -> Result<String, SupplicantError>;
    async fn get_current_bss(&mut self) -> Result<String, SupplicantError>;
    async fn get_scanning(&mut self) -> Result<bool, SupplicantError>;
    async fn bss_frequency(&mut self, bss: &str) -> Result<u32, SupplicantError>;
    async fn flush(&mut self, age: u32) -> Result<(), SupplicantError>;
    async fn scan(&mut self, channels: &[u32]) -> Result<(), SupplicantError>;
    async fn wait_scan_done(&mut self, timeout_s: f64) -> Result<(), SupplicantError>;
    async fn wait_interface(&mut self, timeout_s: f64) -> bool;
}

struct DbusSupplicant {
    conn: Connection,
    path: Option<OwnedObjectPath>,
    iface_stream: MessageStream,
    scan_stream: MessageStream,
}

impl DbusSupplicant {
    async fn connect() -> Result<Self, SupplicantError> {
        let conn = Connection::system().await?;

        let iface_rule = MatchRule::builder()
            .msg_type(zbus::message::Type::Signal)
            .interface(WPAS_BUS)
            .member("InterfaceAdded")
            .build()?;
        let iface_stream =
            MessageStream::for_match_rule(iface_rule, &conn, NonZeroUsize::new(8)).await?;

        let scan_rule = MatchRule::builder()
            .msg_type(zbus::message::Type::Signal)
            .interface(WPAS_IFACE)
            .member("ScanDone")
            .build()?;
        let scan_stream =
            MessageStream::for_match_rule(scan_rule, &conn, NonZeroUsize::new(8)).await?;

        Ok(Self {
            conn,
            path: None,
            iface_stream,
            scan_stream,
        })
    }

    async fn ensure_path(&mut self) -> Result<OwnedObjectPath, SupplicantError> {
        if let Some(ref p) = self.path {
            return Ok(p.clone());
        }
        let proxy = Proxy::new(&self.conn, WPAS_BUS, WPAS_ROOT_PATH, WPAS_BUS).await?;
        let path: OwnedObjectPath = proxy.call("GetInterface", &(INTERFACE,)).await?;
        self.path = Some(path.clone());
        Ok(path)
    }

    async fn iface_proxy(&mut self) -> Result<Proxy<'_>, SupplicantError> {
        let path = self.ensure_path().await?;
        Ok(Proxy::new(&self.conn, WPAS_BUS, path, WPAS_IFACE).await?)
    }
}

impl SupplicantOps for DbusSupplicant {
    fn clear_path(&mut self) {
        self.path = None;
    }

    fn has_path(&self) -> bool {
        self.path.is_some()
    }

    async fn get_state(&mut self) -> Result<String, SupplicantError> {
        let proxy = self.iface_proxy().await?;
        Ok(proxy.get_property("State").await?)
    }

    async fn get_current_bss(&mut self) -> Result<String, SupplicantError> {
        let proxy = self.iface_proxy().await?;
        let p: OwnedObjectPath = proxy.get_property("CurrentBSS").await?;
        Ok(p.to_string())
    }

    async fn get_scanning(&mut self) -> Result<bool, SupplicantError> {
        let proxy = self.iface_proxy().await?;
        Ok(proxy.get_property("Scanning").await?)
    }

    async fn bss_frequency(&mut self, bss: &str) -> Result<u32, SupplicantError> {
        let proxy = Proxy::new(&self.conn, WPAS_BUS, bss, WPAS_BSS).await?;
        // wpa_supplicant exposes Frequency as uint16 ("q")
        let freq: u16 = proxy.get_property("Frequency").await?;
        Ok(freq as u32)
    }

    async fn flush(&mut self, age: u32) -> Result<(), SupplicantError> {
        let proxy = self.iface_proxy().await?;
        let _: () = proxy.call("FlushBSS", &(age,)).await?;
        Ok(())
    }

    async fn scan(&mut self, channels: &[u32]) -> Result<(), SupplicantError> {
        let proxy = self.iface_proxy().await?;
        let ch_pairs: Vec<(u32, u32)> = channels.iter().map(|&f| (f, 20u32)).collect();
        let mut opts: HashMap<&str, Variant<'_>> = HashMap::new();
        opts.insert("Type", Variant::from("active"));
        opts.insert("Channels", Variant::from(ch_pairs));
        let _: () = proxy.call("Scan", &(opts,)).await?;
        Ok(())
    }

    async fn wait_scan_done(&mut self, timeout_s: f64) -> Result<(), SupplicantError> {
        // Drain any stale queued ScanDone signals before checking Scanning
        while tokio::time::timeout(Duration::from_millis(0), self.scan_stream.next())
            .await
            .is_ok()
        {}
        if !self.get_scanning().await? {
            return Ok(());
        }
        let deadline = tokio::time::Instant::now() + Duration::from_secs_f64(timeout_s.max(0.0));
        loop {
            let rem = deadline.saturating_duration_since(tokio::time::Instant::now());
            if rem.is_zero() {
                return Ok(());
            }
            match tokio::time::timeout(rem, self.scan_stream.next()).await {
                Ok(Some(Ok(msg))) => {
                    let match_path = match (&self.path, msg.header().path()) {
                        (None, _) => true,
                        (Some(p), Some(mp)) => p.as_str() == mp.as_str(),
                        _ => false,
                    };
                    if match_path {
                        return Ok(());
                    }
                }
                _ => return Ok(()),
            }
        }
    }

    async fn wait_interface(&mut self, timeout_s: f64) -> bool {
        let deadline = tokio::time::Instant::now() + Duration::from_secs_f64(timeout_s.max(0.0));
        loop {
            let rem = deadline.saturating_duration_since(tokio::time::Instant::now());
            if rem.is_zero() {
                return false;
            }
            let msg = match tokio::time::timeout(rem, self.iface_stream.next()).await {
                Ok(Some(Ok(m))) => m,
                _ => return false,
            };
            if let Ok((path, props)) = msg.body().deserialize::<(OwnedObjectPath, HashMap<String, OwnedVariant>)>() {
                if let Some(ifname_val) = props.get("Ifname") {
                    if let Ok(ifname) = <&str>::try_from(ifname_val) {
                        if ifname == INTERFACE {
                            self.path = Some(path);
                            return true;
                        }
                    }
                }
            }
        }
    }
}

struct Scanner<S, FL, FP> {
    supplicant: S,
    link: FL,
    phone_links: FP,
    started: f64,
    known_path: PathBuf,
    known: Vec<u32>,
    bss: Option<String>,
    attention_until: f64,
    last_known: f64,
    last_full: f64,
    boot_split: bool,
    boot_rest: bool,
    phone: bool,
    phone_checked: f64,
}

impl<S, FL, FP> Scanner<S, FL, FP>
where
    S: SupplicantOps,
    FL: FnMut() -> Option<bool>,
    FP: FnMut() -> u16,
{
    fn new(supplicant: S, known_path: PathBuf, now: f64, link: FL, phone_links: FP) -> Self {
        let known = load_known(&known_path);
        let boot_split = known.len() > 1;
        Self {
            supplicant,
            link,
            phone_links,
            started: now,
            known_path,
            known,
            bss: None,
            attention_until: now + ATTENTION_S,
            last_known: -1e9,
            last_full: -1e9,
            boot_split,
            boot_rest: false,
            phone: false,
            phone_checked: -1e9,
        }
    }

    fn fast(&mut self, now: f64) -> bool {
        if now - self.phone_checked >= PHONE_CHECK_S {
            self.phone = (self.phone_links)() > 0;
            self.phone_checked = now;
        }
        now < self.attention_until || self.phone
    }

    fn channels(&mut self, now: f64) -> Option<(Vec<u32>, bool)> {
        if !self.fast(now) {
            return if !self.known.is_empty() && now - self.last_known >= SLOW_KNOWN_S {
                Some((self.known.clone(), false))
            } else {
                None
            };
        }
        if self.boot_split {
            return Some((self.known[..1].to_vec(), false));
        }
        if self.boot_rest {
            return Some((self.known[1..].to_vec(), false));
        }
        let known_due = !self.known.is_empty() && now - self.last_known >= FAST_KNOWN_S;
        let full_due = now - self.last_full >= FAST_FULL_S;
        if known_due && (!full_due || self.last_known <= self.last_full) {
            return Some((self.known.clone(), false));
        }
        if full_due {
            Some((CHANNELS.to_vec(), true))
        } else {
            None
        }
    }

    async fn step(&mut self, profile: bool, hotspot: bool, now: f64, fresh_interface: bool) -> f64 {
        let link = if fresh_interface { Some(false) } else { (self.link)() };
        let Some(connected) = link else {
            return if now < self.started + BOOT_WAIT_S {
                WAIT_INTERFACE_S
            } else {
                CHECK_S
            };
        };

        let res: Result<f64, SupplicantError> = async {
            if connected {
                self.boot_split = false;
                self.boot_rest = false;
                if self.bss.is_none() && self.supplicant.get_state().await? == "completed" {
                    let bss = self.supplicant.get_current_bss().await?;
                    let freq = self.supplicant.bss_frequency(&bss).await?;
                    self.known = remember(std::mem::take(&mut self.known), freq, &self.known_path);
                    self.bss = Some(bss);
                }
                return Ok(CONNECTED_CHECK_S);
            }
            if self.bss.is_some() {
                self.bss = None;
                self.attention_until = now + ATTENTION_S;
            }
            let state = if fresh_interface {
                "disconnected".to_string()
            } else if profile && !hotspot {
                self.supplicant.get_state().await?
            } else {
                String::new()
            };
            if !should_scan(&state, profile, hotspot) {
                return Ok(if is_idle_state(&state) || hotspot {
                    CHECK_S
                } else {
                    CONNECTED_CHECK_S
                });
            }
            let Some((channels, is_full)) = self.channels(now) else {
                return Ok(CHECK_S);
            };
            if !fresh_interface {
                self.supplicant.flush(STALE_S).await?;
            }
            self.supplicant.scan(&channels).await?;
            if self.boot_split {
                self.boot_split = false;
                self.boot_rest = true;
            } else {
                if self.boot_rest {
                    self.boot_rest = false;
                }
                if is_full {
                    self.last_full = now;
                }
                self.last_known = now;
            }
            self.supplicant.wait_scan_done(SCAN_TIMEOUT_S).await?;
            Ok(0.0)
        }
        .await;

        match res {
            Ok(wait) => wait,
            Err(err) => {
                self.supplicant.clear_path();
                if err.unknown_interface() {
                    if now < self.started + BOOT_WAIT_S {
                        WAIT_INTERFACE_S
                    } else {
                        CHECK_S
                    }
                } else {
                    RETRY_S
                }
            }
        }
    }
}

async fn run_once() -> Result<(), SupplicantError> {
    let supplicant = DbusSupplicant::connect().await?;
    let mut scanner = Scanner::new(
        supplicant,
        PathBuf::from(KNOWN_PATH),
        monotonic_s(),
        || carrier(INTERFACE),
        bluetooth_connections,
    );
    let mut profile = saved_wifi_profile(Path::new(PROFILES));
    let mut checked = monotonic_s();
    let mut fresh_interface = false;

    loop {
        let now = monotonic_s();
        if !fresh_interface && carrier(INTERFACE) != Some(true) && now - checked >= PROFILE_CHECK_S {
            profile = saved_wifi_profile(Path::new(PROFILES));
            checked = now;
        }
        let hotspot = Path::new("/sys/class/net").join(AP_INTERFACE).exists();
        let wait = scanner.step(profile, hotspot, now, fresh_interface).await;
        fresh_interface = false;
        if (wait - WAIT_INTERFACE_S).abs() < 1e-9 && !scanner.supplicant.has_path() {
            fresh_interface = scanner.supplicant.wait_interface(1.0).await;
        } else if wait > 0.0 {
            tokio::time::sleep(Duration::from_secs_f64(wait)).await;
        }
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    let mut sigterm =
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).ok();
    let mut sigint =
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt()).ok();

    let run_loop = async {
        loop {
            if let Err(e) = run_once().await {
                eprintln!("vamos-wifi-scan: reconnecting after D-Bus error: {}", e.msg);
            }
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    };

    tokio::select! {
        _ = run_loop => {}
        _ = async {
            if let Some(ref mut s) = sigterm {
                s.recv().await;
            } else {
                std::future::pending::<()>().await;
            }
        } => {}
        _ = async {
            if let Some(ref mut s) = sigint {
                s.recv().await;
            } else {
                std::future::pending::<()>().await;
            }
        } => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct FakeSupplicant {
        state: String,
        bss: String,
        freq: u32,
        scans: Vec<Vec<u32>>,
        flushes: Vec<u32>,
        has_p: bool,
    }

    impl FakeSupplicant {
        fn new() -> Self {
            Self {
                state: "disconnected".into(),
                bss: "/fi/w1/wpa_supplicant1/Interfaces/0/BSSs/1".into(),
                freq: 5180,
                scans: Vec::new(),
                flushes: Vec::new(),
                has_p: true,
            }
        }
    }

    impl SupplicantOps for FakeSupplicant {
        fn clear_path(&mut self) {
            self.has_p = false;
        }
        fn has_path(&self) -> bool {
            self.has_p
        }
        async fn get_state(&mut self) -> Result<String, SupplicantError> {
            Ok(self.state.clone())
        }
        async fn get_current_bss(&mut self) -> Result<String, SupplicantError> {
            Ok(self.bss.clone())
        }
        async fn get_scanning(&mut self) -> Result<bool, SupplicantError> {
            Ok(false)
        }
        async fn bss_frequency(&mut self, _bss: &str) -> Result<u32, SupplicantError> {
            Ok(self.freq)
        }
        async fn flush(&mut self, age: u32) -> Result<(), SupplicantError> {
            self.flushes.push(age);
            Ok(())
        }
        async fn scan(&mut self, channels: &[u32]) -> Result<(), SupplicantError> {
            self.scans.push(channels.to_vec());
            Ok(())
        }
        async fn wait_scan_done(&mut self, _timeout_s: f64) -> Result<(), SupplicantError> {
            Ok(())
        }
        async fn wait_interface(&mut self, _timeout_s: f64) -> bool {
            true
        }
    }

    #[test]
    fn remember_dedupes_orders_and_caps() {
        let dir = std::env::temp_dir().join(format!("vamos-wifi-test-{}", std::process::id()));
        let path = dir.join("known-channels.json");
        let _ = fs::remove_dir_all(&dir);

        let mut known = Vec::new();
        for &ch in &[2412, 2437, 5180, 5200, 5220, 5240, 5745] {
            known = remember(known, ch, &path);
        }
        assert_eq!(known, vec![5745, 5240, 5220, 5200, 5180, 2437]);
        assert_eq!(load_known(&path), known);

        // Radar channel ignored
        let same = remember(known.clone(), 5260, &path);
        assert_eq!(same, known);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn saved_profile_detection() {
        let dir = std::env::temp_dir().join(format!("vamos-prof-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("ap.nmconnection"), "type=wifi\nmode=ap\n").unwrap();
        assert!(!saved_wifi_profile(&dir));
        fs::write(dir.join("noauto.nmconnection"), "type=wifi\nautoconnect=false\n").unwrap();
        assert!(!saved_wifi_profile(&dir));
        fs::write(dir.join("home.nmconnection"), "type=802-11-wireless\n").unwrap();
        assert!(saved_wifi_profile(&dir));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn boot_split_and_attention_schedule() {
        let rt = tokio::runtime::Builder::new_current_thread().build().unwrap();
        let dir = std::env::temp_dir().join(format!("vamos-scan-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let known_file = dir.join("known.json");
        fs::write(&known_file, "[5180, 2437]").unwrap();

        let mut scanner = Scanner::new(
            FakeSupplicant::new(),
            known_file,
            0.0,
            || Some(false),
            || 0,
        );
        rt.block_on(async {
            // Boot split: first scan is only the most recent known channel (no flush on fresh_interface)
            assert_eq!(scanner.step(true, false, 1.0, true).await, 0.0);
            assert_eq!(scanner.supplicant.scans, vec![vec![5180]]);
            assert!(scanner.supplicant.flushes.is_empty());

            // Second scan covers remaining known channels
            assert_eq!(scanner.step(true, false, 1.1, false).await, 0.0);
            assert_eq!(scanner.supplicant.scans[1], vec![2437]);
            assert_eq!(scanner.supplicant.flushes, vec![STALE_S]);

            // Hotspot pauses scans
            assert_eq!(scanner.step(true, true, 10.0, false).await, CHECK_S);
            assert_eq!(scanner.supplicant.scans.len(), 2);

            // After attention window (120 s), slow mode scans known channels every 10 s only
            assert_eq!(scanner.step(true, false, 125.0, false).await, 0.0);
            assert_eq!(scanner.supplicant.scans[2], vec![5180, 2437]);
            assert_eq!(scanner.step(true, false, 130.0, false).await, CHECK_S);
        });
        let _ = fs::remove_dir_all(&dir);
    }
}
