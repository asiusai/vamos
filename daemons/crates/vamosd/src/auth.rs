//! Authorized peers, permissions (`storage`, `read`, `write`), one-time pairing invitations,
//! and purpose-bound device key operations (`sign`, `unwrapRecordingKey`) for the stack socket.

use std::collections::{HashMap, HashSet};
use std::fs::{self, OpenOptions};
use std::os::fd::AsRawFd;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes256Gcm, Nonce};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use subtle::ConstantTimeEq;
use vamos_ipc::clock::monotonic_ms;

use crate::pqc::{
    b64, canonical, hex_encode, hkdf_sha384, is_identity, random_bytes, random_hex, sha256, unb64,
    verify_signature, RootIdentity, XWingPublicKey,
};
use crate::settings::{api_origin, atomic_write, data_root, run_root, service_host};

pub const PAIR_TOKEN_SECONDS: i64 = 300;
const MAX_EXPIRES_AT: i64 = 253_402_300_799;
const REQUEST_SCOPE: &str = "asius-request-v1";
const REQUEST_LIFETIME: i64 = 60;
const STORAGE_VERSION: u64 = 2;
const GRANT_ALGORITHM: &str = "XWING-HKDF-SHA384-A256GCM";

fn wall_s() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn mono_s() -> f64 {
    monotonic_ms() / 1000.0
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Permissions {
    pub storage: bool,
    pub read: bool,
    pub write: bool,
}

impl Permissions {
    pub const FULL: Self = Self { storage: true, read: true, write: true };

    pub fn from_value(v: &Value) -> Result<Self, String> {
        let obj = v.as_object().ok_or("Invalid permissions")?;
        for (k, val) in obj {
            if !matches!(k.as_str(), "storage" | "read" | "write") {
                return Err("Invalid permissions".into());
            }
            if !val.is_boolean() {
                return Err(format!("Invalid permission flag: {k}"));
            }
        }
        let write = obj.get("write").and_then(Value::as_bool).unwrap_or(false);
        let read = obj.get("read").and_then(Value::as_bool).unwrap_or(false) || write;
        let storage = obj.get("storage").and_then(Value::as_bool).unwrap_or(false) || write;
        if !(storage || read || write) {
            return Err("Select at least one permission".into());
        }
        Ok(Self { storage, read, write })
    }

    pub fn to_value(self) -> Value {
        json!({ "storage": self.storage, "read": self.read, "write": self.write })
    }
}

#[derive(Debug, Clone)]
pub struct PeerRecord {
    pub public_key: String,
    pub storage_public_key: Option<String>,
    pub label: Option<String>,
    pub created_at: Option<i64>,
    pub expires_at: Option<i64>,
    pub permissions: Permissions,
}

impl PeerRecord {
    pub fn to_public_value(&self) -> Value {
        json!({
            "publicKey": self.public_key,
            "label": self.label,
            "createdAt": self.created_at,
            "expiresAt": self.expires_at,
            "permissions": self.permissions.to_value(),
        })
    }

    fn to_stored_value(&self) -> Value {
        let mut m = Map::new();
        m.insert("publicKey".into(), json!(self.public_key));
        if let Some(ref s) = self.storage_public_key {
            m.insert("storagePublicKey".into(), json!(s));
        }
        if let Some(ref l) = self.label {
            m.insert("label".into(), json!(l));
        }
        if let Some(c) = self.created_at {
            m.insert("createdAt".into(), json!(c));
        }
        if let Some(e) = self.expires_at {
            m.insert("expiresAt".into(), json!(e));
        }
        m.insert("permissions".into(), self.permissions.to_value());
        Value::Object(m)
    }

    fn is_expired(&self, now: i64) -> bool {
        self.expires_at.is_some_and(|e| now >= e)
    }
}

fn authorized_apps_path() -> PathBuf {
    data_root().join("authorized-apps.json")
}

struct FileLock {
    _file: fs::File,
}

fn lock_authorized_apps() -> Result<FileLock, String> {
    let dir = run_root();
    let _ = fs::create_dir_all(&dir);
    let path = dir.join("authorized-peers.lock");
    let file = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .open(&path)
        .map_err(|e| format!("lock failed: {e}"))?;
    let _ = file.set_permissions(fs::Permissions::from_mode(0o600));
    unsafe {
        libc::flock(file.as_raw_fd(), libc::LOCK_EX);
    }
    Ok(FileLock { _file: file })
}

pub fn decode_storage_public_key(s: &str) -> Result<XWingPublicKey, String> {
    if s.len() != 1622 {
        return Err("Invalid recording public key".into());
    }
    let raw = unb64(s)?;
    XWingPublicKey::from_bytes(&raw)
}

pub fn normalize_expires_at(v: Option<i64>) -> Result<Option<i64>, String> {
    match v {
        None => Ok(None),
        Some(ts) => {
            if ts <= wall_s() || ts > MAX_EXPIRES_AT {
                return Err("Expiry must be in the future".into());
            }
            Ok(Some(ts))
        }
    }
}

pub fn load_authorized_apps(strict: bool) -> Result<HashMap<String, PeerRecord>, String> {
    let path = authorized_apps_path();
    let raw = match fs::read(&path) {
        Ok(b) => b,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(HashMap::new()),
        Err(e) => {
            if strict {
                return Err(format!("read authorized apps failed: {e}"));
            }
            return Ok(HashMap::new());
        }
    };
    let parsed: Value = match serde_json::from_slice(&raw) {
        Ok(v) => v,
        Err(e) => {
            if strict {
                return Err(format!("invalid authorized apps JSON: {e}"));
            }
            return Ok(HashMap::new());
        }
    };
    let Some(obj) = parsed.as_object() else {
        if strict {
            return Err("Invalid authorized apps storage".into());
        }
        return Ok(HashMap::new());
    };
    let now = wall_s();
    let mut apps = HashMap::new();
    for (pk, val) in obj {
        if !is_identity(pk) {
            continue;
        }
        let mut rec = PeerRecord {
            public_key: pk.clone(),
            storage_public_key: None,
            label: None,
            created_at: None,
            expires_at: None,
            permissions: Permissions::FULL,
        };
        if let Some(m) = val.as_object() {
            if let Some(spk) = m.get("storagePublicKey").and_then(Value::as_str) {
                if decode_storage_public_key(spk).is_err() {
                    continue;
                }
                rec.storage_public_key = Some(spk.to_string());
            }
            if let Some(l) = m.get("label").and_then(Value::as_str) {
                rec.label = Some(l.to_string());
            }
            if let Some(c) = m.get("createdAt").and_then(Value::as_i64) {
                rec.created_at = Some(c);
            }
            if let Some(e) = m.get("expiresAt").and_then(Value::as_i64).filter(|&v| v > 0) {
                rec.expires_at = Some(e);
            }
            rec.permissions = if let Some(pv) = m.get("permissions") {
                Permissions::from_value(pv).unwrap_or(Permissions::FULL)
            } else {
                match m.get("role").and_then(Value::as_str) {
                    Some("read") => Permissions { storage: true, read: true, write: false },
                    Some("storage") => Permissions { storage: true, read: false, write: false },
                    _ => Permissions::FULL,
                }
            };
        }
        if !rec.is_expired(now) {
            apps.insert(pk.clone(), rec);
        }
    }
    Ok(apps)
}

fn save_authorized_apps(apps: &HashMap<String, PeerRecord>) -> Result<(), String> {
    let mut map = Map::new();
    for (k, v) in apps {
        map.insert(k.clone(), v.to_stored_value());
    }
    let raw = serde_json::to_vec(&Value::Object(map)).unwrap();
    atomic_write(&authorized_apps_path(), &raw, 0o644)
        .map_err(|e| format!("save authorized apps failed: {e}"))
}

fn has_permanent_write_peer(apps: &HashMap<String, PeerRecord>, exclude: Option<&str>) -> bool {
    apps.iter().any(|(k, a)| {
        exclude != Some(k.as_str()) && a.permissions.write && a.expires_at.is_none()
    })
}

pub fn connecting_apps() -> HashSet<String> {
    load_authorized_apps(false)
        .unwrap_or_default()
        .into_iter()
        .filter(|(_, a)| a.permissions.read)
        .map(|(k, _)| k)
        .collect()
}

pub fn app_permissions(pk: &str) -> Option<Permissions> {
    load_authorized_apps(false)
        .ok()
        .and_then(|m| m.get(pk).map(|a| a.permissions))
}

pub fn authorize_app(
    public_key: &str,
    storage_public_key: &str,
    perms: Permissions,
    label: Option<String>,
    expires_at: Option<i64>,
) -> Result<PeerRecord, String> {
    let exp = normalize_expires_at(expires_at)?;
    if !is_identity(public_key) {
        return Err("invalid app peer key".into());
    }
    decode_storage_public_key(storage_public_key)?;
    if let Some(ref l) = label {
        if l.len() > 80 {
            return Err("Invalid app label".into());
        }
    }
    let _lk = lock_authorized_apps()?;
    let mut apps = load_authorized_apps(true)?;
    if let Some(existing) = apps.get(public_key) {
        if existing.permissions.write
            && existing.expires_at.is_none()
            && (!perms.write || exp.is_some())
            && !has_permanent_write_peer(&apps, Some(public_key))
        {
            return Err("Keep at least one app with permanent full access".into());
        }
    }
    let mut rec = apps.get(public_key).cloned().unwrap_or(PeerRecord {
        public_key: public_key.to_string(),
        storage_public_key: None,
        label: None,
        created_at: Some(wall_s()),
        expires_at: None,
        permissions: perms,
    });
    rec.storage_public_key = Some(storage_public_key.to_string());
    rec.permissions = perms;
    rec.expires_at = exp;
    if let Some(l) = label.filter(|s| !s.is_empty()) {
        rec.label = Some(l);
    }
    apps.insert(public_key.to_string(), rec.clone());
    save_authorized_apps(&apps)?;
    Ok(rec)
}

pub fn set_app_permissions(
    public_key: &str,
    perms: Permissions,
    expires_at: Option<Option<i64>>, // None = keep existing, Some(None) = clear, Some(Some(t)) = set
) -> Result<PeerRecord, String> {
    let _lk = lock_authorized_apps()?;
    let mut apps = load_authorized_apps(true)?;
    let existing = apps.get(public_key).ok_or("This app is not authorized")?.clone();
    let new_exp = match expires_at {
        None => existing.expires_at,
        Some(v) => normalize_expires_at(v)?,
    };
    if (!perms.write || new_exp.is_some()) && !has_permanent_write_peer(&apps, Some(public_key)) {
        return Err("Keep at least one app with permanent full access".into());
    }
    let mut updated = existing;
    updated.permissions = perms;
    updated.expires_at = new_exp;
    apps.insert(public_key.to_string(), updated.clone());
    save_authorized_apps(&apps)?;
    Ok(updated)
}

pub fn forget_app(public_key: &str) -> Result<bool, String> {
    let _lk = lock_authorized_apps()?;
    let mut apps = load_authorized_apps(true)?;
    let existed = apps.remove(public_key).is_some();
    if existed {
        save_authorized_apps(&apps)?;
    }
    Ok(existed)
}

// ---- One-time pairing invitations ----

fn invitations_dir() -> PathBuf {
    run_root().join("invitations")
}

pub fn issue_invitation(recipient: &str, lifetime_s: i64) -> Result<String, String> {
    let dir = invitations_dir();
    let _ = fs::create_dir_all(&dir);
    let _ = fs::set_permissions(&dir, fs::Permissions::from_mode(0o700));
    let now = mono_s();
    let mut count = 0usize;
    if let Ok(entries) = fs::read_dir(&dir) {
        for e in entries.flatten() {
            let p = e.path();
            if p.extension().and_then(|s| s.to_str()) != Some("json") {
                continue;
            }
            if let Ok(raw) = fs::read_to_string(&p) {
                if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                    if v["expires"].as_f64().unwrap_or(0.0) <= now {
                        let _ = fs::remove_file(&p);
                        continue;
                    }
                    count += 1;
                }
            }
        }
    }
    if count >= 32 {
        return Err("Too many pending invitations".into());
    }
    let token_id = random_hex(32);
    let data = serde_json::to_vec(&json!({
        "recipient": recipient,
        "created": now,
        "expires": now + lifetime_s as f64,
    }))
    .unwrap();
    atomic_write(&dir.join(format!("{token_id}.json")), &data, 0o600)
        .map_err(|e| format!("invitation write failed: {e}"))?;
    Ok(token_id)
}

pub fn consume_invitation(token_id: &str, recipient: &str) -> bool {
    if token_id.len() != 64 || !token_id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return false;
    }
    let path = invitations_dir().join(format!("{token_id}.json"));
    let Ok(raw) = fs::read_to_string(&path) else {
        return false;
    };
    let _ = fs::remove_file(&path);
    let Ok(v) = serde_json::from_str::<Value>(&raw) else {
        return false;
    };
    let now = mono_s();
    let created = v["created"].as_f64().unwrap_or(f64::INFINITY);
    let expires = v["expires"].as_f64().unwrap_or(0.0);
    v["recipient"].as_str() == Some(recipient)
        && created <= now + 1e-3
        && now < expires
        && expires <= created + 300.001
}

pub fn active_invitation_admissions(recipient: &str) -> HashSet<String> {
    let dir = invitations_dir();
    let Ok(entries) = fs::read_dir(&dir) else {
        return HashSet::new();
    };
    let now = mono_s();
    let mut out = HashSet::new();
    for e in entries.flatten() {
        let p = e.path();
        if p.extension().and_then(|s| s.to_str()) != Some("json") {
            continue;
        }
        let Ok(raw) = fs::read_to_string(&p) else { continue };
        let Ok(v) = serde_json::from_str::<Value>(&raw) else {
            let _ = fs::remove_file(&p);
            continue;
        };
        let created = v["created"].as_f64().unwrap_or(0.0);
        let expires = v["expires"].as_f64().unwrap_or(0.0);
        if expires <= now {
            let _ = fs::remove_file(&p);
            continue;
        }
        if v["recipient"].as_str() == Some(recipient)
            && created <= now + 1e-3
            && expires <= created + 300.001
        {
            if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
                out.insert(hex_encode(&sha256(stem.as_bytes())));
            }
        }
    }
    out
}

pub fn permits_invitation_admission(admission: &str, recipient: &str) -> bool {
    if admission.len() != 64 || !admission.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return false;
    }
    active_invitation_admissions(recipient)
        .iter()
        .any(|a| a.as_bytes().ct_eq(admission.as_bytes()).unwrap_u8() == 1)
}

pub fn pairing_url(
    identity: &RootIdentity,
    perms: Permissions,
    expires_at: Option<i64>,
) -> Result<String, String> {
    let exp = normalize_expires_at(expires_at)?;
    let jti = issue_invitation(identity.identity(), PAIR_TOKEN_SECONDS)?;
    let now = wall_s();
    let header = json!({
        "alg": "ML-DSA-65",
        "typ": "JWT",
        "key": b64(identity.signing_public_bytes()),
    });
    let mut body = Map::new();
    body.insert("type".into(), json!("pair"));
    body.insert("to".into(), json!(identity.identity()));
    body.insert("permissions".into(), perms.to_value());
    body.insert("jti".into(), json!(jti));
    if let Some(e) = exp {
        body.insert("expiresAt".into(), json!(e));
    }
    body.insert("iat".into(), json!(now));
    body.insert("nbf".into(), json!(now));
    body.insert("exp".into(), json!(now + PAIR_TOKEN_SECONDS));
    let signed = format!("{}.{}", b64(&canonical(&header)), b64(&canonical(&Value::Object(body))));
    let sig = identity.sign(signed.as_bytes());
    let token = format!("{signed}.{}", b64(&sig));
    Ok(format!("https://app.asius.ai/pair#token={token}"))
}

pub fn verify_pair_token(token: &str, recipient: &str) -> Option<(Permissions, Option<i64>)> {
    if token.len() > 16_384 {
        return None;
    }
    let parts: Vec<&str> = token.split('.').collect();
    if parts.len() != 3 {
        return None;
    }
    let hdr: Value = serde_json::from_slice(&unb64(parts[0]).ok()?).ok()?;
    if hdr.get("alg").and_then(Value::as_str) != Some("ML-DSA-65") {
        return None;
    }
    let key_raw = unb64(hdr.get("key")?.as_str()?).ok()?;
    let sig_raw = unb64(parts[2]).ok()?;
    let signing_input = format!("{}.{}", parts[0], parts[1]);
    verify_signature(recipient, &key_raw, &sig_raw, signing_input.as_bytes()).ok()?;
    let body: Value = serde_json::from_slice(&unb64(parts[1]).ok()?).ok()?;
    if body.get("type").and_then(Value::as_str) != Some("pair")
        || body.get("to").and_then(Value::as_str) != Some(recipient)
    {
        return None;
    }
    let perms = Permissions::from_value(body.get("permissions")?).ok()?;
    let exp = normalize_expires_at(body.get("expiresAt").and_then(Value::as_i64)).ok()?;
    let jti = body.get("jti").and_then(Value::as_str)?;
    if consume_invitation(jti, recipient) {
        Some((perms, exp))
    } else {
        None
    }
}

// ---- Device Key Requests for Stack Socket (`keys.py` parity) ----

fn pct_decode_once(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(v) = u8::from_str_radix(&s[i + 1..i + 3], 16) {
                out.push(v);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).to_string()
}

pub fn handle_key_request(identity: &RootIdentity, method: &str, params: &Value) -> Result<Value, (i32, String)> {
    match method {
        "sign" => handle_sign(identity, params).map_err(|m| (-32602, m)),
        "unwrapRecordingKey" => handle_unwrap_recording_key(identity, params).map_err(|m| (-32602, m)),
        _ => Err((-32601, format!("Unknown request '{method}'"))),
    }
}

fn handle_sign(identity: &RootIdentity, params: &Value) -> Result<Value, String> {
    let obj = params.as_object().ok_or("params must be an object")?;
    let purpose = obj.get("purpose").and_then(Value::as_str).ok_or("Unknown purpose")?;
    if purpose == "request" && obj.len() == 2 && obj.contains_key("request") {
        let auth = sign_request(identity, &obj["request"])?;
        return Ok(json!({ "authorization": auth }));
    }
    if (purpose == "storage-access" || purpose == "storage-index")
        && obj.len() == 2
        && obj.contains_key("document")
    {
        let sig = sign_storage(identity, purpose, &obj["document"])?;
        return Ok(json!({ "signature": sig }));
    }
    Err("Unknown purpose".into())
}

fn sign_request(identity: &RootIdentity, req: &Value) -> Result<String, String> {
    let obj = req.as_object().ok_or("request must contain only aud, method, path, and bodyHash")?;
    if obj.len() != 4
        || !obj.contains_key("aud")
        || !obj.contains_key("method")
        || !obj.contains_key("path")
        || !obj.contains_key("bodyHash")
    {
        return Err("request must contain only aud, method, path, and bodyHash".into());
    }
    let aud_in = obj["aud"].as_str().ok_or("aud must be an https origin")?;
    let aud = service_host(aud_in, "https").unwrap_or_default();
    if aud.is_empty() || aud != aud_in {
        return Err("aud must be an https origin".into());
    }
    let method = obj["method"].as_str().ok_or("Invalid method or path")?;
    let path = obj["path"].as_str().ok_or("Invalid method or path")?;
    if path.is_empty() || path.len() > 2048 || !path.starts_with('/') {
        return Err("Invalid method or path".into());
    }
    let route = path.split('?').next().unwrap_or("");
    let route_lower = route.to_ascii_lowercase();
    let decoded = pct_decode_once(&pct_decode_once(route));
    let bad_chars = |s: &str| {
        s.bytes().any(|b| b < 0x20 || b == 0x7f || b.is_ascii_whitespace() || b == b'#' || b == b'\\')
    };
    if !matches!(method, "GET" | "POST" | "PUT" | "DELETE")
        || bad_chars(path)
        || bad_chars(&decoded)
        || route_lower.contains("%2f")
        || route_lower.contains("%5c")
        || route.split('/').any(|seg| seg == "." || seg == "..")
        || decoded.split('/').any(|seg| seg == "." || seg == "..")
    {
        return Err("Invalid method or path".into());
    }
    let body_hash = obj["bodyHash"].as_str().ok_or("Invalid body hash")?;
    if body_hash.len() != 43
        || !body_hash.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err("Invalid body hash".into());
    }
    let id = identity.identity();
    let api = api_origin().unwrap_or_default();
    let allowed = if aud == api && !api.is_empty() {
        (method == "GET" && route.starts_with("/v1/nav/"))
            || (method == "POST" && route == "/v1/turn/credentials")
            || (method == "PUT" && route == format!("/v1/devices/{id}/storage"))
            || (method == "POST" && route == format!("/v1/devices/{id}/registration"))
    } else {
        path.starts_with(&format!("/v1/{id}/"))
    };
    if !allowed {
        return Err("The program cannot sign this request".into());
    }
    let now = wall_s();
    let claims = json!({
        "scope": REQUEST_SCOPE,
        "aud": aud,
        "identity": id,
        "signingKey": b64(identity.signing_public_bytes()),
        "method": method,
        "path": path,
        "bodyHash": body_hash,
        "iat": now,
        "exp": now + REQUEST_LIFETIME,
        "nonce": b64(&random_bytes::<16>()),
    });
    let sig = b64(&identity.sign(&canonical(&claims)));
    let mut full = claims.as_object().unwrap().clone();
    full.insert("signature".into(), Value::String(sig));
    Ok(format!("Asius {}", b64(&canonical(&Value::Object(full)))))
}

fn sign_storage(identity: &RootIdentity, purpose: &str, doc: &Value) -> Result<String, String> {
    const ACCESS_KEYS: &[&str] = &[
        "v", "owner", "signingKey", "version", "updatedAt", "activeKey", "authorizedApps", "keys",
    ];
    const INDEX_REQ: &[&str] = &["alg", "owner", "path", "signingKey", "storedLength", "fragments"];
    const INDEX_OPT: &[&str] = &[
        "v", "codec", "contentType", "startOffsetMs", "plaintextLength", "discardedBytes",
        "checksumSha256", "keyId", "kid",
    ];
    let obj = doc.as_object().ok_or("document must be an object")?;
    if purpose == "storage-access" {
        if obj.len() != ACCESS_KEYS.len() || !ACCESS_KEYS.iter().all(|k| obj.contains_key(*k)) {
            return Err("Invalid storage access document".into());
        }
    } else if purpose == "storage-index" {
        if !INDEX_REQ.iter().all(|k| obj.contains_key(*k))
            || !obj.keys().all(|k| INDEX_REQ.contains(&k.as_str()) || INDEX_OPT.contains(&k.as_str()))
            || !obj["fragments"].is_array()
        {
            return Err("Invalid recording index".into());
        }
    } else {
        return Err("Unknown purpose".into());
    }
    if obj.get("owner").and_then(Value::as_str) != Some(identity.identity())
        || obj.get("signingKey").and_then(Value::as_str) != Some(b64(identity.signing_public_bytes()).as_str())
    {
        return Err("The document must name this device and its signing key".into());
    }
    if obj.get("v").and_then(Value::as_u64).unwrap_or(STORAGE_VERSION) != STORAGE_VERSION {
        return Err("Unsupported storage version".into());
    }
    let msg = canonical(doc);
    if msg.len() > 1024 * 1024 {
        return Err("document is too large".into());
    }
    Ok(b64(&identity.sign(&msg)))
}

fn handle_unwrap_recording_key(identity: &RootIdentity, params: &Value) -> Result<Value, String> {
    let obj = params.as_object().ok_or("params must contain keyId and grant")?;
    if obj.len() != 2 || !obj.contains_key("keyId") || !obj.contains_key("grant") {
        return Err("params must contain keyId and grant".into());
    }
    let key_id = obj["keyId"].as_str().ok_or("Invalid key ID or grant")?;
    if !key_id.starts_with("k_")
        || !(3..=66).contains(&key_id.len())
        || !key_id[2..].bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err("Invalid key ID or grant".into());
    }
    let grant = obj["grant"].as_object().ok_or("Invalid key ID or grant")?;
    let owner = identity.identity();
    if grant.get("v").and_then(Value::as_u64) != Some(STORAGE_VERSION)
        || grant.get("alg").and_then(Value::as_str) != Some(GRANT_ALGORITHM)
        || grant.get("from").and_then(Value::as_str) != Some(owner)
        || grant.get("to").and_then(Value::as_str) != Some(owner)
        || grant.get("keyId").and_then(Value::as_str) != Some(key_id)
    {
        return Err("Invalid recording grant".into());
    }
    let iv = unb64(grant.get("iv").and_then(Value::as_str).ok_or("Recording grant does not open")?)?;
    if iv.len() != 12 {
        return Err("Recording grant does not open".into());
    }
    let kem = unb64(grant.get("kem").and_then(Value::as_str).ok_or("Recording grant does not open")?)?;
    let ct = unb64(grant.get("ciphertext").and_then(Value::as_str).ok_or("Recording grant does not open")?)?;
    let shared = identity.storage_key().decapsulate(&kem).map_err(|_| "Recording grant does not open")?;
    let salt = format!("asius-data-access-xwing-v1:{owner}:{key_id}");
    let info = format!("{owner}:{owner}");
    let mut wrap_key = [0u8; 32];
    hkdf_sha384(&shared, salt.as_bytes(), info.as_bytes(), &mut wrap_key);
    let mut aad_map = Map::new();
    for (k, v) in grant {
        if k != "ciphertext" {
            aad_map.insert(k.clone(), v.clone());
        }
    }
    aad_map.insert("owner".into(), Value::String(owner.to_string()));
    let aad = canonical(&Value::Object(aad_map));
    let cipher = Aes256Gcm::new_from_slice(&wrap_key).unwrap();
    let folder_key = cipher
        .decrypt(Nonce::from_slice(&iv), Payload { msg: &ct, aad: &aad })
        .map_err(|_| "Recording grant does not open".to_string())?;
    Ok(json!({ "key": b64(&folder_key) }))
}
