//! Asius post-quantum identity (FIPS 204 ML-DSA-65 + X-Wing draft-06 ML-KEM-768/X25519)
//! and deterministic canonical JSON / Base64URL / Base58 helpers.

use std::collections::BTreeMap;
use std::io;
use std::path::Path;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use fips203::ml_kem_768;
use fips203::traits::{Decaps, Encaps, KeyGen as KemKeyGen, SerDes as KemSerDes};
use fips204::ml_dsa_65;
use fips204::traits::{KeyGen as DsaKeyGen, SerDes as DsaSerDes, Signer, Verifier};
use hkdf::Hkdf;
use serde_json::Value;
use sha2::{Digest, Sha256, Sha384};
use sha3::digest::{ExtendableOutput, Update, XofReader};
use sha3::{Sha3_256, Shake256};
use subtle::ConstantTimeEq;
use x25519_dalek::{PublicKey as X25519Public, StaticSecret as X25519Secret};

pub const ROOT_BYTES: usize = 64;
pub const ROOT_MAGIC: &[u8; 8] = b"ASIUSID\x01";
pub const ROOT_FILE_BYTES: usize = 8 + ROOT_BYTES + 32;
pub const SIGNING_PUBLIC_BYTES: usize = 1952;
pub const SIGNATURE_BYTES: usize = 3309;
pub const XWING_PUBLIC_BYTES: usize = 1216;
pub const XWING_CIPHERTEXT_BYTES: usize = 1120;
pub const IDENTITY_LEN: usize = 44;

const IDENTITY_CONTEXT: &[u8] = b"asius-identity-v1\x00ML-DSA-65\x00";
const ROOT_SALT: &[u8] = b"asius-root-keys-v1";
const SIGNING_CONTEXT: &[u8] = b"identity:ML-DSA-65";
const STORAGE_CONTEXT: &[u8] = b"recording:X-Wing";
const XWING_LABEL: [u8; 6] = [0x5c, 0x2e, 0x2f, 0x2f, 0x5e, 0x5c];
const BASE58_ALPHABET: &[u8; 58] =
    b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

pub fn random_bytes<const N: usize>() -> [u8; N] {
    let mut out = [0u8; N];
    getrandom::getrandom(&mut out).expect("OS CSPRNG unavailable");
    out
}

pub fn random_hex(n_bytes: usize) -> String {
    let mut buf = vec![0u8; n_bytes];
    getrandom::getrandom(&mut buf).expect("OS CSPRNG unavailable");
    hex_encode(&buf)
}

pub fn hex_encode(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0xf) as usize] as char);
    }
    out
}

pub fn b64(bytes: &[u8]) -> String {
    URL_SAFE_NO_PAD.encode(bytes)
}

pub fn unb64(s: &str) -> Result<Vec<u8>, String> {
    URL_SAFE_NO_PAD
        .decode(s.as_bytes())
        .map_err(|_| "Invalid encoded bytes".to_string())
}

/// Canonical JSON matching Python `json.dumps(v, sort_keys=True, separators=(',', ':'), ensure_ascii=False)`.
pub fn canonical(v: &Value) -> Vec<u8> {
    let mut out = String::with_capacity(256);
    write_canonical(v, &mut out);
    out.into_bytes()
}

fn write_canonical(v: &Value, out: &mut String) {
    match v {
        Value::Object(map) => {
            let sorted: BTreeMap<&String, &Value> = map.iter().collect();
            out.push('{');
            for (i, (k, val)) in sorted.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&serde_json::to_string(k).unwrap());
                out.push(':');
                write_canonical(val, out);
            }
            out.push('}');
        }
        Value::Array(arr) => {
            out.push('[');
            for (i, val) in arr.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_canonical(val, out);
            }
            out.push(']');
        }
        _ => {
            out.push_str(&serde_json::to_string(v).unwrap());
        }
    }
}

pub fn sha256(data: &[u8]) -> [u8; 32] {
    Sha256::digest(data).into()
}

pub fn sha384(data: &[u8]) -> [u8; 48] {
    Sha384::digest(data).into()
}

pub fn hkdf_sha384(ikm: &[u8], salt: &[u8], info: &[u8], out: &mut [u8]) {
    let hk = Hkdf::<Sha384>::new(Some(salt), ikm);
    hk.expand(info, out).expect("HKDF expand failed");
}

/// Encode 32 big-endian bytes into exact 44-char left-padded Base58 (matches Python `base58_encode().rjust(44, '1')`).
pub fn bytes32_to_identity(bytes: &[u8; 32]) -> String {
    let mut num = *bytes;
    let mut digits = Vec::with_capacity(44);
    while num.iter().any(|&b| b != 0) {
        let mut rem: u32 = 0;
        for b in &mut num {
            let acc = (rem << 8) | (*b as u32);
            *b = (acc / 58) as u8;
            rem = acc % 58;
        }
        digits.push(BASE58_ALPHABET[rem as usize] as char);
    }
    while digits.len() < IDENTITY_LEN {
        digits.push('1');
    }
    digits.into_iter().rev().collect()
}

/// Decode 44-char Base58 identity into exact 32 big-endian bytes.
pub fn identity_to_bytes(s: &str) -> Result<[u8; 32], String> {
    if s.len() != IDENTITY_LEN {
        return Err("invalid identity".into());
    }
    let mut acc = [0u8; 33]; // 1 extra overflow byte
    for ch in s.bytes() {
        let val = BASE58_ALPHABET
            .iter()
            .position(|&c| c == ch)
            .ok_or_else(|| "invalid identity".to_string())? as u32;
        let mut carry = val;
        for byte in acc.iter_mut().rev() {
            let v = (*byte as u32) * 58 + carry;
            *byte = (v & 0xff) as u8;
            carry = v >> 8;
        }
        if carry != 0 || acc[0] != 0 {
            return Err("invalid identity".into());
        }
    }
    let mut out = [0u8; 32];
    out.copy_from_slice(&acc[1..33]);
    Ok(out)
}

pub fn is_identity(s: &str) -> bool {
    identity_to_bytes(s).is_ok()
}

fn identity_digest(public: &[u8]) -> String {
    let mut h = Sha256::new();
    Digest::update(&mut h, IDENTITY_CONTEXT);
    Digest::update(&mut h, public);
    let dig: [u8; 32] = h.finalize().into();
    bytes32_to_identity(&dig)
}

#[allow(dead_code)]
pub fn identity_from_public(public: &[u8]) -> Result<String, String> {
    let arr: [u8; SIGNING_PUBLIC_BYTES] = public
        .try_into()
        .map_err(|_| "Invalid ML-DSA-65 public key length".to_string())?;
    let _ = ml_dsa_65::PublicKey::try_from_bytes(arr)
        .map_err(|_| "Invalid ML-DSA-65 public key".to_string())?;
    Ok(identity_digest(public))
}

pub fn verify_signature(identity: &str, public: &[u8], signature: &[u8], message: &[u8]) -> Result<(), String> {
    let pk_arr: [u8; SIGNING_PUBLIC_BYTES] = public
        .try_into()
        .map_err(|_| "Signature identity mismatch".to_string())?;
    let sig_arr: [u8; SIGNATURE_BYTES] = signature
        .try_into()
        .map_err(|_| "Signature identity mismatch".to_string())?;
    let pk = ml_dsa_65::PublicKey::try_from_bytes(pk_arr)
        .map_err(|_| "Signature identity mismatch".to_string())?;
    let derived = identity_digest(public);
    if derived.as_bytes().ct_eq(identity.as_bytes()).unwrap_u8() != 1 {
        return Err("Signature identity mismatch".into());
    }
    if !pk.verify(message, &sig_arr, &[]) {
        return Err("Invalid ML-DSA-65 signature".into());
    }
    Ok(())
}

// ---- X-Wing (draft-connolly-cfrg-xwing-kem-06+) ----

fn xwing_combine(ss_m: &[u8; 32], ss_x: &[u8; 32], ct_x: &[u8; 32], pk_x: &[u8; 32]) -> [u8; 32] {
    let mut h = Sha3_256::new();
    Digest::update(&mut h, ss_m);
    Digest::update(&mut h, ss_x);
    Digest::update(&mut h, ct_x);
    Digest::update(&mut h, pk_x);
    Digest::update(&mut h, &XWING_LABEL);
    h.finalize().into()
}

pub struct XWingPublicKey {
    pq: ml_kem_768::EncapsKey,
    classical: X25519Public,
    raw: [u8; XWING_PUBLIC_BYTES],
}

impl XWingPublicKey {
    pub fn from_bytes(raw: &[u8]) -> Result<Self, String> {
        let arr: [u8; XWING_PUBLIC_BYTES] = raw
            .try_into()
            .map_err(|_| "Invalid X-Wing public key length".to_string())?;
        let pq_bytes: [u8; 1184] = arr[..1184].try_into().unwrap();
        let cl_bytes: [u8; 32] = arr[1184..1216].try_into().unwrap();
        let pq = ml_kem_768::EncapsKey::try_from_bytes(pq_bytes)
            .map_err(|_| "Invalid ML-KEM-768 public key".to_string())?;
        let classical = X25519Public::from(cl_bytes);
        Ok(Self { pq, classical, raw: arr })
    }

    #[allow(dead_code)]
    pub fn as_bytes(&self) -> &[u8; XWING_PUBLIC_BYTES] {
        &self.raw
    }

    pub fn encapsulate(&self) -> ([u8; 32], [u8; XWING_CIPHERTEXT_BYTES]) {
        let eph_secret = X25519Secret::from(random_bytes::<32>());
        let ct_x: [u8; 32] = X25519Public::from(&eph_secret).to_bytes();
        let ss_x: [u8; 32] = eph_secret.diffie_hellman(&self.classical).to_bytes();
        let (ss_m_obj, ct_m_obj) = self.pq.try_encaps().expect("ML-KEM encaps failed");
        let ss_m: [u8; 32] = ss_m_obj.into_bytes();
        let ct_m: [u8; 1088] = ct_m_obj.into_bytes();
        let pk_x: [u8; 32] = self.raw[1184..1216].try_into().unwrap();
        let shared = xwing_combine(&ss_m, &ss_x, &ct_x, &pk_x);
        let mut ct = [0u8; XWING_CIPHERTEXT_BYTES];
        ct[..1088].copy_from_slice(&ct_m);
        ct[1088..1120].copy_from_slice(&ct_x);
        (shared, ct)
    }
}

pub struct XWingPrivateKey {
    pq_dk: ml_kem_768::DecapsKey,
    pq_ek_bytes: [u8; 1184],
    classical: X25519Secret,
    classical_pk: [u8; 32],
}

impl XWingPrivateKey {
    pub fn from_seed(seed: [u8; 32]) -> Self {
        let mut shake = Shake256::default();
        shake.update(&seed);
        let mut expanded = [0u8; 96];
        shake.finalize_xof().read(&mut expanded);
        let d: [u8; 32] = expanded[0..32].try_into().unwrap();
        let z: [u8; 32] = expanded[32..64].try_into().unwrap();
        let sk_x: [u8; 32] = expanded[64..96].try_into().unwrap();
        let (ek, dk) = ml_kem_768::KG::keygen_from_seed(d, z);
        let classical = X25519Secret::from(sk_x);
        let classical_pk = X25519Public::from(&classical).to_bytes();
        Self {
            pq_dk: dk,
            pq_ek_bytes: ek.into_bytes(),
            classical,
            classical_pk,
        }
    }

    #[allow(dead_code)]
    pub fn generate() -> Self {
        Self::from_seed(random_bytes::<32>())
    }

    pub fn public_bytes(&self) -> [u8; XWING_PUBLIC_BYTES] {
        let mut out = [0u8; XWING_PUBLIC_BYTES];
        out[..1184].copy_from_slice(&self.pq_ek_bytes);
        out[1184..1216].copy_from_slice(&self.classical_pk);
        out
    }

    pub fn decapsulate(&self, ct: &[u8]) -> Result<[u8; 32], String> {
        if ct.len() != XWING_CIPHERTEXT_BYTES {
            return Err("Invalid X-Wing ciphertext length".into());
        }
        let ct_m_arr: [u8; 1088] = ct[..1088].try_into().unwrap();
        let ct_x_arr: [u8; 32] = ct[1088..1120].try_into().unwrap();
        let ct_m = ml_kem_768::CipherText::try_from_bytes(ct_m_arr)
            .map_err(|_| "Invalid ML-KEM ciphertext".to_string())?;
        let ss_m: [u8; 32] = self
            .pq_dk
            .try_decaps(&ct_m)
            .map_err(|_| "ML-KEM decaps failed".to_string())?
            .into_bytes();
        let peer_x = X25519Public::from(ct_x_arr);
        let ss_x: [u8; 32] = self.classical.diffie_hellman(&peer_x).to_bytes();
        Ok(xwing_combine(&ss_m, &ss_x, &ct_x_arr, &self.classical_pk))
    }
}

pub struct RootIdentity {
    #[allow(dead_code)]
    seed: [u8; ROOT_BYTES],
    signing_pk: [u8; SIGNING_PUBLIC_BYTES],
    signing_sk: ml_dsa_65::PrivateKey,
    storage_sk: XWingPrivateKey,
    identity_str: String,
}

impl RootIdentity {
    pub fn from_seed(seed: [u8; ROOT_BYTES]) -> Self {
        let mut dsa_seed = [0u8; 32];
        hkdf_sha384(&seed, ROOT_SALT, SIGNING_CONTEXT, &mut dsa_seed);
        let (pk, sk) = ml_dsa_65::KG::keygen_from_seed(&dsa_seed);
        let signing_pk = pk.into_bytes();

        let mut xwing_seed = [0u8; 32];
        hkdf_sha384(&seed, ROOT_SALT, STORAGE_CONTEXT, &mut xwing_seed);
        let storage_sk = XWingPrivateKey::from_seed(xwing_seed);

        let identity_str = identity_digest(&signing_pk);
        Self {
            seed,
            signing_pk,
            signing_sk: sk,
            storage_sk,
            identity_str,
        }
    }

    pub fn from_file_bytes(data: &[u8]) -> Result<Self, String> {
        if data.len() != ROOT_FILE_BYTES || &data[..8] != ROOT_MAGIC {
            return Err("Invalid identity file format".into());
        }
        let body = &data[..data.len() - 32];
        let checksum = &data[data.len() - 32..];
        let computed = sha256(body);
        if computed.ct_eq(checksum).unwrap_u8() != 1 {
            return Err("Identity file checksum mismatch".into());
        }
        let seed: [u8; ROOT_BYTES] = body[8..].try_into().unwrap();
        Ok(Self::from_seed(seed))
    }

    pub fn load(path: &Path) -> io::Result<Self> {
        let data = std::fs::read(path)?;
        Self::from_file_bytes(&data).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))
    }

    pub fn identity(&self) -> &str {
        &self.identity_str
    }

    pub fn signing_public_bytes(&self) -> &[u8; SIGNING_PUBLIC_BYTES] {
        &self.signing_pk
    }

    pub fn storage_public_bytes(&self) -> [u8; XWING_PUBLIC_BYTES] {
        self.storage_sk.public_bytes()
    }

    pub fn storage_key(&self) -> &XWingPrivateKey {
        &self.storage_sk
    }

    pub fn sign(&self, message: &[u8]) -> [u8; SIGNATURE_BYTES] {
        self.signing_sk
            .try_sign(message, &[])
            .expect("ML-DSA-65 sign failed")
    }

    #[allow(dead_code)]
    pub fn file_bytes(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(ROOT_FILE_BYTES);
        out.extend_from_slice(ROOT_MAGIC);
        out.extend_from_slice(&self.seed);
        let csum = sha256(&out);
        out.extend_from_slice(&csum);
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn root_identity_roundtrip_and_xwing_kem() {
        let seed = [0x42u8; ROOT_BYTES];
        let id = RootIdentity::from_seed(seed);
        assert_eq!(id.identity().len(), 44);
        let raw_id = identity_to_bytes(id.identity()).unwrap();
        assert_eq!(bytes32_to_identity(&raw_id), id.identity());

        let msg = b"asius-test-message";
        let sig = id.sign(msg);
        verify_signature(id.identity(), id.signing_public_bytes(), &sig, msg).unwrap();

        let pk = XWingPublicKey::from_bytes(&id.storage_public_bytes()).unwrap();
        let (ss1, ct) = pk.encapsulate();
        let ss2 = id.storage_key().decapsulate(&ct).unwrap();
        assert_eq!(ss1, ss2);

        let fb = id.file_bytes();
        let id2 = RootIdentity::from_file_bytes(&fb).unwrap();
        assert_eq!(id2.identity(), id.identity());
    }
}
