//! App Session v7 (`SecureSession`), Live-State Status Stream v1 (`StatusStream`, `LiveStateEncoder`),
//! and Bluetooth Wire v1 (`bluetooth_wire`, `FrameAssembler`).

use std::collections::HashMap;

use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes256Gcm, Nonce};
use hmac::{Hmac, Mac};
use serde_json::{json, Map, Value};
use sha2::Sha384;
use vamos_ipc::clock::monotonic_ms;

use crate::pqc::{
    b64, bytes32_to_identity, canonical, hkdf_sha384, identity_to_bytes, random_bytes, random_hex,
    sha384, unb64, verify_signature, RootIdentity, XWingPrivateKey, XWingPublicKey,
    XWING_CIPHERTEXT_BYTES, XWING_PUBLIC_BYTES,
};

pub const SESSION_PROTOCOL: u64 = 7;
pub const STATUS_PROTOCOL: u64 = 1;
pub const BLUETOOTH_PROTOCOL: u8 = 1;
pub const BLE_WIRE_MAGIC: u8 = 0xa7;
pub const BLE_MAX_BYTES: usize = 256 * 1024;
pub const BLE_FRAME_START: u8 = 1;
pub const BLE_FRAME_END: u8 = 2;
pub const BLE_FRAME_HDR_LEN: usize = 6;
pub const BLE_INITIAL_FRAME_BYTES: usize = 20;
pub const BLE_MAX_FRAME_BYTES: usize = 180;

fn now_s() -> f64 {
    monotonic_ms() / 1000.0
}

fn unsigned(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let mut out = Map::new();
            for (k, val) in m {
                if k != "sig" {
                    out.insert(k.clone(), val.clone());
                }
            }
            Value::Object(out)
        }
        other => other.clone(),
    }
}

fn msg_nonce(counter: u64) -> Result<[u8; 12], String> {
    if !(1..(1u64 << 20)).contains(&counter) {
        return Err("Invalid message counter".into());
    }
    let mut nonce = [0u8; 12];
    nonce[4..12].copy_from_slice(&counter.to_be_bytes());
    Ok(nonce)
}

struct Channel {
    sid: String,
    peer: String,
    send_cipher: Aes256Gcm,
    recv_cipher: Aes256Gcm,
    created: f64,
    started: f64,
    tx: u64,
    rx: u64,
    bytes_used: u64,
}

impl Channel {
    fn usable(&self, now: f64, extra: u64) -> bool {
        (self.started < 0.0 || now - self.started < 86_400.0)
            && self.tx.max(self.rx) < (1u64 << 20) - 1
            && self.bytes_used.saturating_add(extra) <= (1u64 << 30)
    }
}

struct PendingHandshake {
    hello: Value,
    kem_sk: XWingPrivateKey,
    created: f64,
}

pub enum ReceiveOutcome {
    Reply { peer: String, reply: Value },
    Data { peer: String, text: String },
    Ready { #[allow(dead_code)] peer: String },
}

pub struct SecureSession {
    public_key: String,
    transport: &'static str,
    pending: HashMap<String, PendingHandshake>,
    active: HashMap<String, Channel>,
    candidates: HashMap<String, Channel>,
}

impl SecureSession {
    pub fn new(identity: &RootIdentity, transport: &'static str) -> Self {
        Self {
            public_key: identity.identity().to_string(),
            transport,
            pending: HashMap::new(),
            active: HashMap::new(),
            candidates: HashMap::new(),
        }
    }

    pub fn clear(&mut self) {
        self.pending.clear();
        self.active.clear();
        self.candidates.clear();
    }

    pub fn forget(&mut self, peer: &str) {
        self.active.remove(peer);
        self.pending.remove(peer);
        self.candidates.retain(|_, c| c.peer != peer);
    }

    pub fn ready(&self, peer: &str) -> bool {
        let now = now_s();
        self.active.get(peer).is_some_and(|c| c.usable(now, 0))
    }

    pub fn session_id(&self, peer: &str) -> Option<String> {
        self.active.get(peer).map(|c| c.sid.clone())
    }

    #[cfg(test)]
    pub fn start(&mut self, identity: &RootIdentity, peer: &str) -> Value {
        let now = now_s();
        let kem_sk = XWingPrivateKey::generate();
        let mut hmap = Map::new();
        hmap.insert("v".into(), json!(SESSION_PROTOCOL));
        hmap.insert("type".into(), json!("hello"));
        hmap.insert("from".into(), json!(self.public_key));
        hmap.insert("to".into(), json!(peer));
        hmap.insert("transport".into(), json!(self.transport));
        hmap.insert("nonce".into(), json!(b64(&random_bytes::<32>())));
        hmap.insert("kem".into(), json!(b64(&kem_sk.public_bytes())));
        let hello = Self::signed(identity, hmap);
        self.pending.insert(
            peer.to_string(),
            PendingHandshake {
                hello: hello.clone(),
                kem_sk,
                created: now,
            },
        );
        hello
    }

    fn prune(&mut self, now: f64) {
        self.pending.retain(|_, p| now - p.created <= 15.0);
        self.candidates.retain(|_, c| now - c.created <= 15.0);
    }

    fn activate(&mut self, mut ch: Channel, now: f64) {
        if !self.active.contains_key(&ch.peer) && self.active.len() >= 128 {
            if let Some(oldest) = self
                .active
                .iter()
                .min_by(|a, b| a.1.created.total_cmp(&b.1.created))
                .map(|(k, _)| k.clone())
            {
                self.active.remove(&oldest);
            }
        }
        if ch.started < 0.0 {
            ch.started = now;
        }
        ch.created = now;
        self.active.insert(ch.peer.clone(), ch);
    }

    fn signed(identity: &RootIdentity, mut val: Map<String, Value>) -> Value {
        val.insert("key".into(), Value::String(b64(identity.signing_public_bytes())));
        let obj = Value::Object(val.clone());
        let mut to_sign = Vec::from(&b"asius-session-xwing-v1\n"[..]);
        to_sign.extend_from_slice(&canonical(&obj));
        let sig = identity.sign(&to_sign);
        val.insert("sig".into(), Value::String(b64(&sig)));
        Value::Object(val)
    }

    fn derive(hello: &Value, welcome: &Value, shared: &[u8; 32], initiator: bool, now: f64) -> Channel {
        let pair = Value::Array(vec![unsigned(hello), unsigned(welcome)]);
        let salt = sha384(&canonical(&pair));
        let mut forward = [0u8; 32];
        let mut reverse = [0u8; 32];
        hkdf_sha384(shared, &salt, b"asius-session-xwing-v1:initiator", &mut forward);
        hkdf_sha384(shared, &salt, b"asius-session-xwing-v1:responder", &mut reverse);
        let (send_k, recv_k) = if initiator { (forward, reverse) } else { (reverse, forward) };
        let peer = (if initiator { welcome } else { hello })["from"]
            .as_str()
            .unwrap_or("")
            .to_string();
        Channel {
            sid: b64(&salt),
            peer,
            send_cipher: Aes256Gcm::new_from_slice(&send_k).unwrap(),
            recv_cipher: Aes256Gcm::new_from_slice(&recv_k).unwrap(),
            created: now,
            started: -1.0,
            tx: 0,
            rx: 0,
            bytes_used: 0,
        }
    }

    pub fn encrypt(&mut self, peer: &str, text: &str, expected_sid: Option<&str>) -> Result<Value, String> {
        let now = now_s();
        let ch = self
            .active
            .get_mut(peer)
            .ok_or_else(|| "Session is not ready".to_string())?;
        if let Some(esid) = expected_sid {
            if ch.sid != esid {
                return Err("Session changed before delivery".into());
            }
        }
        let payload = text.as_bytes();
        let sz = payload.len() as u64;
        if !ch.usable(now, sz) {
            return Err("Session key usage limit reached".into());
        }
        ch.bytes_used += sz;
        ch.created = now;
        ch.tx += 1;
        let header = json!({
            "v": SESSION_PROTOCOL,
            "type": "data",
            "from": self.public_key,
            "to": peer,
            "transport": self.transport,
            "sid": ch.sid,
            "n": ch.tx,
        });
        let aad = canonical(&header);
        let nonce_bytes = msg_nonce(ch.tx)?;
        let ct = ch
            .send_cipher
            .encrypt(Nonce::from_slice(&nonce_bytes), Payload { msg: payload, aad: &aad })
            .map_err(|_| "AES-GCM encrypt failed".to_string())?;
        let mut out = header.as_object().unwrap().clone();
        out.insert("ciphertext".into(), Value::String(b64(&ct)));
        Ok(Value::Object(out))
    }

    pub fn receive(&mut self, identity: &RootIdentity, msg: &Value) -> Result<ReceiveOutcome, String> {
        let now = now_s();
        self.prune(now);
        let obj = msg.as_object().ok_or("Invalid session context")?;
        if obj.get("v").and_then(Value::as_u64) != Some(SESSION_PROTOCOL)
            || obj.get("to").and_then(Value::as_str) != Some(self.public_key.as_str())
            || obj.get("transport").and_then(Value::as_str) != Some(self.transport)
        {
            return Err("Invalid session context".into());
        }
        let peer = obj.get("from").and_then(Value::as_str).ok_or("Invalid session context")?.to_string();
        identity_to_bytes(&peer)?;
        if peer == self.public_key {
            return Err("Reflected session".into());
        }

        let mtype = obj.get("type").and_then(Value::as_str).unwrap_or("");
        if mtype == "data" {
            let sid = obj.get("sid").and_then(Value::as_str).ok_or("Replayed or unknown session")?;
            let counter = obj.get("n").and_then(Value::as_u64).ok_or("Invalid message counter")?;
            let nonce_bytes = msg_nonce(counter)?;

            let from_active = self.active.get(&peer).is_some_and(|c| c.sid == sid);
            let mut ch = if from_active {
                self.active.remove(&peer).unwrap()
            } else {
                self.candidates.remove(sid).ok_or("Replayed or unknown session")?
            };
            if ch.peer != peer || counter <= ch.rx || !ch.usable(now, 0) {
                if from_active {
                    self.active.insert(peer, ch);
                } else {
                    self.candidates.insert(sid.to_string(), ch);
                }
                return Err("Replayed or unknown session".into());
            }
            let header = json!({
                "v": SESSION_PROTOCOL,
                "type": "data",
                "from": peer,
                "to": self.public_key,
                "transport": self.transport,
                "sid": sid,
                "n": counter,
            });
            let aad = canonical(&header);
            let ct_b64 = obj.get("ciphertext").and_then(Value::as_str).ok_or("Missing ciphertext")?;
            let ct = unb64(ct_b64)?;
            let plain = match ch
                .recv_cipher
                .decrypt(Nonce::from_slice(&nonce_bytes), Payload { msg: &ct, aad: &aad })
            {
                Ok(p) => p,
                Err(_) => {
                    if from_active {
                        self.active.insert(peer, ch);
                    } else {
                        self.candidates.insert(sid.to_string(), ch);
                    }
                    return Err("Invalid tag".into());
                }
            };
            let text = String::from_utf8(plain).map_err(|_| "Invalid UTF-8")?;
            let plen = text.len() as u64;
            if !ch.usable(now, plen) {
                return Err("Session key usage limit reached".into());
            }
            ch.bytes_used += plen;
            ch.rx = counter;
            self.activate(ch, now);
            self.candidates.retain(|_, c| c.peer != peer);
            return Ok(ReceiveOutcome::Data { peer, text });
        }

        if mtype != "hello" && mtype != "welcome" {
            return Err("Invalid handshake".into());
        }
        let nonce_raw = unb64(obj.get("nonce").and_then(Value::as_str).unwrap_or(""))?;
        let kem_raw = unb64(obj.get("kem").and_then(Value::as_str).unwrap_or(""))?;
        let expected_kem = if mtype == "hello" { XWING_PUBLIC_BYTES } else { XWING_CIPHERTEXT_BYTES };
        if nonce_raw.len() != 32 || kem_raw.len() != expected_kem {
            return Err("Invalid handshake".into());
        }
        let key_raw = unb64(obj.get("key").and_then(Value::as_str).unwrap_or(""))?;
        let sig_raw = unb64(obj.get("sig").and_then(Value::as_str).unwrap_or(""))?;
        let mut to_verify = Vec::from(&b"asius-session-xwing-v1\n"[..]);
        to_verify.extend_from_slice(&canonical(&unsigned(msg)));
        verify_signature(&peer, &key_raw, &sig_raw, &to_verify)?;

        if mtype == "hello" {
            if self.candidates.len() >= 32 {
                return Err("Too many pending sessions".into());
            }
            let pk = XWingPublicKey::from_bytes(&kem_raw)?;
            let (shared, ct) = pk.encapsulate();
            let hello_digest = b64(&sha384(&canonical(&unsigned(msg))));
            let mut wmap = Map::new();
            wmap.insert("v".into(), json!(SESSION_PROTOCOL));
            wmap.insert("type".into(), json!("welcome"));
            wmap.insert("from".into(), json!(self.public_key));
            wmap.insert("to".into(), json!(peer));
            wmap.insert("transport".into(), json!(self.transport));
            wmap.insert("hello".into(), json!(hello_digest));
            wmap.insert("nonce".into(), json!(b64(&random_bytes::<32>())));
            wmap.insert("kem".into(), json!(b64(&ct)));
            let welcome = Self::signed(identity, wmap);
            let ch = Self::derive(msg, &welcome, &shared, false, now);
            self.candidates.insert(ch.sid.clone(), ch);
            return Ok(ReceiveOutcome::Reply { peer, reply: welcome });
        }

        // welcome
        let pend = self.pending.get(&peer).ok_or("Unsolicited handshake response")?;
        let expected_h = b64(&sha384(&canonical(&unsigned(&pend.hello))));
        if obj.get("hello").and_then(Value::as_str) != Some(expected_h.as_str()) {
            return Err("Unsolicited handshake response".into());
        }
        let shared = pend.kem_sk.decapsulate(&kem_raw)?;
        let hello = pend.hello.clone();
        self.pending.remove(&peer);
        let ch = Self::derive(&hello, msg, &shared, true, now);
        self.activate(ch, now);
        Ok(ReceiveOutcome::Ready { peer })
    }
}

pub fn wrap_peer(msg: &Value) -> String {
    let from = msg["from"].as_str().unwrap_or("");
    let to = msg["to"].as_str().unwrap_or("");
    let inner = serde_json::to_string(msg).unwrap();
    serde_json::to_string(&json!({
        "type": "peer",
        "from": from,
        "to": to,
        "payload": inner,
    }))
    .unwrap()
}

pub fn unwrap_peer(raw: &str, recipient: &str) -> Result<Value, String> {
    let outer: Value = serde_json::from_str(raw).map_err(|_| "Invalid peer envelope")?;
    let obj = outer.as_object().ok_or("Invalid peer envelope")?;
    if obj.get("type").and_then(Value::as_str) != Some("peer")
        || obj.get("to").and_then(Value::as_str) != Some(recipient)
    {
        return Err("Invalid peer envelope".into());
    }
    let inner_str = obj.get("payload").and_then(Value::as_str).ok_or("Invalid peer envelope")?;
    let msg: Value = serde_json::from_str(inner_str).map_err(|_| "Invalid peer envelope")?;
    if msg.get("from").and_then(Value::as_str) != obj.get("from").and_then(Value::as_str)
        || msg.get("to").and_then(Value::as_str) != Some(recipient)
    {
        return Err("Peer envelope identity mismatch".into());
    }
    Ok(msg)
}

// ---- LiveStateEncoder & StatusStream v1 ----

fn json_diff(old: &Value, new: &Value) -> Value {
    match (old, new) {
        (Value::Object(om), Value::Object(nm)) => {
            let mut res = Map::new();
            for k in om.keys() {
                if !nm.contains_key(k) {
                    res.insert(k.clone(), Value::Null);
                }
            }
            for (k, nv) in nm {
                match om.get(k) {
                    Some(ov) if ov == nv => {}
                    Some(ov) => {
                        res.insert(k.clone(), json_diff(ov, nv));
                    }
                    None => {
                        res.insert(k.clone(), nv.clone());
                    }
                }
            }
            Value::Object(res)
        }
        _ => new.clone(),
    }
}

pub struct LiveStateEncoder {
    pub stream: String,
    pub sequence: u64,
    pub previous: Option<Value>,
    full_at: f64,
}

impl LiveStateEncoder {
    pub fn new() -> Self {
        Self {
            stream: random_hex(16),
            sequence: 0,
            previous: None,
            full_at: f64::NEG_INFINITY,
        }
    }

    pub fn encode(&mut self, snapshot: Value, now: f64) -> Value {
        let full = self.previous.is_none() || (now - self.full_at) >= 3.0;
        let changes = if full {
            snapshot.clone()
        } else {
            json_diff(self.previous.as_ref().unwrap(), &snapshot)
        };
        if full {
            self.full_at = now;
        }
        self.sequence += 1;
        let base = if full { Value::Null } else { json!(self.sequence - 1) };
        self.previous = Some(snapshot);
        json!({
            "stream": self.stream,
            "sequence": self.sequence,
            "base": base,
            "changes": changes,
            "full": full,
        })
    }
}

pub fn status_payload(packet: &Value) -> Vec<u8> {
    let mut out = Vec::from(&b"asius-status-v1\n"[..]);
    out.extend_from_slice(&canonical(packet));
    out
}

pub fn status_tag_from_payload(mac_key: &[u8; 32], payload: &[u8]) -> String {
    let mut mac = <Hmac<Sha384> as Mac>::new_from_slice(mac_key).unwrap();
    mac.update(payload);
    let dig = mac.finalize().into_bytes();
    b64(&dig[..32])
}

pub struct StatusStream {
    pub owner: String,
    pub key: [u8; 32],
    cipher: Aes256Gcm,
    pub epoch: String,
    created: f64,
    pub counter: u64,
    pub bytes_used: u64,
    pub revision: i64,
    pub encoder: LiveStateEncoder,
}

impl StatusStream {
    pub fn new(owner: String) -> Self {
        let key = random_bytes::<32>();
        let cipher = Aes256Gcm::new_from_slice(&key).unwrap();
        Self {
            owner,
            key,
            cipher,
            epoch: b64(&random_bytes::<16>()),
            created: now_s(),
            counter: 0,
            bytes_used: 0,
            revision: -1,
            encoder: LiveStateEncoder::new(),
        }
    }

    pub fn expired(&self, extra: u64) -> bool {
        let now = now_s();
        (now - self.created) >= 86_400.0
            || self.counter >= (1u64 << 20) - 1
            || self.bytes_used.saturating_add(extra) > (1u64 << 30)
    }

    pub fn installation(&self, mac: &[u8; 32]) -> Value {
        let now = now_s();
        let mut body = json!({
            "type": "status-key",
            "epoch": self.epoch,
            "key": b64(&self.key),
            "mac": b64(mac),
            "after": self.counter,
            "expires": (86_400.0 - (now - self.created)).max(0.0),
        });
        if let Some(ref prev) = self.encoder.previous {
            body["baseline"] = json!({
                "stream": self.encoder.stream,
                "sequence": self.encoder.sequence,
                "base": Value::Null,
                "full": true,
                "changes": prev,
            });
        }
        body
    }

    pub fn encrypt(&mut self, snapshot: Value, revision: i64) -> Result<Value, String> {
        let now = now_s();
        let encoded = self.encoder.encode(snapshot, now);
        let body = canonical(&json!({
            "type": "event",
            "name": "liveState",
            "payload": encoded,
        }));
        if self.expired(body.len() as u64) {
            return Err("Status key usage limit reached".into());
        }
        self.counter += 1;
        self.bytes_used += body.len() as u64;
        self.revision = revision;
        let header = json!({
            "v": STATUS_PROTOCOL,
            "type": "status",
            "from": self.owner,
            "epoch": self.epoch,
            "n": self.counter,
        });
        let aad = canonical(&header);
        let nonce_bytes = msg_nonce(self.counter)?;
        let ct = self
            .cipher
            .encrypt(Nonce::from_slice(&nonce_bytes), Payload { msg: &body, aad: &aad })
            .map_err(|_| "Status encrypt failed".to_string())?;
        let mut out = header.as_object().unwrap().clone();
        out.insert("ciphertext".into(), Value::String(b64(&ct)));
        Ok(Value::Object(out))
    }
}

// ---- Bluetooth Wire v1 + FrameAssembler ----

pub fn ble_encode_message(text: &str) -> Result<Vec<u8>, String> {
    let outer: Value = serde_json::from_str(text).map_err(|_| "Invalid Bluetooth packet")?;
    let obj = outer.as_object().ok_or("Invalid Bluetooth packet")?;
    if obj.get("type").and_then(Value::as_str) == Some("hello")
        && obj.get("v").and_then(Value::as_u64) == Some(BLUETOOTH_PROTOCOL as u64)
    {
        let raw = text.as_bytes();
        if raw.len() > BLE_MAX_BYTES {
            return Err("Invalid Bluetooth packet".into());
        }
        return Ok(raw.to_vec());
    }
    if obj.get("type").and_then(Value::as_str) != Some("peer") {
        return Err("Invalid Bluetooth packet".into());
    }
    let inner_str = obj.get("payload").and_then(Value::as_str).ok_or("Invalid Bluetooth packet")?;
    let val: Value = serde_json::from_str(inner_str).map_err(|_| "Invalid Bluetooth packet")?;
    let vobj = val.as_object().ok_or("Invalid Bluetooth packet")?;
    let kind: u8 = match vobj.get("type").and_then(Value::as_str) {
        Some("hello") => 0,
        Some("welcome") => 1,
        Some("data") => 2,
        _ => return Err("Invalid Bluetooth packet".into()),
    };
    if vobj.get("v").and_then(Value::as_u64) != Some(SESSION_PROTOCOL)
        || vobj.get("transport").and_then(Value::as_str) != Some("bluetooth")
        || vobj.get("from").and_then(Value::as_str) != obj.get("from").and_then(Value::as_str)
        || vobj.get("to").and_then(Value::as_str) != obj.get("to").and_then(Value::as_str)
    {
        return Err("Invalid Bluetooth packet".into());
    }
    let from_b = identity_to_bytes(vobj["from"].as_str().unwrap())?;
    let to_b = identity_to_bytes(vobj["to"].as_str().unwrap())?;

    let mut out = Vec::with_capacity(256);
    out.push(BLE_WIRE_MAGIC);
    out.push(kind + 1);
    out.extend_from_slice(&from_b);
    out.extend_from_slice(&to_b);

    let add = |out: &mut Vec<u8>, field: &str, exact: Option<usize>| -> Result<(), String> {
        let s = vobj.get(field).and_then(Value::as_str).ok_or("Invalid Bluetooth packet")?;
        let d = unb64(s)?;
        match exact {
            Some(n) if d.len() == n => {}
            None if d.len() >= 16 => {}
            _ => return Err("Invalid Bluetooth packet".into()),
        }
        out.extend_from_slice(&d);
        Ok(())
    };

    if kind == 2 {
        add(&mut out, "sid", Some(48))?;
        let n = vobj.get("n").and_then(Value::as_u64).ok_or("Invalid Bluetooth packet")?;
        if !(1..(1u64 << 20)).contains(&n) {
            return Err("Invalid Bluetooth packet".into());
        }
        out.extend_from_slice(&(n as u32).to_be_bytes());
        add(&mut out, "ciphertext", None)?;
    } else {
        add(&mut out, "nonce", Some(32))?;
        add(&mut out, "kem", Some(if kind == 0 { 1216 } else { 1120 }))?;
        add(&mut out, "key", Some(1952))?;
        if kind == 1 {
            add(&mut out, "hello", Some(48))?;
        }
        add(&mut out, "sig", Some(3309))?;
    }
    if out.len() > BLE_MAX_BYTES {
        return Err("Invalid Bluetooth packet".into());
    }
    Ok(out)
}

pub fn ble_decode_message(packet: &[u8]) -> Result<String, String> {
    if packet.is_empty() || packet.len() > BLE_MAX_BYTES {
        return Err("Invalid Bluetooth packet".into());
    }
    if packet[0] != BLE_WIRE_MAGIC {
        let text = std::str::from_utf8(packet).map_err(|_| "Invalid Bluetooth packet")?;
        let val: Value = serde_json::from_str(text).map_err(|_| "Invalid Bluetooth packet")?;
        if val.get("type").and_then(Value::as_str) == Some("hello")
            && val.get("v").and_then(Value::as_u64) == Some(BLUETOOTH_PROTOCOL as u64)
        {
            return Ok(text.to_string());
        }
        return Err("Invalid Bluetooth packet".into());
    }
    if packet.len() < 2 || !(1..=3).contains(&packet[1]) {
        return Err("Invalid Bluetooth packet".into());
    }
    let kind = packet[1] - 1;
    let mut off = 2usize;
    let take = |off: &mut usize, n: usize| -> Result<&[u8], String> {
        if *off + n > packet.len() {
            return Err("Invalid Bluetooth packet".into());
        }
        let s = &packet[*off..*off + n];
        *off += n;
        Ok(s)
    };
    let sender = bytes32_to_identity(take(&mut off, 32)?.try_into().unwrap());
    let recipient = bytes32_to_identity(take(&mut off, 32)?.try_into().unwrap());
    let kind_name = match kind {
        0 => "hello",
        1 => "welcome",
        _ => "data",
    };
    let mut val = Map::new();
    val.insert("v".into(), json!(SESSION_PROTOCOL));
    val.insert("type".into(), json!(kind_name));
    val.insert("from".into(), json!(sender));
    val.insert("to".into(), json!(recipient));
    val.insert("transport".into(), json!("bluetooth"));

    if kind == 2 {
        val.insert("sid".into(), json!(b64(take(&mut off, 48)?)));
        let n = u32::from_be_bytes(take(&mut off, 4)?.try_into().unwrap()) as u64;
        if !(1..(1u64 << 20)).contains(&n) || packet.len() - off < 16 {
            return Err("Invalid Bluetooth packet".into());
        }
        val.insert("n".into(), json!(n));
        let rem = packet.len() - off;
        val.insert("ciphertext".into(), json!(b64(take(&mut off, rem)?)));
    } else {
        val.insert("nonce".into(), json!(b64(take(&mut off, 32)?)));
        val.insert("kem".into(), json!(b64(take(&mut off, if kind == 0 { 1216 } else { 1120 })?)));
        val.insert("key".into(), json!(b64(take(&mut off, 1952)?)));
        if kind == 1 {
            val.insert("hello".into(), json!(b64(take(&mut off, 48)?)));
        }
        val.insert("sig".into(), json!(b64(take(&mut off, 3309)?)));
    }
    if off != packet.len() {
        return Err("Invalid Bluetooth packet".into());
    }
    let inner = serde_json::to_string(&Value::Object(val)).unwrap();
    Ok(serde_json::to_string(&json!({
        "type": "peer",
        "from": sender,
        "to": recipient,
        "payload": inner,
    }))
    .unwrap())
}

pub fn ble_encode_frames(payload: &[u8], frame_bytes: usize) -> Vec<Vec<u8>> {
    let msg_id = u16::from_be_bytes(random_bytes::<2>());
    let chunk_bytes = frame_bytes.saturating_sub(BLE_FRAME_HDR_LEN).max(1);
    let chunks: Vec<&[u8]> = if payload.is_empty() {
        vec![&[]]
    } else {
        payload.chunks(chunk_bytes).collect()
    };
    let total = chunks.len();
    chunks
        .into_iter()
        .enumerate()
        .map(|(seq, chunk)| {
            let flags = (if seq == 0 { BLE_FRAME_START } else { 0 })
                | (if seq + 1 == total { BLE_FRAME_END } else { 0 });
            let mut f = Vec::with_capacity(BLE_FRAME_HDR_LEN + chunk.len());
            f.push(BLUETOOTH_PROTOCOL);
            f.push(flags);
            f.extend_from_slice(&msg_id.to_be_bytes());
            f.extend_from_slice(&(seq as u16).to_be_bytes());
            f.extend_from_slice(chunk);
            f
        })
        .collect()
}

struct PartialMsg {
    next_seq: u16,
    payload: Vec<u8>,
    updated_at: f64,
}

pub struct FrameAssembler {
    partial: HashMap<(String, u16), PartialMsg>,
}

impl FrameAssembler {
    pub fn new() -> Self {
        Self { partial: HashMap::new() }
    }

    pub fn forget(&mut self, peer: &str) {
        self.partial.retain(|(p, _), _| p != peer);
    }

    pub fn feed(&mut self, peer: &str, frame: &[u8]) -> Result<Option<Vec<u8>>, String> {
        let now = now_s();
        self.partial.retain(|_, v| now - v.updated_at <= 10.0);
        if frame.len() < BLE_FRAME_HDR_LEN {
            return Err("frame is shorter than its header".into());
        }
        let ver = frame[0];
        let flags = frame[1];
        let msg_id = u16::from_be_bytes([frame[2], frame[3]]);
        let seq = u16::from_be_bytes([frame[4], frame[5]]);
        if ver != BLUETOOTH_PROTOCOL {
            return Err("unsupported frame version".into());
        }
        if (flags & !(BLE_FRAME_START | BLE_FRAME_END)) != 0 {
            return Err("unsupported frame flags".into());
        }
        let key = (peer.to_string(), msg_id);
        if (flags & BLE_FRAME_START) != 0 {
            if seq != 0 {
                return Err("first frame sequence must be zero".into());
            }
            if !self.partial.contains_key(&key)
                && self.partial.keys().filter(|(p, _)| p == peer).count() >= 8
            {
                return Err("too many messages in assembly".into());
            }
            self.partial.insert(
                key.clone(),
                PartialMsg {
                    next_seq: 0,
                    payload: Vec::new(),
                    updated_at: now,
                },
            );
        } else if !self.partial.contains_key(&key) {
            return Err("continuation frame has no start".into());
        }
        let entry = self.partial.get_mut(&key).unwrap();
        if entry.next_seq != seq {
            self.partial.remove(&key);
            return Err("frame sequence is not contiguous".into());
        }
        entry.payload.extend_from_slice(&frame[BLE_FRAME_HDR_LEN..]);
        entry.next_seq = entry.next_seq.wrapping_add(1);
        entry.updated_at = now;
        if entry.payload.len() > BLE_MAX_BYTES {
            self.partial.remove(&key);
            return Err("message is too large".into());
        }
        if (flags & BLE_FRAME_END) == 0 {
            return Ok(None);
        }
        let done = self.partial.remove(&key).unwrap();
        Ok(Some(done.payload))
    }
}
