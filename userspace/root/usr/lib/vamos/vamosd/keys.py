"""Purpose-bound device key operations for the installed program (docs/vamosd.md, "Device keys").

The program never reads the root secret. The agent signs only the message types below, and builds or checks each one.
Agent messages (relay authentication, sessions, pairing invitations) are outside these
formats: the program can never sign them, and it can never export a key.
"""
from __future__ import annotations

import os
import re
import time
from functools import cache
from typing import Any
from urllib.parse import unquote

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from vamos.vamosd.identity import get_device_private_key
from vamos.vamosd.pqc import RootIdentity
from vamos.vamosd.service_hosts import api_origin, service_host
from vamos.vamosd.session import b64, canonical, unb64

# Asius request signature (api/schema/request-proof.ts): one format for the API and storage.
REQUEST_SCOPE = "asius-request-v1"
REQUEST_LIFETIME = 60
REQUEST_KEYS = frozenset({"aud", "method", "path", "bodyHash"})
BODY_HASH = re.compile(r"[A-Za-z0-9_-]{43}")
# Storage protocol 2 (storage-recordings skill): signed canonical JSON objects.
STORAGE_VERSION = 2
STORAGE_ACCESS_KEYS = frozenset({"v", "owner", "signingKey", "version", "updatedAt", "activeKey", "authorizedApps", "keys"})
STORAGE_INDEX_KEYS = frozenset({"alg", "owner", "path", "signingKey", "storedLength", "fragments"})
STORAGE_INDEX_OPTIONAL_KEYS = frozenset({"v", "codec", "contentType", "startOffsetMs", "plaintextLength", "discardedBytes",
                                         "checksumSha256", "keyId", "kid"})
STORAGE_INDEX_ALLOWED_KEYS = STORAGE_INDEX_KEYS | STORAGE_INDEX_OPTIONAL_KEYS
GRANT_ALGORITHM = "XWING-HKDF-SHA384-A256GCM"
METHODS = ("GET", "POST", "PUT", "DELETE")
MAX_PATH = 2048
MAX_DOCUMENT_BYTES = 1024 * 1024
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


def authorization(aud: str, method: str, path: str, body_hash: str) -> str:
  """`Authorization` header value for one request. The agent uses it directly (service registration)."""
  key = device_key()
  now = int(time.time())
  claims = {"scope": REQUEST_SCOPE, "aud": aud, "identity": key.identity(), "signingKey": b64(key.public_key().public_bytes_raw()),
            "method": method, "path": path, "bodyHash": body_hash, "iat": now, "exp": now + REQUEST_LIFETIME, "nonce": b64(os.urandom(16))}
  return "Asius " + b64(canonical(claims | {"signature": b64(key.sign(canonical(claims)))}))


def _api_request_allowed(method: str, path: str, identity: str) -> bool:
  """The program reaches navigation, TURN, registration, and its storage pointer."""
  route = path.split("?", 1)[0]
  return ((method == "GET" and route.startswith("/v1/nav/")) or (method == "POST" and route == "/v1/turn/credentials")
          or (method == "PUT" and route == f"/v1/devices/{identity}/storage")
          or (method == "POST" and route == f"/v1/devices/{identity}/registration"))


def sign_request(request: Any) -> str:
  if not isinstance(request, dict) or set(request) != REQUEST_KEYS:
    raise KeyRequestError("request must contain only aud, method, path, and bodyHash")
  try:
    aud = service_host(request["aud"], "https")
  except ValueError:
    aud = ""
  if not aud or aud != request["aud"]:
    raise KeyRequestError("aud must be an https origin")
  method, path = request["method"], _string(request["path"], "path")
  route = path.split("?", 1)[0]
  route_lower = route.lower()
  decoded = unquote(unquote(route))
  if (method not in METHODS or not path.startswith("/")
      or any(ord(c) < 0x20 or ord(c) == 0x7f or c.isspace() or c in "#\\" for c in path)
      or any(ord(c) < 0x20 or ord(c) == 0x7f or c in "#\\" for c in decoded)
      or "%2f" in route_lower or "%5c" in route_lower
      or any(segment in (".", "..") for segment in route.split("/"))
      or any(segment in (".", "..") for segment in decoded.split("/"))):
    raise KeyRequestError("Invalid method or path")
  if not isinstance(request["bodyHash"], str) or not BODY_HASH.fullmatch(request["bodyHash"]):
    raise KeyRequestError("Invalid body hash")
  identity = public_keys()["identity"]
  try:
    api = api_origin()
  except RuntimeError:
    api = ""
  allowed = _api_request_allowed(method, path, identity) if aud == api else path.startswith(f"/v1/{identity}/")
  if not allowed:
    raise KeyRequestError("The program cannot sign this request")
  return authorization(aud, method, path, request["bodyHash"])


def _own(document: dict, field: str) -> None:
  keys = public_keys()
  if document.get(field) != keys["identity"] or document.get("signingKey") != keys["signingKey"]:
    raise KeyRequestError("The document must name this device and its signing key")


def sign_storage(purpose: str, document: Any) -> str:
  """Sign a storage object. The signed bytes are always a canonical JSON object, unlike every agent message."""
  if not isinstance(document, dict):
    raise KeyRequestError("document must be an object")
  if purpose == "storage-access":
    if set(document) != STORAGE_ACCESS_KEYS:
      raise KeyRequestError("Invalid storage access document")
    _own(document, "owner")
  elif purpose == "storage-index":
    if not (STORAGE_INDEX_KEYS <= set(document) <= STORAGE_INDEX_ALLOWED_KEYS) or not isinstance(document["fragments"], list):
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
  if purpose == "request" and set(params) == {"purpose", "request"}:
    return {"authorization": sign_request(params["request"])}
  if purpose in ("storage-access", "storage-index") and set(params) == {"purpose", "document"}:
    return {"signature": sign_storage(purpose, params["document"])}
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
    iv = unb64(grant["iv"])
    if len(iv) != 12:
      raise ValueError("Invalid IV length")
    shared = device_key().storage_key().decapsulate(unb64(grant["kem"]))
    wrap_key = HKDF(algorithm=hashes.SHA384(), length=32, salt=f"asius-data-access-xwing-v1:{owner}:{key_id}".encode(),
                    info=f"{owner}:{owner}".encode()).derive(shared)
    aad = {name: value for name, value in grant.items() if name != "ciphertext"} | {"owner": owner}
    folder_key = AESGCM(wrap_key).decrypt(iv, unb64(grant["ciphertext"]), canonical(aad))
  except Exception as error:
    raise KeyRequestError("Recording grant does not open") from error
  return {"key": b64(folder_key)}


REQUESTS = {"sign": sign, "unwrapRecordingKey": unwrap_recording_key}
