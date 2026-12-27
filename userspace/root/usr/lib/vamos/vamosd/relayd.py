import fcntl
from contextlib import contextmanager
import json
import os
import random
import ssl
import sys
import threading
import time

from vamos.vamosd.pqc import verify_signature
from websocket import create_connection

from vamos.vamosd.settings import Settings
from vamos.vamosd import pairing_invitation, xwing
from vamos.vamosd.program import program
from vamos.vamosd.settings import DATA_ROOT, RUN_ROOT, atomic_write
from vamos.vamosd.log import log
from vamos.vamosd.identity import get_device_identity, get_device_private_key, is_identity
from vamos.vamosd.service_hosts import relay_url
from vamos.vamosd.session import b64, canonical, unb64


AUTHORIZED_APPS_PATH = DATA_ROOT / "authorized-apps.json"
PAIR_TOKEN_SECONDS = 300
# Separate permissions of authorized peers (docs/vamosd.md, "Permissions").
# storage: recording keys. read: connect, live state, read-only methods, navigation. write: everything (implies read).
PERMISSION_KEYS = ("storage", "read", "write")
FULL_PERMISSIONS: dict[str, bool] = {"storage": True, "read": True, "write": True}
READ_PERMISSIONS: dict[str, bool] = {"storage": True, "read": True, "write": False}
STORAGE_PERMISSIONS: dict[str, bool] = {"storage": True, "read": False, "write": False}
_LEGACY_ROLES: dict[str, dict[str, bool]] = {
  "write": FULL_PERMISSIONS,
  "read": READ_PERMISSIONS,
  "storage": STORAGE_PERMISSIONS,
}


def normalize_permissions(value: object) -> dict[str, bool]:
  if not isinstance(value, dict) or not set(value).issubset(PERMISSION_KEYS):
    raise ValueError("Invalid permissions")
  for key, flag in value.items():
    if not isinstance(flag, bool):
      raise ValueError(f"Invalid permission flag: {key}")
  write = bool(value.get("write", False))
  read = bool(value.get("read", False)) or write
  storage = bool(value.get("storage", False))
  if not (storage or read or write):
    raise ValueError("Select at least one permission")
  return {"storage": storage, "read": read, "write": write}


def _stored_permissions(app: dict) -> dict[str, bool]:
  raw = app.get("permissions")
  if isinstance(raw, dict):
    try:
      return normalize_permissions(raw)
    except ValueError:
      pass
  legacy = app.get("role")
  return dict(_LEGACY_ROLES.get(legacy, FULL_PERMISSIONS) if isinstance(legacy, str) else FULL_PERMISSIONS)


_wake_event = threading.Event()


def wake() -> None:
  """Interrupt backoff sleep so the relay reconnects immediately after a network or ApiHost change."""
  _wake_event.set()


def backoff(retries: int, *, long: bool = False) -> float:
  cap = 120 if long else 10
  ceiling = min(cap, 2 ** min(retries, 7))
  return random.uniform(ceiling * 0.5, ceiling)


def not_registered(error: Exception) -> bool:
  """The relay refuses a device that has no Asius services registration (403 registration_required)."""
  if getattr(error, "status_code", None) != 403:
    return False
  body = getattr(error, "resp_body", None)
  try:
    return json.loads(body)["error"]["code"] == "registration_required"
  except (TypeError, ValueError, KeyError):
    return False


def wall_time() -> float:
  return time.time()  # noqa: TID251


def decode_storage_public_key(value: str) -> xwing.PublicKey:
  if not isinstance(value, str) or len(value) != 1622:
    raise ValueError('Invalid recording public key')
  return xwing.PublicKey(unb64(value))


# The relay room checks the authorized apps at each message, up to 100 times a second.
# Validate a stored value once; key validation (base58 and ML-KEM) cost relayd 10 % of a small core.
_authorized_cache: tuple[tuple[int, int, int] | None, dict[str, dict[str, object]]] | None = None


def authorized_apps_version() -> tuple[int, int, int] | None:
  """Each write replaces the file: a new inode and change time."""
  try:
    stat = os.stat(AUTHORIZED_APPS_PATH)
    return stat.st_ino, stat.st_ctime_ns, stat.st_size
  except FileNotFoundError:
    return None


def load_authorized_apps(*, strict: bool = False) -> dict[str, dict[str, object]]:
  global _authorized_cache
  try:
    version = authorized_apps_version()
    if not strict and _authorized_cache is not None and _authorized_cache[0] == version:
      return {key: {**record, "permissions": dict(record["permissions"])} for key, record in _authorized_cache[1].items()}
    try:
      raw_apps = json.loads(AUTHORIZED_APPS_PATH.read_bytes())
    except FileNotFoundError:
      raw_apps = {}
    if not isinstance(raw_apps, dict):
      raise ValueError("Invalid authorized apps storage")
    apps: dict[str, dict[str, object]] = {}
    for public_key, app in raw_apps.items():
      if not is_identity(public_key):
        continue
      record: dict[str, object] = {"publicKey": public_key}
      if isinstance(app, dict):
        if isinstance(app.get("storagePublicKey"), str):
          try:
            decode_storage_public_key(app["storagePublicKey"])
          except ValueError:
            continue
          record["storagePublicKey"] = app["storagePublicKey"]
        if isinstance(app.get("label"), str):
          record["label"] = app["label"]
        if isinstance(app.get("createdAt"), (int, float)):
          record["createdAt"] = int(app["createdAt"])
        record["permissions"] = _stored_permissions(app)
      else:
        record["permissions"] = dict(FULL_PERMISSIONS)
      apps[public_key] = record
    _authorized_cache = (version, apps)
    return {key: {**record, "permissions": dict(record["permissions"])} for key, record in apps.items()}
  except Exception:
    if strict:
      raise
    return {}


def connecting_apps() -> dict[str, dict[str, object]]:
  """Peers that may open a session (relay or Bluetooth). Storage-only peers never connect."""
  return {key: app for key, app in load_authorized_apps().items() if app["permissions"]["read"]}


def app_permissions(public_key: str) -> dict[str, bool] | None:
  app = load_authorized_apps().get(public_key)
  return dict(app["permissions"]) if app else None


def _notify_relay_allowlist() -> None:
  from vamos.vamosd import relay
  relay.notify_allowlist()


def _close_peer_sessions(public_key: str) -> None:
  from vamos.vamosd import agent_tools, relay
  relay.terminal_manager.close_identity(public_key)
  agent_tools.commands.close_owner(public_key)
  bluetoothd = sys.modules.get("vamos.vamosd.bluetoothd")
  engine = getattr(bluetoothd, "active_engine", None) if bluetoothd is not None else None
  if engine is not None:
    engine.terminal_manager.close_identity(public_key)


def save_authorized_apps(apps: dict[str, dict[str, object]]) -> None:
  # Programs read this file to encrypt data for the paired apps.
  atomic_write(AUTHORIZED_APPS_PATH, json.dumps(apps, separators=(",", ":")).encode(), 0o644)
  _notify_relay_allowlist()


@contextmanager
def authorized_apps_lock():
  RUN_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
  with os.fdopen(os.open(RUN_ROOT / 'authorized-peers.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    yield


def authorize_app(public_key: str, storage_public_key: str, permissions: dict[str, bool], label: str | None = None) -> dict[str, object]:
  """Save a peer with permissions. A new authorization replaces the permissions of an existing peer."""
  perms = normalize_permissions(permissions)
  if perms["read"]:
    program.require_idle()
  if not is_identity(public_key):
    raise ValueError("invalid app peer key")
  decode_storage_public_key(storage_public_key)
  if label is not None and (not isinstance(label, str) or len(label) > 80):
    raise ValueError("Invalid app label")
  with authorized_apps_lock():
    apps = load_authorized_apps(strict=True)
    existing = apps.get(public_key)
    if existing and existing["permissions"]["write"] and not perms["write"]:
      if not any(app["permissions"]["write"] for key, app in apps.items() if key != public_key):
        raise ValueError("Keep at least one app with full access")
    app = existing or {"publicKey": public_key, "createdAt": int(wall_time())}
    app["storagePublicKey"] = storage_public_key
    app["permissions"] = perms
    app.pop("role", None)
    if label:
      app["label"] = label
    apps[public_key] = app
    save_authorized_apps(apps)
  if not perms["write"]:
    _close_peer_sessions(public_key)
  return app


def add_authorized_peer(public_key: str, storage_public_key: str, permissions: dict[str, bool], label: str) -> dict[str, object]:
  """Add a peer directly by public key (Share with Asius, MCP OAuth, agent keys)."""
  perms = normalize_permissions(permissions)
  if not label or len(label) > 80:
    raise ValueError("Invalid app label")
  return authorize_app(public_key, storage_public_key, perms, label)


def set_app_permissions(public_key: str, permissions: dict[str, bool]) -> dict[str, object]:
  perms = normalize_permissions(permissions)
  program.require_idle()
  with authorized_apps_lock():
    apps = load_authorized_apps(strict=True)
    if public_key not in apps:
      raise ValueError("This app is not authorized")
    if not perms["write"] and not any(app["permissions"]["write"] for key, app in apps.items() if key != public_key):
      raise ValueError("Keep at least one app with full access")
    apps[public_key]["permissions"] = perms
    apps[public_key].pop("role", None)
    save_authorized_apps(apps)
    app = apps[public_key]
  if not perms["write"]:
    _close_peer_sessions(public_key)
  return app


def forget_app(public_key: str) -> bool:
  with authorized_apps_lock():
    apps = load_authorized_apps(strict=True)
    existed = public_key in apps
    apps.pop(public_key, None)
    if existed:
      save_authorized_apps(apps)
  if existed:
    _close_peer_sessions(public_key)
  return existed


def sign_jwt(payload: dict, expiry_seconds: int) -> str:
  now = int(wall_time())
  key = get_device_private_key()
  header = {"alg": "ML-DSA-65", "typ": "JWT", "key": b64(key.public_key().public_bytes_raw())}
  body = {**payload, "iat": now, "nbf": now, "exp": now + expiry_seconds}
  signed = f"{b64(canonical(header))}.{b64(canonical(body))}"
  return f"{signed}.{b64(key.sign(signed.encode()))}"


def pairing_url(recipient: str, permissions: dict[str, bool]) -> str:
  """A one-time invitation for another app. The signed token holds the permissions that the device grants."""
  perms = normalize_permissions(permissions)
  token = sign_jwt({"type": "pair", "to": recipient, "permissions": perms, "jti": pairing_invitation.issue(recipient, PAIR_TOKEN_SECONDS)}, PAIR_TOKEN_SECONDS)
  _notify_relay_allowlist()
  return f"https://app.asius.ai/pair#token={token}"


def verify_pair_token(token: str | None, recipient: str) -> dict[str, bool] | None:
  """Consume a valid invitation. Return its permissions, or None."""
  try:
    if not isinstance(token, str) or len(token) > 16384:
      return None
    header, payload, signature = token.split('.')
    algorithm = json.loads(unb64(header))
    if algorithm.get('alg') != 'ML-DSA-65':
      return None
    verify_signature(recipient, unb64(algorithm['key']), unb64(signature), f"{header}.{payload}".encode())
    verified = json.loads(unb64(payload))
    if verified.get("type") != "pair" or verified.get("to") != recipient or "permissions" not in verified:
      return None
    perms = normalize_permissions(verified["permissions"])
    if pairing_invitation.consume(verified.get("jti"), recipient):
      _notify_relay_allowlist()
      return perms
    return None
  except Exception:
    return None


def run() -> None:
  from vamos.vamosd import relay

  params = Settings()
  dongle_id = get_device_identity()
  conn_start = None
  conn_retries = 0
  while True:
    _wake_event.clear()
    relay_host = params.get("ApiHost", return_default=True)
    if not relay_host:
      _wake_event.wait(1)
      continue
    ws = None
    unregistered = False
    try:
      if conn_start is None:
        conn_start = time.monotonic()

      ws_uri = relay_url(relay_host) + "/v1/devices/" + dongle_id + "/relay/" + dongle_id
      log.event("relayd.main.connecting_ws", ws_uri=ws_uri, retries=conn_retries)
      tls = ssl.create_default_context()
      ws = create_connection(ws_uri, enable_multithread=True, timeout=30.0, sslopt={"context": tls})
      challenge = json.loads(ws.recv())
      if challenge.get("type") != "challenge" or not isinstance(challenge.get("challenge"), str):
        raise ValueError("relay did not send an authentication challenge")
      proof = f"asius-room-auth-pq-v1\n{dongle_id}\n{dongle_id}\n{challenge['challenge']}\n".encode()
      signature = b64(get_device_private_key().sign(proof))
      ws.send(json.dumps({"type": "authenticate", "signature": signature, "key": b64(get_device_private_key().public_key().public_bytes_raw())}))
      if json.loads(ws.recv()).get("type") != "ready":
        raise ValueError("relay authentication failed")
      log.event("relayd.main.connected_ws", ws_uri=ws_uri, retries=conn_retries, duration=time.monotonic() - conn_start)
      conn_start = None
      conn_retries = 0
      relay.handle_long_poll(ws, relay_host, dongle_id)
    except (KeyboardInterrupt, SystemExit):
      break
    except Exception as error:
      if not_registered(error):
        unregistered = True
        # Expected until the owner enables Asius services in the app. The backoff keeps the retries rare.
        log.event("relayd.main.not_registered", retries=conn_retries)
      else:
        log.exception("relayd.main.exception")
      conn_retries += 1
    finally:
      if ws is not None:
        ws.close()

    if _wake_event.wait(backoff(conn_retries, long=unregistered)):
      conn_retries = 0
