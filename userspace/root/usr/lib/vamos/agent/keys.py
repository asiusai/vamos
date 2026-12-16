"""Purpose-bound device key operations for the installed program (docs/agent.md, "Device keys").

The program never reads the root secret. The agent signs only the message types below, and builds or checks each one.
Agent messages (relay authentication, sessions, pairing invitations, service registration) are outside these
formats: the program can never sign them, and it can never export a key.
"""
from __future__ import annotations

import re
import time
from functools import cache
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from vamos.agent.identity import get_device_private_key
from vamos.agent.pqc import RootIdentity
from vamos.agent.session import b64, canonical, unb64

# Asius tokens (JWT) that the program may request. The agent sets type, audience, identity, and lifetime.
TOKENS: dict[str, tuple[str, int]] = {
  "navigation": ("asius-navigation", 60),
  "turn": ("asius-turn", 60),
  "storage-home": ("asius-services", 300),
}
# Storage protocol 2 (storage-recordings skill): signed canonical JSON objects.
STORAGE_VERSION = 2
STORAGE_REQUEST_SCOPE = "asius-storage-request-pq-v1"
STORAGE_REQUEST_KEYS = frozenset({"v", "identity", "signingKey", "method", "path", "bodyHash", "scope", "timestamp"})
STORAGE_ACCESS_KEYS = frozenset({"v", "owner", "signingKey", "version", "updatedAt", "activeKey", "authorizedApps", "keys"})
STORAGE_INDEX_KEYS = frozenset({"alg", "owner", "path", "signingKey", "encryptedLength", "fragments"})
GRANT_ALGORITHM = "XWING-HKDF-SHA384-A256GCM"
METHODS = ("GET", "POST", "PUT", "DELETE")
MAX_PATH = 2048
MAX_DOCUMENT_BYTES = 256 * 1024
KEY_ID = re.compile(r"k_[A-Za-z0-9_-]{1,64}")


class KeyRequestError(ValueError):
  pass


@cache
def device_key() -> RootIdentity:
  return get_device_private_key()


def public_keys() -> dict[str, str]:
  key = device_key()
  return {"identity": key.identity(), "signingKey": b64(key.public_key().public_bytes_raw()),
          "storageKey": b64(key.storage_key().public_key().public_bytes_raw())}


def _string(value: Any, name: str, limit: int = MAX_PATH) -> str:
  if not isinstance(value, str) or not 0 < len(value) <= limit:
    raise KeyRequestError(f"{name} must be a string of 1 to {limit} characters")
  return value


def _request_line(claims: Any) -> tuple[str, str]:
  if not isinstance(claims, dict) or set(claims) != {"method", "path"}:
    raise KeyRequestError("claims must contain only method and path")
  if claims["method"] not in METHODS:
    raise KeyRequestError("Unsupported method")
  path = _string(claims["path"], "path")
  if not path.startswith("/"):
    raise KeyRequestError("path must start with /")
  return claims["method"], path


def sign_token(purpose: str, claims: Any) -> str:
  audience, lifetime = TOKENS[purpose]
  key = device_key()
  identity = key.identity()
  if purpose == "storage-home":
    if not isinstance(claims, dict) or set(claims) != {"storage"}:
      raise KeyRequestError("claims must contain only storage")
    payload = {"type": purpose, "aud": audience, "device": identity, "storage": _string(claims["storage"], "storage")}
  else:
    method, path = _request_line(claims)
    payload = {"type": purpose, "aud": audience, "identity": identity, "method": method, "path": path}
  now = int(time.time())
  header = {"alg": "ML-DSA-65", "typ": "JWT", "key": b64(key.public_key().public_bytes_raw())}
  signed = f"{b64(canonical(header))}.{b64(canonical(payload | {'iat': now, 'nbf': now, 'exp': now + lifetime}))}"
  return f"{signed}.{b64(key.sign(signed.encode()))}"


def _own(document: dict, field: str) -> None:
  keys = public_keys()
  if document.get(field) != keys["identity"] or document.get("signingKey") != keys["signingKey"]:
    raise KeyRequestError("The document must name this device and its signing key")


def sign_storage(purpose: str, document: Any) -> str:
  """Sign a storage object. The signed bytes are always a canonical JSON object, unlike every agent message."""
  if not isinstance(document, dict):
    raise KeyRequestError("document must be an object")
  if purpose == "storage-request":
    if set(document) != STORAGE_REQUEST_KEYS or document["scope"] != STORAGE_REQUEST_SCOPE:
      raise KeyRequestError("Invalid storage request claims")
    _own(document, "identity")
  elif purpose == "storage-access":
    if set(document) != STORAGE_ACCESS_KEYS:
      raise KeyRequestError("Invalid storage access document")
    _own(document, "owner")
  elif purpose == "storage-index":
    if not STORAGE_INDEX_KEYS <= set(document) or "signature" in document or not isinstance(document["fragments"], list):
      raise KeyRequestError("Invalid recording index")
    _own(document, "owner")
  else:
    raise KeyRequestError("Unknown purpose")
  if document.get("v", STORAGE_VERSION) != STORAGE_VERSION:
    raise KeyRequestError("Unsupported storage version")
  message = canonical(document)
  if len(message) > MAX_DOCUMENT_BYTES:
    raise KeyRequestError("document is too large")
  return b64(device_key().sign(message))


def sign(params: Any) -> dict[str, str]:
  if not isinstance(params, dict):
    raise KeyRequestError("params must be an object")
  purpose = params.get("purpose")
  if purpose in TOKENS:
    return {"token": sign_token(purpose, params.get("claims"))}
  if isinstance(purpose, str) and purpose.startswith("storage-"):
    return {"signature": sign_storage(purpose, params.get("document"))}
  raise KeyRequestError("Unknown purpose")


def unwrap_recording_key(params: Any) -> dict[str, str]:
  """Open a recording folder key that this device granted to itself (storage access document)."""
  if not isinstance(params, dict) or set(params) != {"keyId", "grant"}:
    raise KeyRequestError("params must contain keyId and grant")
  key_id, grant = params["keyId"], params["grant"]
  if not isinstance(key_id, str) or not KEY_ID.fullmatch(key_id) or not isinstance(grant, dict):
    raise KeyRequestError("Invalid key ID or grant")
  owner = public_keys()["identity"]
  if (grant.get("v") != STORAGE_VERSION or grant.get("alg") != GRANT_ALGORITHM or grant.get("from") != owner
      or grant.get("to") != owner or grant.get("keyId") != key_id):
    raise KeyRequestError("Invalid recording grant")
  try:
    shared = device_key().storage_key().decapsulate(unb64(grant["kem"]))
    wrap_key = HKDF(algorithm=hashes.SHA384(), length=32, salt=f"asius-data-access-xwing-v1:{owner}:{key_id}".encode(),
                    info=f"{owner}:{owner}".encode()).derive(shared)
    aad = {name: value for name, value in grant.items() if name != "ciphertext"} | {"owner": owner}
    folder_key = AESGCM(wrap_key).decrypt(unb64(grant["iv"]), unb64(grant["ciphertext"]), canonical(aad))
  except Exception as error:
    raise KeyRequestError("Recording grant does not open") from error
  return {"key": b64(folder_key)}


REQUESTS = {"sign": sign, "unwrapRecordingKey": unwrap_recording_key}
