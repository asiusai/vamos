//! BlueZ GATT Peripheral, Advertisement, Numeric-Comparison Pairing Agent, and BLE Peer Engine
//! (`bluetoothd.py` + `pairing_mode.py` + `pairing_confirmation.py` parity).

use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use serde_json::{json, Value};
use tokio::sync::{mpsc, oneshot, Notify};
use vamos_ipc::clock::monotonic_ms;
use zbus::fdo::{ManagedObjects, ObjectManager};
use zbus::object_server::SignalEmitter;
use zbus::{
    interface, Connection, MessageStream, ObjectPath, OwnedObjectPath, OwnedVariant as OwnedValue,
    Variant as ZValue,
};

use crate::auth::{app_permissions, authorize_app, connecting_apps, Permissions};
use crate::hardware_bridge::{
    play_pairing_speech, set_lightd_override, stop_pairing_speech, OVERRIDE_CONFIRM,
    OVERRIDE_NONE, OVERRIDE_PAIRING, OVERRIDE_SETUP,
};
use crate::methods::{installed_stack, AgentContext};
use crate::pqc::is_identity;
use crate::program::{ProgramBridge, RpcError};
use crate::session::{
    ble_decode_message, ble_encode_frames, ble_encode_message, unwrap_peer, wrap_peer,
    FrameAssembler, LiveStateEncoder, ReceiveOutcome, SecureSession, BLE_INITIAL_FRAME_BYTES,
    BLE_MAX_FRAME_BYTES, BLUETOOTH_PROTOCOL,
};
use crate::settings::{device_type, get_device_name, get_setting, put_setting, remove_setting};
use crate::stream::TerminalManager;

const BLUEZ_SERVICE: &str = "org.bluez";
const APPLICATION_PATH: &str = "/ai/asius/ble";
const SERVICE_PATH: &str = "/ai/asius/ble/service0";
const RX_PATH: &str = "/ai/asius/ble/service0/rx";
const TX_PATH: &str = "/ai/asius/ble/service0/tx";
const STATUS_PATH: &str = "/ai/asius/ble/service0/status";
const ADVERTISEMENT_PATH: &str = "/ai/asius/advertisement0";
const AGENT_PATH: &str = "/ai/asius/agent0";

const BLE_SERVICE_UUID: &str = "84a48ccf-5c26-56f7-91b8-5c39abd40cb9";
const BLE_PAIRING_UUID: &str = "49898f6f-f19b-51a5-bbf6-9e41be3161a9";
const BLE_RX_UUID: &str = "756e901e-4d8e-53ca-a196-41927498a27d";
const BLE_TX_UUID: &str = "6871393b-21dc-5830-b5b1-0debe5fd29c8";
const BLE_STATUS_UUID: &str = "0673914b-aee6-53b5-bb41-53674b7f9510";

const PAIRING_MODE_SECONDS: i64 = 120;
const CONFIRM_SECONDS: f64 = 60.0;
const PAIR_REQUEST_SECONDS: f64 = 30.0;
const ACTIVE_PEER_SECONDS: f64 = 45.0;
const NOTIFICATION_FRAME_DELAY: Duration = Duration::from_millis(4);
const LIVE_STATE_INTERVAL: Duration = Duration::from_millis(200);
const STARTUP_RETRY: Duration = Duration::from_millis(200);
const REGISTER_RETRY: Duration = Duration::from_secs(3);

const BLUETOOTH_PAIRING_UNTIL: &str = "BluetoothPairingUntil";

fn mono_s() -> f64 {
    monotonic_ms() / 1000.0
}

fn bluetooth_blocked(body: &Value) -> bool {
    if body.get("method").and_then(Value::as_str) != Some("startStream") {
        return false;
    }
    let has_lease = body
        .get("params")
        .and_then(Value::as_object)
        .and_then(|p| p.get("lease"))
        .and_then(Value::as_str)
        .is_some_and(|s| !s.is_empty());
    !has_lease
}

// ---- Pairing Coordinator (pairing mode + physical confirmation + LEDs + speech) ----

struct PendingConfirm {
    device: String,
    created: f64,
    expires: f64,
    tx: Option<oneshot::Sender<bool>>,
}

struct PairingInner {
    pending: Option<PendingConfirm>,
    approved: Option<(String, f64)>,
    last_override: Option<u8>,
}

pub struct PairingCoordinator {
    program: Arc<ProgramBridge>,
    inner: Mutex<PairingInner>,
    pub adv_wake: Notify,
    reject_tx: Mutex<Option<mpsc::UnboundedSender<String>>>,
}

impl PairingCoordinator {
    pub fn new(program: Arc<ProgramBridge>) -> Arc<Self> {
        Arc::new(Self {
            program,
            inner: Mutex::new(PairingInner {
                pending: None,
                approved: None,
                last_override: None,
            }),
            adv_wake: Notify::new(),
            reject_tx: Mutex::new(None),
        })
    }

    pub fn set_reject_sender(&self, tx: Option<mpsc::UnboundedSender<String>>) {
        *self.reject_tx.lock().unwrap() = tx;
    }

    pub fn wake_advertisement(&self) {
        self.adv_wake.notify_waiters();
    }

    pub fn pairing_mode_active(&self) -> bool {
        if self.program.busy().is_some() {
            self.disable_pairing_mode(false);
            return false;
        }
        let val = get_setting(BLUETOOTH_PAIRING_UNTIL, false);
        let active = val.as_i64().is_some_and(|until| (until as f64) > mono_s());
        if !active && !val.is_null() {
            self.disable_pairing_mode(false);
        }
        active
    }

    pub fn enable_pairing_mode(&self) -> Result<(), RpcError> {
        if let Err(e) = self.program.require_idle() {
            play_pairing_speech(&["busy"]);
            return Err(e);
        }
        let until = (mono_s() as i64) + PAIRING_MODE_SECONDS;
        let _ = put_setting(BLUETOOTH_PAIRING_UNTIL, &json!(until));
        eprintln!("vamosd: pairing mode opened (until {until})");
        play_pairing_speech(&["started"]);
        self.sync_lightd_override();
        self.wake_advertisement();
        Ok(())
    }

    pub fn disable_pairing_mode(&self, completed: bool) {
        let had = !get_setting(BLUETOOTH_PAIRING_UNTIL, false).is_null();
        remove_setting(BLUETOOTH_PAIRING_UNTIL);
        if had {
            play_pairing_speech(&[if completed { "success" } else { "failed" }]);
        }
        self.cancel(None);
        self.sync_lightd_override();
        self.wake_advertisement();
    }

    pub fn sync_lightd_override(&self) {
        let has_pending = self.inner.lock().unwrap().pending.is_some();
        let mode = if has_pending {
            OVERRIDE_CONFIRM
        } else if self.pairing_mode_active() {
            OVERRIDE_PAIRING
        } else if Path::new("/data/vamos/stack/launch").exists() || installed_stack().is_some() {
            OVERRIDE_NONE
        } else {
            OVERRIDE_SETUP
        };
        let should_send = {
            let mut g = self.inner.lock().unwrap();
            if g.last_override != Some(mode) {
                g.last_override = Some(mode);
                true
            } else {
                false
            }
        };
        if should_send {
            set_lightd_override(mode);
        }
    }

    fn emit_reject(&self, device: &str) {
        if let Some(ref tx) = *self.reject_tx.lock().unwrap() {
            let _ = tx.send(device.to_string());
        }
    }

    pub fn failed(&self, device: &str) {
        play_pairing_speech(&["failed"]);
        self.emit_reject(device);
    }

    pub fn expire(&self) {
        let pairing = self.pairing_mode_active();
        let mut rejected: Option<String> = None;
        {
            let mut g = self.inner.lock().unwrap();
            let now = mono_s();
            if !pairing {
                if let Some(mut p) = g.pending.take() {
                    if let Some(tx) = p.tx.take() {
                        let _ = tx.send(false);
                    }
                    rejected = Some(p.device);
                }
                if let Some((dev, _)) = g.approved.take() {
                    rejected = Some(dev);
                }
            } else {
                if g.pending.as_ref().is_some_and(|p| now >= p.expires) {
                    if let Some(mut p) = g.pending.take() {
                        if let Some(tx) = p.tx.take() {
                            let _ = tx.send(false);
                        }
                        rejected = Some(p.device);
                    }
                }
                if g.approved.as_ref().is_some_and(|(_, exp)| now >= *exp) {
                    if let Some((dev, _)) = g.approved.take() {
                        rejected = Some(dev);
                    }
                }
            }
        }
        if let Some(dev) = rejected {
            stop_pairing_speech();
            self.failed(&dev);
            self.sync_lightd_override();
        }
    }

    pub fn cancel_pending(&self, device: Option<&str>) {
        let matched = {
            let g = self.inner.lock().unwrap();
            g.pending
                .as_ref()
                .filter(|p| device.is_none() || device == Some(p.device.as_str()))
                .map(|p| p.device.clone())
        };
        if let Some(dev) = matched {
            self.cancel(Some(&dev));
        }
    }

    pub fn cancel(&self, device: Option<&str>) {
        let mut rejected: Option<String> = None;
        {
            let mut g = self.inner.lock().unwrap();
            if g.pending
                .as_ref()
                .is_some_and(|p| device.is_none() || device == Some(p.device.as_str()))
            {
                if let Some(mut p) = g.pending.take() {
                    if let Some(tx) = p.tx.take() {
                        let _ = tx.send(false);
                    }
                    rejected = Some(p.device);
                }
            }
            if g.approved
                .as_ref()
                .is_some_and(|(d, _)| device.is_none() || device == Some(d.as_str()))
            {
                if let Some((d, _)) = g.approved.take() {
                    rejected = Some(d);
                }
            }
        }
        if let Some(dev) = rejected {
            eprintln!("vamosd: pairing cancelled for {dev}");
            stop_pairing_speech();
            self.failed(&dev);
            self.sync_lightd_override();
        }
    }

    pub fn consume(&self, device: &str) -> bool {
        self.expire();
        let mut g = self.inner.lock().unwrap();
        if g.approved.as_ref().is_some_and(|(d, _)| d == device) {
            g.approved = None;
            eprintln!("vamosd: pairing approved for {device}");
            return true;
        }
        false
    }

    pub fn handle_button(&self, action: &str, started: f64) {
        self.program.emit_button(action, started);
        self.expire();
        let now = mono_s();
        let mut handled = false;
        let has_approved;
        {
            let mut g = self.inner.lock().unwrap();
            has_approved = g.approved.is_some();
            if let Some(ref mut p) = g.pending {
                handled = true;
                if started.is_finite()
                    && started >= p.created
                    && started <= now
                    && matches!(action, "press" | "hold")
                {
                    if let Some(tx) = p.tx.take() {
                        let _ = tx.send(true);
                    }
                }
            }
        }
        if !handled && action == "hold" && (3.0..=5.0).contains(&(now - started)) && !has_approved {
            let _ = self.enable_pairing_mode();
        }
    }

    pub async fn request_confirmation(&self, device: &str, passkey: u32) -> Result<(), String> {
        self.expire();
        if !self.pairing_mode_active() || passkey > 999_999 {
            return Err("Pairing confirmation is unavailable".into());
        }
        let (tx, rx) = oneshot::channel::<bool>();
        let now = mono_s();
        let expires = now + CONFIRM_SECONDS;
        {
            let mut g = self.inner.lock().unwrap();
            if g.pending.is_some() || g.approved.is_some() {
                return Err("Pairing confirmation is unavailable".into());
            }
            g.pending = Some(PendingConfirm {
                device: device.to_string(),
                created: now,
                expires,
                tx: Some(tx),
            });
        }
        self.sync_lightd_override();
        let digits = format!("{passkey:06}");
        let d_strs: Vec<String> = digits.chars().map(|c| c.to_string()).collect();
        let mut clips: Vec<&str> = vec!["compare"];
        for d in &d_strs {
            clips.push(d.as_str());
        }
        clips.push("confirm_button");
        eprintln!("vamosd: pairing confirmation requested for {device}");
        play_pairing_speech(&clips);

        let waited = tokio::time::timeout(Duration::from_secs_f64(CONFIRM_SECONDS), rx).await;
        let accepted = matches!(waited, Ok(Ok(true)))
            && self.pairing_mode_active()
            && mono_s() < expires;

        {
            let mut g = self.inner.lock().unwrap();
            let still_mine = g
                .pending
                .as_ref()
                .is_some_and(|p| p.device == device && (p.created - now).abs() < 1e-6);
            if still_mine {
                g.pending = None;
                if accepted {
                    g.approved = Some((device.to_string(), mono_s() + PAIR_REQUEST_SECONDS));
                }
            } else if !accepted {
                return Err("Pairing confirmation was canceled or expired".into());
            }
        }
        stop_pairing_speech();
        self.sync_lightd_override();

        if accepted {
            eprintln!("vamosd: pairing confirmation accepted for {device}");
            Ok(())
        } else {
            self.failed(device);
            Err("Pairing confirmation was canceled or expired".into())
        }
    }
}

// ---- TX Shared State + BlueZ D-Bus Interfaces ----

struct TxState {
    notifying: AtomicBool,
    value: Mutex<Vec<u8>>,
    send_lock: tokio::sync::Mutex<()>,
    conn: Mutex<Option<Connection>>,
    live_wake: Notify,
    on_stop: Mutex<Option<Arc<dyn Fn() + Send + Sync>>>,
}

impl TxState {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            notifying: AtomicBool::new(false),
            value: Mutex::new(Vec::new()),
            send_lock: tokio::sync::Mutex::new(()),
            conn: Mutex::new(None),
            live_wake: Notify::new(),
            on_stop: Mutex::new(None),
        })
    }

    async fn send_text(&self, text: &str, initial: bool) -> bool {
        if !self.notifying.load(Ordering::Relaxed) {
            return false;
        }
        let encoded = match ble_encode_message(text) {
            Ok(b) => b,
            Err(_) => return false,
        };
        let frame_bytes = if initial {
            BLE_INITIAL_FRAME_BYTES
        } else {
            BLE_MAX_FRAME_BYTES
        };
        let frames = ble_encode_frames(&encoded, frame_bytes);
        let _guard = self.send_lock.lock().await;
        let conn = self.conn.lock().unwrap().clone();
        let Some(conn) = conn else {
            return false;
        };
        let Ok(iface_ref) = conn
            .object_server()
            .interface::<_, TxCharacteristic>(TX_PATH)
            .await
        else {
            return false;
        };
        for frame in frames {
            if !self.notifying.load(Ordering::Relaxed) {
                return false;
            }
            *self.value.lock().unwrap() = frame;
            let _ = TxCharacteristic::value_changed(&*iface_ref.get().await, iface_ref.signal_emitter()).await;
            tokio::time::sleep(NOTIFICATION_FRAME_DELAY).await;
        }
        true
    }
}

struct GattService;

#[interface(name = "org.bluez.GattService1")]
impl GattService {
    #[zbus(property, name = "UUID")]
    fn uuid(&self) -> String {
        BLE_SERVICE_UUID.into()
    }

    #[zbus(property, name = "Primary")]
    fn primary(&self) -> bool {
        true
    }

    #[zbus(property, name = "Handle")]
    fn handle(&self) -> u16 {
        0x0100
    }

    #[zbus(property, name = "Handle")]
    fn set_handle(&mut self, value: u16) -> zbus::fdo::Result<()> {
        if value != 0x0100 {
            return Err(zbus::fdo::Error::InvalidArgs("Asius service handle is fixed".into()));
        }
        Ok(())
    }
}

struct StatusCharacteristic {
    public_key: String,
    pairing: Arc<PairingCoordinator>,
}

#[interface(name = "org.bluez.GattCharacteristic1")]
impl StatusCharacteristic {
    #[zbus(property, name = "UUID")]
    fn uuid(&self) -> String {
        BLE_STATUS_UUID.into()
    }

    #[zbus(property, name = "Service")]
    fn service(&self) -> OwnedObjectPath {
        OwnedObjectPath::try_from(SERVICE_PATH).unwrap()
    }

    #[zbus(property, name = "Flags")]
    fn flags(&self) -> Vec<String> {
        vec!["read".into()]
    }

    #[zbus(name = "ReadValue")]
    fn read_value(&self, options: HashMap<String, OwnedValue>) -> zbus::fdo::Result<Vec<u8>> {
        let val = serde_json::to_vec(&json!({
            "v": BLUETOOTH_PROTOCOL,
            "publicKey": self.public_key,
            "pairingMode": self.pairing.pairing_mode_active(),
        }))
        .unwrap();
        let offset = extract_u16(&options, "offset").unwrap_or(0) as usize;
        if offset > val.len() {
            return Err(zbus::fdo::Error::InvalidArgs("invalid status offset".into()));
        }
        Ok(val[offset..].to_vec())
    }
}

struct RxCharacteristic {
    engine: Arc<BlePeerEngine>,
}

#[interface(name = "org.bluez.GattCharacteristic1")]
impl RxCharacteristic {
    #[zbus(property, name = "UUID")]
    fn uuid(&self) -> String {
        BLE_RX_UUID.into()
    }

    #[zbus(property, name = "Service")]
    fn service(&self) -> OwnedObjectPath {
        OwnedObjectPath::try_from(SERVICE_PATH).unwrap()
    }

    #[zbus(property, name = "Flags")]
    fn flags(&self) -> Vec<String> {
        vec![
            "read".into(),
            "write".into(),
            "write-without-response".into(),
            "secure-read".into(),
            "secure-write".into(),
        ]
    }

    #[zbus(name = "ReadValue")]
    fn read_value(&self, options: HashMap<String, OwnedValue>) -> zbus::fdo::Result<Vec<u8>> {
        let offset = extract_u16(&options, "offset").unwrap_or(0) as usize;
        if offset > 1 {
            return Err(zbus::fdo::Error::InvalidArgs("invalid security status offset".into()));
        }
        let b = [BLUETOOTH_PROTOCOL];
        Ok(b[offset..].to_vec())
    }

    #[zbus(name = "WriteValue")]
    fn write_value(&self, value: Vec<u8>, options: HashMap<String, OwnedValue>) -> zbus::fdo::Result<()> {
        let device = extract_str_or_path(&options, "device").unwrap_or_else(|| "/unknown".into());
        self.engine.receive_frame(&device, &value);
        Ok(())
    }
}

struct TxCharacteristic {
    state: Arc<TxState>,
}

#[interface(name = "org.bluez.GattCharacteristic1")]
impl TxCharacteristic {
    #[zbus(property, name = "UUID")]
    fn uuid(&self) -> String {
        BLE_TX_UUID.into()
    }

    #[zbus(property, name = "Service")]
    fn service(&self) -> OwnedObjectPath {
        OwnedObjectPath::try_from(SERVICE_PATH).unwrap()
    }

    #[zbus(property, name = "Flags")]
    fn flags(&self) -> Vec<String> {
        vec!["notify".into(), "secure-read".into()]
    }

    #[zbus(property, name = "Value")]
    fn value(&self) -> Vec<u8> {
        self.state.value.lock().unwrap().clone()
    }

    #[zbus(property, name = "Notifying")]
    fn notifying(&self) -> bool {
        self.state.notifying.load(Ordering::Relaxed)
    }

    #[zbus(name = "StartNotify")]
    async fn start_notify(&self, #[zbus(signal_emitter)] emitter: SignalEmitter<'_>) {
        if !self.state.notifying.swap(true, Ordering::SeqCst) {
            let _ = self.notifying_changed(&emitter).await;
            self.state.live_wake.notify_waiters();
        }
    }

    #[zbus(name = "StopNotify")]
    async fn stop_notify(&self, #[zbus(signal_emitter)] emitter: SignalEmitter<'_>) {
        if self.state.notifying.swap(false, Ordering::SeqCst) {
            let _ = self.notifying_changed(&emitter).await;
            if let Some(cb) = self.state.on_stop.lock().unwrap().clone() {
                cb();
            }
        }
    }
}

struct Advertisement {
    pairing: Arc<PairingCoordinator>,
}

#[interface(name = "org.bluez.LEAdvertisement1")]
impl Advertisement {
    #[zbus(property, name = "Type")]
    fn adv_type(&self) -> String {
        "peripheral".into()
    }

    #[zbus(property, name = "ServiceUUIDs")]
    fn service_uuids(&self) -> Vec<String> {
        vec![if self.pairing.pairing_mode_active() {
            BLE_PAIRING_UUID.into()
        } else {
            BLE_SERVICE_UUID.into()
        }]
    }

    #[zbus(property, name = "LocalName")]
    fn local_name(&self) -> String {
        if self.pairing.pairing_mode_active() {
            get_device_name()
        } else {
            String::new()
        }
    }

    #[zbus(property, name = "Discoverable")]
    fn discoverable(&self) -> bool {
        self.pairing.pairing_mode_active()
    }

    #[zbus(property, name = "MinInterval")]
    fn min_interval(&self) -> u32 {
        100
    }

    #[zbus(property, name = "MaxInterval")]
    fn max_interval(&self) -> u32 {
        150
    }

    #[zbus(name = "Release")]
    fn release(&self) {
        eprintln!("vamosd: bluez advertisement released");
    }
}

struct PairingAgent {
    pairing: Arc<PairingCoordinator>,
}

#[interface(name = "org.bluez.Agent1")]
impl PairingAgent {
    #[zbus(name = "Release")]
    fn release(&self) {
        self.pairing.cancel(None);
    }

    #[zbus(name = "RequestConfirmation")]
    async fn request_confirmation(
        &self,
        device: OwnedObjectPath,
        passkey: u32,
    ) -> zbus::fdo::Result<()> {
        if !self.pairing.pairing_mode_active() {
            return Err(zbus::fdo::Error::Failed("physical pairing mode is not active".into()));
        }
        self.pairing
            .request_confirmation(device.as_str(), passkey)
            .await
            .map_err(|_| {
                zbus::fdo::Error::Failed("Physical confirmation was canceled or expired".into())
            })
    }

    #[zbus(name = "RequestAuthorization")]
    fn request_authorization(&self, _device: OwnedObjectPath) -> zbus::fdo::Result<()> {
        Err(zbus::fdo::Error::Failed("Numeric Comparison is required".into()))
    }

    #[zbus(name = "AuthorizeService")]
    fn authorize_service(&self, _device: OwnedObjectPath, uuid: String) -> zbus::fdo::Result<()> {
        if !uuid.eq_ignore_ascii_case(BLE_SERVICE_UUID) {
            return Err(zbus::fdo::Error::Failed("service is not authorized".into()));
        }
        Ok(())
    }

    #[zbus(name = "Cancel")]
    fn cancel(&self) {
        self.pairing.cancel(None);
    }
}

fn extract_u16(map: &HashMap<String, OwnedValue>, key: &str) -> Option<u16> {
    let v = map.get(key)?;
    match &**v {
        ZValue::U16(n) => Some(*n),
        ZValue::U32(n) => u16::try_from(*n).ok(),
        ZValue::I32(n) => u16::try_from(*n).ok(),
        _ => None,
    }
}

fn extract_str_or_path(map: &HashMap<String, OwnedValue>, key: &str) -> Option<String> {
    let v = map.get(key)?;
    match &**v {
        ZValue::ObjectPath(p) => Some(p.as_str().to_string()),
        ZValue::Str(s) => Some(s.as_str().to_string()),
        _ => None,
    }
}

// ---- BLE Peer Engine ----

struct BleState {
    assembler: FrameAssembler,
    sessions: HashMap<String, SecureSession>,
    peer_devices: HashMap<String, String>,
    active_peers: HashMap<String, f64>,
}

pub struct BlePeerEngine {
    agent: Arc<AgentContext>,
    pairing: Arc<PairingCoordinator>,
    tx: Arc<TxState>,
    state: Mutex<BleState>,
    incoming_tx: mpsc::Sender<(String, Vec<u8>)>,
    incoming_rx: tokio::sync::Mutex<Option<mpsc::Receiver<(String, Vec<u8>)>>>,
    term_rx: tokio::sync::Mutex<Option<mpsc::Receiver<(String, Value)>>>,
    pub terminal_manager: Arc<TerminalManager>,
    rpc_active: AtomicUsize,
    dongle_id: String,
    rt_handle: Mutex<Option<tokio::runtime::Handle>>,
}

impl BlePeerEngine {
    fn new(
        agent: Arc<AgentContext>,
        pairing: Arc<PairingCoordinator>,
        tx: Arc<TxState>,
    ) -> Arc<Self> {
        let (incoming_tx, incoming_rx) = mpsc::channel(64);
        let (term_tx, term_rx) = mpsc::channel(64);
        let t_tx = term_tx.clone();
        let send_term: Arc<dyn Fn(&str, Value) + Send + Sync> = Arc::new(move |peer, body| {
            let _ = t_tx.try_send((peer.to_string(), body));
        });
        let terminal_manager = Arc::new(TerminalManager::new(Arc::clone(&agent.program), send_term));
        let dongle_id = agent.identity.identity().to_string();
        let engine = Arc::new(Self {
            agent,
            pairing,
            tx: Arc::clone(&tx),
            state: Mutex::new(BleState {
                assembler: FrameAssembler::new(),
                sessions: HashMap::new(),
                peer_devices: HashMap::new(),
                active_peers: HashMap::new(),
            }),
            incoming_tx,
            incoming_rx: tokio::sync::Mutex::new(Some(incoming_rx)),
            term_rx: tokio::sync::Mutex::new(Some(term_rx)),
            terminal_manager,
            rpc_active: AtomicUsize::new(0),
            dongle_id,
            rt_handle: Mutex::new(None),
        });
        let e_stop = Arc::clone(&engine);
        *tx.on_stop.lock().unwrap() = Some(Arc::new(move || {
            e_stop.clear_active_peers();
        }));
        engine
    }

    pub fn post(self: &Arc<Self>, peer: &str, body: Value) -> bool {
        let has_peer = self.state.lock().unwrap().peer_devices.contains_key(peer);
        if !has_peer {
            return false;
        }
        let handle = self.rt_handle.lock().unwrap().clone();
        let Some(h) = handle else {
            return false;
        };
        let me = Arc::clone(self);
        let p = peer.to_string();
        h.spawn(async move {
            let _ = me.send_body(&p, &body, None, false).await;
        });
        true
    }

    pub fn receive_frame(&self, device: &str, frame: &[u8]) {
        let res = self.state.lock().unwrap().assembler.feed(device, frame);
        match res {
            Ok(Some(payload)) => {
                let _ = self.incoming_tx.try_send((device.to_string(), payload));
            }
            Ok(None) => {}
            Err(e) => {
                eprintln!("vamosd: ble invalid frame from {device}: {e}");
            }
        }
    }

    pub fn clear_active_peers(&self) {
        {
            let mut st = self.state.lock().unwrap();
            st.active_peers.clear();
            st.sessions.clear();
            st.peer_devices.clear();
        }
        self.terminal_manager.close_all();
    }

    pub fn disconnect(&self, device: &str) {
        let removed_peers: Vec<String> = {
            let mut st = self.state.lock().unwrap();
            st.sessions.remove(device);
            st.assembler.forget(device);
            let peers: Vec<String> = st
                .peer_devices
                .iter()
                .filter(|(_, d)| d.as_str() == device)
                .map(|(p, _)| p.clone())
                .collect();
            for p in &peers {
                st.peer_devices.remove(p);
                st.active_peers.remove(p);
            }
            peers
        };
        for p in removed_peers {
            self.terminal_manager.close_peer(&p);
        }
        self.pairing.cancel_pending(Some(device));
    }

    async fn send_body(
        &self,
        recipient: &str,
        body: &Value,
        expected_sid: Option<&str>,
        allow_unauthorized: bool,
    ) -> bool {
        if !allow_unauthorized && !connecting_apps().contains(recipient) {
            return false;
        }
        let wrapped = {
            let mut st = self.state.lock().unwrap();
            let Some(dev) = st.peer_devices.get(recipient).cloned() else {
                return false;
            };
            let Some(sess) = st.sessions.get_mut(&dev) else {
                return false;
            };
            if !sess.ready(recipient) {
                return false;
            }
            if expected_sid.is_some_and(|e| sess.session_id(recipient).as_deref() != Some(e)) {
                return false;
            }
            let plain = serde_json::to_string(body).unwrap();
            let Ok(enc) = sess.encrypt(recipient, &plain, expected_sid) else {
                return false;
            };
            wrap_peer(&enc)
        };
        self.tx.send_text(&wrapped, false).await
    }

    async fn send_error(&self, recipient: &str, err: RpcError, req_id: Option<Value>) {
        let _ = self
            .send_body(
                recipient,
                &json!({
                    "type": "ble-error",
                    "id": req_id.unwrap_or(Value::Null),
                    "error": err.to_value(),
                }),
                None,
                true,
            )
            .await;
    }

    async fn handle_hello(&self) {
        let resp = serde_json::to_string(&json!({
            "type": "hello",
            "v": BLUETOOTH_PROTOCOL,
            "publicKey": self.dongle_id,
            "deviceType": device_type(),
            "name": get_device_name(),
            "maxFrameBytes": BLE_MAX_FRAME_BYTES,
        }))
        .unwrap();
        let _ = self.tx.send_text(&resp, true).await;
    }

    fn complete_confirmed_rebond(&self, device: &str) {
        if self.pairing.consume(device) {
            self.pairing.disable_pairing_mode(true);
        }
    }

    async fn handle_pair_request(
        &self,
        sender: &str,
        body: &Value,
        device: &str,
        already_write: bool,
    ) -> Result<(), RpcError> {
        let req_id = body
            .get("id")
            .and_then(Value::as_str)
            .ok_or_else(|| RpcError::new(-32000, "pair request ID is missing"))?;
        if body.get("publicKey").and_then(Value::as_str) != Some(sender) {
            return Err(RpcError::new(-32000, "pair request sender mismatch"));
        }
        if !is_identity(sender) {
            return Err(RpcError::new(-32000, "invalid app public key"));
        }
        if req_id.is_empty() || req_id.len() > 64 {
            return Err(RpcError::new(-32000, "invalid pairing request ID"));
        }
        let label = body.get("label").and_then(Value::as_str).map(ToString::to_string);
        if label.as_ref().is_some_and(|l| l.len() > 80) {
            return Err(RpcError::new(-32000, "pairing label is too long"));
        }

        if already_write {
            self.complete_confirmed_rebond(device);
        } else {
            if !self.pairing.pairing_mode_active() {
                return Err(RpcError::new(-32003, "Pairing mode is not active"));
            }
            if !self.pairing.consume(device) {
                return Err(RpcError::new(
                    -32004,
                    "Bluetooth is connected, but this app needs a new pairing. Forget this device in your phone's Bluetooth settings and pair again in Asius. Match the six digits, then hold the device button for three seconds.",
                ));
            }
            let spk = body
                .get("storagePublicKey")
                .and_then(Value::as_str)
                .ok_or_else(|| {
                    self.pairing.failed(device);
                    RpcError::new(-32000, "Invalid recording public key")
                })?;
            if let Err(e) = self.agent.program.require_idle() {
                self.pairing.failed(device);
                return Err(e);
            }
            if let Err(e) = authorize_app(sender, spk, Permissions::FULL, label, None) {
                self.pairing.failed(device);
                return Err(RpcError::new(-32000, e));
            }
            self.agent.wake_relay();
            self.pairing.disable_pairing_mode(true);
            eprintln!("vamosd: ble paired {sender} ({req_id})");
        }

        self.state
            .lock()
            .unwrap()
            .active_peers
            .insert(sender.to_string(), mono_s());
        self.tx.live_wake.notify_waiters();
        let perms = app_permissions(sender)
            .map(Permissions::to_value)
            .unwrap_or(Value::Null);
        let _ = self
            .send_body(
                sender,
                &json!({
                    "type": "pair-response",
                    "publicKey": self.dongle_id,
                    "deviceType": device_type(),
                    "name": get_device_name(),
                    "permissions": perms,
                }),
                None,
                false,
            )
            .await;
        Ok(())
    }

    async fn handle_rpc(&self, sender: &str, body: Value) {
        let sid = {
            let st = self.state.lock().unwrap();
            let dev = st.peer_devices.get(sender).map(String::as_str).unwrap_or("");
            st.sessions.get(dev).and_then(|s| s.session_id(sender))
        };
        let Some(sid) = sid else { return };

        if bluetooth_blocked(&body) {
            let _ = self
                .send_body(
                    sender,
                    &json!({
                        "jsonrpc": "2.0",
                        "id": body.get("id").cloned().unwrap_or(Value::Null),
                        "error": { "code": -32000, "message": "Live video requires a network connection" },
                    }),
                    Some(&sid),
                    false,
                )
                .await;
            return;
        }
        let method = body.get("method").and_then(Value::as_str).unwrap_or("");
        let limited = !self.agent.program.provides(method);
        if limited {
            let cur = self.rpc_active.fetch_add(1, Ordering::SeqCst);
            if cur >= 4 {
                self.rpc_active.fetch_sub(1, Ordering::SeqCst);
                let _ = self
                    .send_body(
                        sender,
                        &json!({
                            "jsonrpc": "2.0",
                            "id": body.get("id").cloned().unwrap_or(Value::Null),
                            "error": { "code": -32000, "message": "Too many requests. Try again." },
                        }),
                        Some(&sid),
                        false,
                    )
                    .await;
                return;
            }
        }
        let ag = Arc::clone(&self.agent);
        let snd = sender.to_string();
        let resp = tokio::task::spawn_blocking(move || ag.route(&snd, "bluetooth", &body))
            .await
            .unwrap_or_else(|_| json!({ "jsonrpc": "2.0", "id": Value::Null, "error": { "code": -32000, "message": "Internal error" } }));
        if limited {
            self.rpc_active.fetch_sub(1, Ordering::SeqCst);
        }
        let _ = self.send_body(sender, &resp, Some(&sid), false).await;
    }

    async fn handle_authenticated(
        &self,
        sender: &str,
        body: Value,
        device: &str,
    ) -> Result<(), RpcError> {
        let perms = app_permissions(sender);
        let authorized = perms.is_some_and(|p| p.read);
        let mtype = body.get("type").and_then(Value::as_str).unwrap_or("");
        if mtype == "ble-pair-request" {
            return self
                .handle_pair_request(sender, &body, device, perms.is_some_and(|p| p.write))
                .await;
        }
        if !authorized {
            return Err(RpcError::new(-32002, "App is not authorized"));
        }
        self.state
            .lock()
            .unwrap()
            .active_peers
            .insert(sender.to_string(), mono_s());
        self.tx.live_wake.notify_waiters();

        if mtype == "ble-session" {
            self.complete_confirmed_rebond(device);
            let _ = self
                .send_body(
                    sender,
                    &json!({
                        "type": "ble-session",
                        "ready": true,
                        "id": body.get("id").cloned().unwrap_or(Value::Null),
                    }),
                    None,
                    false,
                )
                .await;
        } else if mtype == "ble-ping" {
            let _ = self
                .send_body(
                    sender,
                    &json!({
                        "type": "ble-pong",
                        "id": body.get("id").cloned().unwrap_or(Value::Null),
                    }),
                    None,
                    false,
                )
                .await;
        } else if body.get("method").and_then(Value::as_str).is_some() {
            self.handle_rpc(sender, body).await;
        } else if mtype == "event"
            && body.get("name").and_then(Value::as_str) == Some("terminal")
            && perms.is_some_and(|p| p.write)
        {
            let payload = body.get("payload").cloned().unwrap_or(Value::Null);
            let tm = Arc::clone(&self.terminal_manager);
            let snd = sender.to_string();
            tokio::task::spawn_blocking(move || {
                tm.handle(&snd, &payload, &snd);
            });
        }
        Ok(())
    }

    async fn handle_encrypted(&self, payload_text: &str, device: &str) {
        let Ok(wire) = unwrap_peer(payload_text, &self.dongle_id) else {
            return;
        };
        let outcome = {
            let mut st = self.state.lock().unwrap();
            if !st.sessions.contains_key(device) {
                if st.sessions.len() >= 8 {
                    return;
                }
                st.sessions.insert(
                    device.to_string(),
                    SecureSession::new(&self.agent.identity, "bluetooth"),
                );
            }
            st.sessions
                .get_mut(device)
                .unwrap()
                .receive(&self.agent.identity, &wire)
        };

        match outcome {
            Ok(ReceiveOutcome::Reply { reply, .. }) => {
                let _ = self.tx.send_text(&wrap_peer(&reply), false).await;
            }
            Ok(ReceiveOutcome::Data { peer, text }) => {
                self.state
                    .lock()
                    .unwrap()
                    .peer_devices
                    .insert(peer.clone(), device.to_string());
                let parsed: Value = match serde_json::from_str::<Value>(&text) {
                    Ok(v) if v.is_object() => v,
                    _ => {
                        self.send_error(&peer, RpcError::new(-32000, "Invalid session body"), None)
                            .await;
                        self.cleanup_unauthorized(&peer, device);
                        return;
                    }
                };
                let is_rpc = parsed.get("jsonrpc").and_then(Value::as_str) == Some("2.0");
                let req_id = parsed.get("id").cloned();
                if let Err(err) = self.handle_authenticated(&peer, parsed, device).await {
                    if is_rpc {
                        let _ = self
                            .send_body(
                                &peer,
                                &json!({
                                    "jsonrpc": "2.0",
                                    "id": req_id.unwrap_or(Value::Null),
                                    "error": err.to_value(),
                                }),
                                None,
                                true,
                            )
                            .await;
                    } else {
                        self.send_error(&peer, err, req_id).await;
                    }
                }
                self.cleanup_unauthorized(&peer, device);
            }
            Ok(ReceiveOutcome::Ready { .. }) | Err(_) => {}
        }
    }

    fn cleanup_unauthorized(&self, peer: &str, device: &str) {
        if !connecting_apps().contains(peer) {
            {
                let mut st = self.state.lock().unwrap();
                if let Some(sess) = st.sessions.get_mut(device) {
                    sess.forget(peer);
                }
                st.peer_devices.remove(peer);
            }
            self.terminal_manager.close_peer(peer);
        }
    }

    pub async fn run(self: Arc<Self>, stop: Arc<AtomicBool>, stop_notify: Arc<Notify>) {
        *self.rt_handle.lock().unwrap() = Some(tokio::runtime::Handle::current());
        let mut incoming_rx = self.incoming_rx.lock().await.take().unwrap();
        let mut term_rx = self.term_rx.lock().await.take().unwrap();

        let e_msg = Arc::clone(&self);
        let s_msg = Arc::clone(&stop);
        let sn_msg = Arc::clone(&stop_notify);
        let msg_task = tokio::spawn(async move {
            let pending_sem = Arc::new(tokio::sync::Semaphore::new(32));
            while !s_msg.load(Ordering::Relaxed) {
                let item = tokio::select! {
                    v = incoming_rx.recv() => v,
                    _ = sn_msg.notified() => None,
                };
                let Some((device, raw)) = item else { break };
                let Ok(text) = ble_decode_message(&raw) else {
                    continue;
                };
                let is_hello = serde_json::from_str::<Value>(&text)
                    .ok()
                    .and_then(|v| v.get("type").and_then(Value::as_str).map(|s| s == "hello"))
                    .unwrap_or(false);
                if is_hello {
                    e_msg.handle_hello().await;
                } else if let Ok(permit) = Arc::clone(&pending_sem).try_acquire_owned() {
                    let me = Arc::clone(&e_msg);
                    tokio::spawn(async move {
                        let _p = permit;
                        me.handle_encrypted(&text, &device).await;
                    });
                }
            }
        });

        let e_term = Arc::clone(&self);
        let s_term = Arc::clone(&stop);
        let sn_term = Arc::clone(&stop_notify);
        let term_task = tokio::spawn(async move {
            while !s_term.load(Ordering::Relaxed) {
                let item = tokio::select! {
                    v = term_rx.recv() => v,
                    _ = sn_term.notified() => None,
                };
                let Some((peer, body)) = item else { break };
                if !app_permissions(&peer).is_some_and(|p| p.write) {
                    e_term.terminal_manager.close_peer(&peer);
                    continue;
                }
                let _ = e_term.send_body(&peer, &body, None, false).await;
            }
        });

        let e_live = Arc::clone(&self);
        let s_live = Arc::clone(&stop);
        let sn_live = Arc::clone(&stop_notify);
        let live_task = tokio::spawn(async move {
            let mut encoders: HashMap<String, (String, LiveStateEncoder)> = HashMap::new();
            while !s_live.load(Ordering::Relaxed) {
                let has_work = e_live.tx.notifying.load(Ordering::Relaxed)
                    && !e_live.state.lock().unwrap().active_peers.is_empty();
                if !has_work {
                    tokio::select! {
                        _ = e_live.tx.live_wake.notified() => {}
                        _ = sn_live.notified() => break,
                    }
                    continue;
                }
                let started = Instant::now();
                let now = mono_s();
                let peers_sids: Vec<(String, String)> = {
                    let mut st = e_live.state.lock().unwrap();
                    st.active_peers
                        .retain(|_, seen| now - *seen < ACTIVE_PEER_SECONDS);
                    let allowed = connecting_apps();
                    st.active_peers
                        .keys()
                        .filter(|p| allowed.contains(*p))
                        .filter_map(|p| {
                            let dev = st.peer_devices.get(p)?;
                            let sid = st.sessions.get(dev)?.session_id(p)?;
                            Some((p.clone(), sid))
                        })
                        .collect()
                };
                if e_live.tx.notifying.load(Ordering::Relaxed) && !peers_sids.is_empty() {
                    let ag = Arc::clone(&e_live.agent);
                    if let Ok(snap) = tokio::task::spawn_blocking(move || ag.live_snapshot()).await
                    {
                        for (peer, sid) in &peers_sids {
                            let entry = encoders.entry(peer.clone()).or_insert_with(|| {
                                (sid.clone(), LiveStateEncoder::new())
                            });
                            if entry.0 != *sid {
                                *entry = (sid.clone(), LiveStateEncoder::new());
                            }
                            let encoded = entry.1.encode(snap.clone(), mono_s());
                            let _ = e_live
                                .send_body(
                                    peer,
                                    &json!({
                                        "type": "event",
                                        "name": "liveState",
                                        "payload": encoded,
                                    }),
                                    None,
                                    false,
                                )
                                .await;
                        }
                    }
                }
                let active_set: HashMap<String, f64> =
                    e_live.state.lock().unwrap().active_peers.clone();
                encoders.retain(|p, _| active_set.contains_key(p));

                let wait = LIVE_STATE_INTERVAL
                    .saturating_sub(started.elapsed())
                    .max(Duration::from_millis(10));
                tokio::select! {
                    _ = tokio::time::sleep(wait) => {}
                    _ = sn_live.notified() => break,
                }
            }
        });

        stop_notify.notified().await;
        msg_task.abort();
        term_task.abort();
        live_task.abort();
        let _ = msg_task.await;
        let _ = term_task.await;
        let _ = live_task.await;
        *self.rt_handle.lock().unwrap() = None;
    }
}

// ---- BlueZ System Bus Management ----

async fn find_adapter(conn: &Connection) -> Result<String, zbus::Error> {
    let reply = conn
        .call_method(
            Some(BLUEZ_SERVICE),
            "/",
            Some("org.freedesktop.DBus.ObjectManager"),
            "GetManagedObjects",
            &(),
        )
        .await?;
    let objs: ManagedObjects = reply.body().deserialize()?;
    for (path, ifaces) in objs {
        let has_gatt = ifaces
            .keys()
            .any(|k| k.as_str() == "org.bluez.GattManager1");
        let has_adv = ifaces
            .keys()
            .any(|k| k.as_str() == "org.bluez.LEAdvertisingManager1");
        if has_gatt && has_adv {
            return Ok(path.as_str().to_string());
        }
    }
    Err(zbus::Error::Failure("no BLE peripheral adapter".into()))
}

async fn has_bluez_owner(conn: &Connection) -> bool {
    conn.call_method(
        Some("org.freedesktop.DBus"),
        "/org/freedesktop/DBus",
        Some("org.freedesktop.DBus"),
        "NameHasOwner",
        &(BLUEZ_SERVICE,),
    )
    .await
    .and_then(|r| r.body().deserialize::<bool>())
    .unwrap_or(false)
}

async fn set_adapter_prop(
    conn: &Connection,
    adapter: &str,
    prop: &str,
    val: ZValue<'_>,
) -> Result<(), zbus::Error> {
    conn.call_method(
        Some(BLUEZ_SERVICE),
        adapter,
        Some("org.freedesktop.DBus.Properties"),
        "Set",
        &("org.bluez.Adapter1", prop, val),
    )
    .await?;
    Ok(())
}

async fn connected_device_count(conn: &Connection, adapter: &str) -> Result<usize, zbus::Error> {
    let reply = conn
        .call_method(
            Some(BLUEZ_SERVICE),
            "/",
            Some("org.freedesktop.DBus.ObjectManager"),
            "GetManagedObjects",
            &(),
        )
        .await?;
    let objs: ManagedObjects = reply.body().deserialize()?;
    let prefix = format!("{adapter}/dev_");
    let mut count = 0usize;
    for (path, ifaces) in objs {
        if !path.as_str().starts_with(&prefix) {
            continue;
        }
        for (iname, props) in ifaces {
            if iname.as_str() == "org.bluez.Device1" {
                if let Some(v) = props.get("Connected") {
                    if let ZValue::Bool(true) = &**v {
                        count += 1;
                    }
                }
            }
        }
    }
    Ok(count)
}

async fn refresh_advertisement(conn: &Connection, adapter: &str) -> Result<(), zbus::Error> {
    let adv = ObjectPath::try_from(ADVERTISEMENT_PATH).unwrap();
    let _ = conn
        .call_method(
            Some(BLUEZ_SERVICE),
            adapter,
            Some("org.bluez.LEAdvertisingManager1"),
            "UnregisterAdvertisement",
            &(&adv,),
        )
        .await;
    let empty: HashMap<&str, ZValue<'_>> = HashMap::new();
    conn.call_method(
        Some(BLUEZ_SERVICE),
        adapter,
        Some("org.bluez.LEAdvertisingManager1"),
        "RegisterAdvertisement",
        &(&adv, empty),
    )
    .await?;
    Ok(())
}

async fn unregister_bluez(conn: &Connection, adapter: &str) {
    let adv = ObjectPath::try_from(ADVERTISEMENT_PATH).unwrap();
    let app = ObjectPath::try_from(APPLICATION_PATH).unwrap();
    let agent = ObjectPath::try_from(AGENT_PATH).unwrap();
    let _ = conn
        .call_method(
            Some(BLUEZ_SERVICE),
            adapter,
            Some("org.bluez.LEAdvertisingManager1"),
            "UnregisterAdvertisement",
            &(&adv,),
        )
        .await;
    let _ = conn
        .call_method(
            Some(BLUEZ_SERVICE),
            adapter,
            Some("org.bluez.GattManager1"),
            "UnregisterApplication",
            &(&app,),
        )
        .await;
    let _ = conn
        .call_method(
            Some(BLUEZ_SERVICE),
            "/org/bluez",
            Some("org.bluez.AgentManager1"),
            "UnregisterAgent",
            &(&agent,),
        )
        .await;
}

pub async fn run_bluez(
    agent: Arc<AgentContext>,
    pairing: Arc<PairingCoordinator>,
    engine_slot: Arc<Mutex<Option<Arc<BlePeerEngine>>>>,
    stop: Arc<AtomicBool>,
) {
    while !stop.load(Ordering::Relaxed) {
        let conn = match Connection::system().await {
            Ok(c) => c,
            Err(e) => {
                eprintln!("vamosd: D-Bus system bus unavailable: {e}");
                tokio::time::sleep(STARTUP_RETRY).await;
                continue;
            }
        };

        // Wait until org.bluez owns a BLE peripheral adapter
        let mut adapter_opt = None;
        while !stop.load(Ordering::Relaxed) {
            if has_bluez_owner(&conn).await {
                if let Ok(a) = find_adapter(&conn).await {
                    adapter_opt = Some(a);
                    break;
                }
            }
            tokio::time::sleep(STARTUP_RETRY).await;
        }
        let Some(adapter) = adapter_opt else { break };

        let tx = TxState::new();
        *tx.conn.lock().unwrap() = Some(conn.clone());
        let engine = BlePeerEngine::new(Arc::clone(&agent), Arc::clone(&pairing), Arc::clone(&tx));
        *engine_slot.lock().unwrap() = Some(Arc::clone(&engine));

        let (rej_tx, mut rej_rx) = mpsc::unbounded_channel::<String>();
        pairing.set_reject_sender(Some(rej_tx));

        // Export ObjectManager at /ai/asius/ble + GATT objects + Advertisement + Agent
        let srv = conn.object_server();
        let export_res: Result<(), zbus::Error> = async {
            srv.at(SERVICE_PATH, GattService).await?;
            srv.at(
                STATUS_PATH,
                StatusCharacteristic {
                    public_key: agent.identity.identity().to_string(),
                    pairing: Arc::clone(&pairing),
                },
            )
            .await?;
            srv.at(RX_PATH, RxCharacteristic { engine: Arc::clone(&engine) })
                .await?;
            srv.at(TX_PATH, TxCharacteristic { state: Arc::clone(&tx) })
                .await?;
            srv.at(APPLICATION_PATH, ObjectManager).await?;
            srv.at(
                ADVERTISEMENT_PATH,
                Advertisement { pairing: Arc::clone(&pairing) },
            )
            .await?;
            srv.at(AGENT_PATH, PairingAgent { pairing: Arc::clone(&pairing) })
                .await?;
            Ok(())
        }
        .await;

        if let Err(e) = export_res {
            eprintln!("vamosd: ble export failed: {e}");
            tokio::time::sleep(REGISTER_RETRY).await;
            continue;
        }

        // Register with BlueZ
        let initial_name = get_device_name();
        let initial_pairing = pairing.pairing_mode_active();
        let reg_res: Result<(), zbus::Error> = async {
            set_adapter_prop(&conn, &adapter, "Powered", ZValue::Bool(true)).await?;
            set_adapter_prop(&conn, &adapter, "Alias", ZValue::from(initial_name.as_str())).await?;
            set_adapter_prop(&conn, &adapter, "Pairable", ZValue::Bool(initial_pairing)).await?;
            let agent_p = ObjectPath::try_from(AGENT_PATH).unwrap();
            conn.call_method(
                Some(BLUEZ_SERVICE),
                "/org/bluez",
                Some("org.bluez.AgentManager1"),
                "RegisterAgent",
                &(&agent_p, "DisplayYesNo"),
            )
            .await?;
            conn.call_method(
                Some(BLUEZ_SERVICE),
                "/org/bluez",
                Some("org.bluez.AgentManager1"),
                "RequestDefaultAgent",
                &(&agent_p,),
            )
            .await?;
            let app_p = ObjectPath::try_from(APPLICATION_PATH).unwrap();
            let empty: HashMap<&str, ZValue<'_>> = HashMap::new();
            conn.call_method(
                Some(BLUEZ_SERVICE),
                adapter.as_str(),
                Some("org.bluez.GattManager1"),
                "RegisterApplication",
                &(&app_p, &empty),
            )
            .await?;
            let adv_p = ObjectPath::try_from(ADVERTISEMENT_PATH).unwrap();
            conn.call_method(
                Some(BLUEZ_SERVICE),
                adapter.as_str(),
                Some("org.bluez.LEAdvertisingManager1"),
                "RegisterAdvertisement",
                &(&adv_p, &empty),
            )
            .await?;
            Ok(())
        }
        .await;

        if let Err(e) = reg_res {
            eprintln!("vamosd: bluez registration failed: {e}");
            unregister_bluez(&conn, &adapter).await;
            tokio::time::sleep(REGISTER_RETRY).await;
            continue;
        }
        eprintln!("vamosd: bluetooth ready ({adapter}, {BLE_SERVICE_UUID})");

        // Add D-Bus signal match rules for disconnects and BlueZ restarts
        for rule in [
            "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager',member='InterfacesAdded'",
            "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'",
            "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',arg0='org.bluez.Device1'",
            "type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluez'",
        ] {
            let _ = conn
                .call_method(
                    Some("org.freedesktop.DBus"),
                    "/org/freedesktop/DBus",
                    Some("org.freedesktop.DBus"),
                    "AddMatch",
                    &(rule,),
                )
                .await;
        }

        let session_stop = Arc::new(AtomicBool::new(false));
        let session_stop_n = Arc::new(Notify::new());

        // Spawn BlePeerEngine
        let eng_task = tokio::spawn(Arc::clone(&engine).run(
            Arc::clone(&session_stop),
            Arc::clone(&session_stop_n),
        ));

        // Spawn failed-pairing RemoveDevice helper
        let rej_conn = conn.clone();
        let rej_adapter = adapter.clone();
        let rej_task = tokio::spawn(async move {
            while let Some(dev) = rej_rx.recv().await {
                if let Ok(p) = ObjectPath::try_from(dev.as_str()) {
                    let _ = rej_conn
                        .call_method(
                            Some(BLUEZ_SERVICE),
                            rej_adapter.as_str(),
                            Some("org.bluez.Adapter1"),
                            "RemoveDevice",
                            &(&p,),
                        )
                        .await;
                }
            }
        });

        // Spawn BlueZ signal watcher
        let w_conn = conn.clone();
        let w_adapter = adapter.clone();
        let w_engine = Arc::clone(&engine);
        let w_pairing = Arc::clone(&pairing);
        let lost_notify = Arc::new(Notify::new());
        let w_lost = Arc::clone(&lost_notify);
        let watch_task = tokio::spawn(async move {
            let mut stream = MessageStream::from(&w_conn);
            while let Some(Ok(msg)) = stream.next().await {
                let hdr = msg.header();
                if hdr.message_type() != zbus::message::Type::Signal {
                    continue;
                }
                let iface = hdr.interface().map(|i| i.as_str()).unwrap_or("");
                let member = hdr.member().map(|m| m.as_str()).unwrap_or("");
                if iface == "org.freedesktop.DBus" && member == "NameOwnerChanged" {
                    if let Ok((name, old_owner, _new_owner)) =
                        msg.body().deserialize::<(String, String, String)>()
                    {
                        if name == BLUEZ_SERVICE && !old_owner.is_empty() {
                            w_lost.notify_waiters();
                            break;
                        }
                    }
                } else if iface == "org.freedesktop.DBus.ObjectManager"
                    && member == "InterfacesRemoved"
                {
                    if let Ok((path, ifaces)) =
                        msg.body().deserialize::<(OwnedObjectPath, Vec<String>)>()
                    {
                        if path.as_str() == w_adapter
                            && ifaces.iter().any(|i| {
                                matches!(
                                    i.as_str(),
                                    "org.bluez.Adapter1"
                                        | "org.bluez.GattManager1"
                                        | "org.bluez.LEAdvertisingManager1"
                                )
                            })
                        {
                            w_lost.notify_waiters();
                            break;
                        }
                        if ifaces.iter().any(|i| i == "org.bluez.Device1") {
                            w_engine.disconnect(path.as_str());
                            w_pairing.wake_advertisement();
                        }
                    }
                } else if iface == "org.freedesktop.DBus.ObjectManager"
                    && member == "InterfacesAdded"
                {
                    w_pairing.wake_advertisement();
                } else if iface == "org.freedesktop.DBus.Properties"
                    && member == "PropertiesChanged"
                {
                    if let Ok((changed_iface, changed, _invalidated)) = msg
                        .body()
                        .deserialize::<(String, HashMap<String, OwnedValue>, Vec<String>)>()
                    {
                        if changed_iface == "org.bluez.Device1" {
                            if let Some(v) = changed.get("Connected") {
                                if let ZValue::Bool(false) = &**v {
                                    if let Some(path) = hdr.path() {
                                        w_engine.disconnect(path.as_str());
                                    }
                                }
                                w_pairing.wake_advertisement();
                            }
                        }
                    }
                }
            }
        });

        // Keep-advertising loop (also expires pairing mode & syncs lightd override)
        let mut connected: isize = 0;
        let mut last_pairing = initial_pairing;
        let mut last_name = initial_name;
        let mut first_tick = true;

        while !stop.load(Ordering::Relaxed) {
            let retry_dur = if last_pairing {
                Duration::from_millis(250)
            } else {
                Duration::from_secs(60)
            };
            if !first_tick {
                pairing.expire();
                pairing.sync_lightd_override();
                match connected_device_count(&conn, &adapter).await {
                    Ok(cur_conn) => {
                        let cur_pairing = pairing.pairing_mode_active();
                        let cur_name = get_device_name();
                        let mut failed = false;
                        if cur_pairing != last_pairing {
                            if set_adapter_prop(&conn, &adapter, "Pairable", ZValue::Bool(cur_pairing)).await.is_err() {
                                failed = true;
                            }
                        }
                        if !failed && cur_name != last_name {
                            if set_adapter_prop(&conn, &adapter, "Alias", ZValue::from(cur_name.as_str())).await.is_err() {
                                failed = true;
                            }
                        }
                        if !failed
                            && (cur_conn as isize != connected
                                || cur_name != last_name
                                || cur_pairing != last_pairing)
                        {
                            if refresh_advertisement(&conn, &adapter).await.is_ok() {
                                connected = cur_conn as isize;
                                last_pairing = cur_pairing;
                                last_name = cur_name;
                            } else {
                                connected = -1;
                            }
                        }
                    }
                    Err(_) => {
                        connected = -1;
                    }
                }
            }
            first_tick = false;
            let wait = if connected < 0 { REGISTER_RETRY } else { retry_dur };
            let lost = tokio::select! {
                _ = tokio::time::sleep(wait) => false,
                _ = pairing.adv_wake.notified() => false,
                _ = lost_notify.notified() => true,
            };
            if lost {
                eprintln!("vamosd: bluez registration lost, re-registering");
                break;
            }
        }

        pairing.set_reject_sender(None);
        session_stop.store(true, Ordering::SeqCst);
        session_stop_n.notify_waiters();
        watch_task.abort();
        rej_task.abort();
        let _ = eng_task.await;
        let _ = watch_task.await;
        let _ = rej_task.await;
        unregister_bluez(&conn, &adapter).await;
        *engine_slot.lock().unwrap() = None;
        *tx.conn.lock().unwrap() = None;

        if !stop.load(Ordering::Relaxed) {
            tokio::time::sleep(REGISTER_RETRY).await;
        }
    }
}
