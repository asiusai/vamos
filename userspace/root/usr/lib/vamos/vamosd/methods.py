"""Agent app methods and the router to the program's methods. Both transports (relay and Bluetooth) use route()."""
from __future__ import annotations

import base64
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from vamos.vamosd import agent_tools
from vamos.vamosd import network as _network  # noqa: F401  registers the network methods
from vamos.vamosd import relayd, stack
from vamos.vamosd.clock import ClockChallenges
from vamos.vamosd.device_name import get_device_name
from vamos.vamosd.dispatch import _json_value, _string, dispatcher
from vamos.vamosd.identity import get_device_identity
from vamos.vamosd.log import log
from vamos.vamosd.program import ProgramError, program
from vamos.vamosd.relayd import (
  FULL_PERMISSIONS,
  PERMISSION_KEYS,
  UNSET,
  add_authorized_peer,
  app_permissions,
  forget_app,
  load_authorized_apps,
  normalize_permissions,
  pairing_url,
  set_app_permissions,
)
from vamos.vamosd.rpc import INVALID_PARAMS, METHOD_NOT_FOUND, NOT_ALLOWED, NOT_AUTHORIZED, boolean, dict_of, either, error_object, handle, list_of, one_of, regex
from vamos.vamosd.settings import KEYS, Settings

OS_VERSION_FILE = Path("/VERSION")
OS_UPDATE_STATE_FILE = Path("/data/vamos/update/state.json")
BOOT_ID_FILE = Path("/proc/sys/kernel/random/boot_id")
RESET_MARKER = Path("/data/__system_reset__")
LIVE_STATE_INTERVAL_S = 0.2
MAX_GITHUB_KEYS_BYTES = 64 * 1024
SSH_KEY_TYPES = frozenset({
  "ssh-ed25519",
  "ecdsa-sha2-nistp256",
  "ecdsa-sha2-nistp384",
  "ecdsa-sha2-nistp521",
  "sk-ssh-ed25519@openssh.com",
  "sk-ecdsa-sha2-nistp256@openssh.com",
  "ssh-rsa",
  "ssh-mldsa44-ed25519",
})
# Settings the app reads with getSettings and the live state. The other keys are internal.
READABLE_SETTINGS = ("ApiHost", "AppTerminalEnabled", "DeviceName", "GithubSshKeys", "GithubUsername", "PhysicalPasswordLogin", "SshEnabled")
# Settings the app may change with setSettings. Other settings have their own methods (setDeviceName, setGithubUsername).
WRITABLE_SETTINGS = {"SshEnabled", "PhysicalPasswordLogin", "ApiHost"}
# Settings that change device access: the busy lock blocks them.
ACCESS_SETTINGS = {"SshEnabled", "PhysicalPasswordLogin", "ApiHost"}
LIVE_SETTINGS = ("SshEnabled", "PhysicalPasswordLogin", "AppTerminalEnabled", "ApiHost")
# vamosd methods for peers with read (without write). Every other vamosd method, agent tools, and the terminal need write.
READ_METHODS = frozenset({"echo", "getCapabilities", "getSettings", "getNetworkState"})
# Methods that can take long. Transports run them outside their receive loop.
BLOCKING_METHODS = {
  "installStack", "getStackBranches", "uninstallStack", "connectNetwork", "setGithubUsername", "factoryReset",
  "getNetworkState", "execCommand", "startCommand", "pollCommand", "stopCommand",
  "listFiles", "readFile", "writeFile", "editFile", "searchFiles",
}

_int = lambda v: isinstance(v, int) and not isinstance(v, bool)
_permissions_param = dict_of(one_of(*PERMISSION_KEYS), boolean)

clock_challenges = ClockChallenges()


_os_version_cache: tuple[str, tuple[int, int, int], str] | None = None
_boot_id_cache: tuple[str, str] | None = None
_os_update_cache: tuple[str, tuple[int, int, int], dict[str, Any] | None] | None = None


def _file_version(path: Path) -> tuple[int, int, int] | None:
  try:
    st = path.stat()
    return (st.st_ino, st.st_mtime_ns, st.st_size)
  except OSError:
    return None


def os_version() -> str:
  global _os_version_cache
  key = str(OS_VERSION_FILE)
  ver = _file_version(OS_VERSION_FILE)
  if ver is None:
    return ""
  if _os_version_cache is not None and _os_version_cache[0] == key and _os_version_cache[1] == ver:
    return _os_version_cache[2]
  try:
    val = OS_VERSION_FILE.read_text().strip()
  except OSError:
    return ""
  _os_version_cache = (key, ver, val)
  return val


def boot_id() -> str:
  global _boot_id_cache
  key = str(BOOT_ID_FILE)
  if _boot_id_cache is not None and _boot_id_cache[0] == key:
    return _boot_id_cache[1]
  try:
    val = BOOT_ID_FILE.read_text().strip()
  except OSError:
    return ""
  if val:
    _boot_id_cache = (key, val)
  return val


def os_update_state() -> dict[str, Any] | None:
  """The vamos-update install state: {state, phase, progress, version, error}, or None before the first install."""
  global _os_update_cache
  key = str(OS_UPDATE_STATE_FILE)
  ver = _file_version(OS_UPDATE_STATE_FILE)
  if ver is None:
    return None
  if _os_update_cache is not None and _os_update_cache[0] == key and _os_update_cache[1] == ver:
    cached = _os_update_cache[2]
    return dict(cached) if cached is not None else None
  try:
    value = json.loads(OS_UPDATE_STATE_FILE.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  if not isinstance(value, dict) or not isinstance(value.get("state"), str):
    _os_update_cache = (key, ver, None)
    return None
  progress = value.get("progress")
  parsed = {
    "state": value["state"],
    "phase": str(value["phase"]) if isinstance(value.get("phase"), str) else None,
    "progress": progress if isinstance(progress, (int, float)) and not isinstance(progress, bool) else None,
    "version": str(value["version"]) if isinstance(value.get("version"), str) else None,
    "error": str(value["error"])[-4096:] if value.get("error") else None,
  }
  _os_update_cache = (key, ver, parsed)
  return dict(parsed)


# Agent methods

dispatcher.add_method(lambda message: message, method_name="echo", message=_json_value)


@dispatcher.add_method(url=_string, branch=either(one_of(None), _string))
def installStack(url: str, branch: str | None = None) -> dict[str, Any]:
  return stack.install(url, branch)


@dispatcher.add_method(url=_string)
def getStackBranches(url: str) -> dict[str, Any]:
  return stack.branches(url)


@dispatcher.add_method
def uninstallStack() -> dict[str, Any]:
  return stack.uninstall()


def __getattr__(name: str) -> Any:
  if name == "requests":
    import requests as mod
    globals()["requests"] = mod
    return mod
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dispatcher.add_method(name=_string)
def setDeviceName(name: str) -> dict[str, str]:
  name = name.strip()
  if not name or len(name) > 40 or not name.isprintable():
    raise ValueError("device name must be 1-40 printable characters")
  Settings().put("DeviceName", name)
  from vamos.vamosd.device_name import sync_device_hostname
  try:
    sync_device_hostname(name)
  except Exception:
    log.exception("agent.hostname_failed")
  bluetoothd = sys.modules.get("vamos.vamosd.bluetoothd")
  if bluetoothd is not None:
    bluetoothd.wake_advertisement()
  return {"name": name}


def _peer(app: dict[str, Any]) -> dict[str, Any]:
  return {
    "publicKey": app["publicKey"],
    "label": app.get("label"),
    "createdAt": app.get("createdAt"),
    "expiresAt": app.get("expiresAt"),
    "permissions": dict(app["permissions"]),
  }


@dispatcher.add_method
def getAuthorizedPeers() -> dict[str, Any]:
  return {"peers": [_peer(app) for app in load_authorized_apps().values()]}


@dispatcher.add_method(publicKey=_string)
def removeAuthorizedPeer(publicKey: str) -> dict[str, Any]:
  return {"removed": forget_app(publicKey)}


@dispatcher.add_method(publicKey=_string, permissions=_permissions_param,
                       storagePublicKey=either(one_of(None), _string),
                       label=either(one_of(None), regex(r"[^\x00-\x1f]{1,80}")),
                       expiresAt=either(one_of(None), _int))
def setAuthorizedPeer(publicKey: str, permissions: dict[str, bool], storagePublicKey: str | None = None,
                      label: str | None = None, expiresAt: Any = UNSET) -> dict[str, Any]:
  """Add a peer directly by public key (with storagePublicKey and label) or change an existing peer's permissions or expiry."""
  perms = normalize_permissions(permissions)
  if storagePublicKey is not None or label is not None:
    if not storagePublicKey or not label:
      raise ValueError("Adding a peer requires storagePublicKey and label")
    return _peer(add_authorized_peer(publicKey, storagePublicKey, perms, label, None if expiresAt is UNSET else expiresAt))
  return _peer(set_app_permissions(publicKey, perms, expiresAt))


@dispatcher.add_method(permissions=_permissions_param, expiresAt=either(one_of(None), _int))
def getPairingUrl(permissions: dict[str, bool], expiresAt: int | None = None) -> str:
  program.require_idle()
  return pairing_url(get_device_identity(), permissions, expiresAt)


@dispatcher.add_method(command=_string, cwd=either(one_of(None), _string),
                       timeoutMs=either(one_of(None), _int), maxOutputBytes=either(one_of(None), _int))
def execCommand(command: str, cwd: str | None = None, timeoutMs: int | None = None, maxOutputBytes: int | None = None) -> dict[str, Any]:
  return agent_tools.exec_command(command, cwd, timeoutMs, maxOutputBytes)


@dispatcher.add_method(path=_string, maxEntries=either(one_of(None), _int), offset=either(one_of(None), _int))
def listFiles(path: str, maxEntries: int | None = None, offset: int | None = None) -> dict[str, Any]:
  return agent_tools.list_files(path, maxEntries, offset)


@dispatcher.add_method(path=_string, startLine=either(one_of(None), _int), endLine=either(one_of(None), _int),
                       maxBytes=either(one_of(None), _int))
def readFile(path: str, startLine: int | None = None, endLine: int | None = None, maxBytes: int | None = None) -> dict[str, Any]:
  return agent_tools.read_file(path, startLine, endLine, maxBytes)


@dispatcher.add_method(path=_string, content=_string)
def writeFile(path: str, content: str) -> dict[str, Any]:
  return agent_tools.write_file(path, content)


@dispatcher.add_method(path=_string, oldText=_string, newText=_string, replaceAll=either(one_of(None), boolean))
def editFile(path: str, oldText: str, newText: str, replaceAll: bool | None = None) -> dict[str, Any]:
  return agent_tools.edit_file(path, oldText, newText, bool(replaceAll))


@dispatcher.add_method(path=_string, query=_string, maxMatches=either(one_of(None), _int))
def searchFiles(path: str, query: str, maxMatches: int | None = None) -> dict[str, Any]:
  return agent_tools.search_files(path, query, maxMatches)


def validate_ssh_keys(text: str) -> str:
  """Validate plain authorized_keys lines: known key type, valid base64 blob, optional printable comment."""
  validated: list[str] = []
  for raw_line in text.split("\n"):
    line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
    if not line:
      continue
    if line[0].isspace() or any(ord(c) < 0x20 or ord(c) == 0x7f or not c.isprintable() for c in line):
      raise ValueError("Invalid SSH key line")
    parts = line.split(" ", 2)
    if len(parts) < 2:
      raise ValueError("Invalid SSH key line")
    key_type, key_blob = parts[0], parts[1]
    if key_type not in SSH_KEY_TYPES or not key_blob:
      raise ValueError("Invalid or unsupported SSH key type")
    try:
      decoded = base64.b64decode(key_blob.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as error:
      raise ValueError("Invalid SSH key encoding") from error
    if not decoded:
      raise ValueError("Invalid SSH key blob")
    validated.append(line)
  if not validated:
    raise ValueError("No valid SSH keys found")
  return "\n".join(validated)


@dispatcher.add_method(username=regex(r'\s*(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?)?\s*'))
def setGithubUsername(username: str) -> dict[str, str | None]:
  program.require_idle()
  params = Settings()
  username = username.strip()
  if not username:
    params.remove("GithubUsername")
    params.remove("GithubSshKeys")
    return {"username": None}
  req = globals().get("requests")
  if req is None:
    req = __getattr__("requests")
  with req.get(f"https://github.com/{username}.keys", timeout=15, allow_redirects=False, stream=True) as response:
    response.raise_for_status()
    if response.status_code != 200:
      raise ValueError(f"Unexpected response status {response.status_code} for user '{username}'")
    chunks = bytearray()
    for chunk in response.iter_content(chunk_size=8192):
      chunks.extend(chunk)
      if len(chunks) > MAX_GITHUB_KEYS_BYTES:
        raise ValueError("GitHub SSH keys response is too large")
  try:
    text = chunks.decode("utf-8")
  except UnicodeDecodeError as error:
    raise ValueError("GitHub SSH keys response is not valid UTF-8") from error
  keys = validate_ssh_keys(text)
  program.require_idle()
  params.put("GithubUsername", username)
  params.put("GithubSshKeys", keys)
  return {"username": username}


def factory_reset() -> None:
  program.require_idle()
  if Path("/run/vamos-trial-boot").exists():
    raise RuntimeError("Wait for the VamOS update to finish before resetting")
  # Stage 1 erases only for a root-owned marker. touch keeps the owner of an existing file,
  # so remove any vamos-owned marker first.
  subprocess.run(["sudo", "-n", "-u", "vamos", "rm", "-f", "--", str(RESET_MARKER)], check=False, timeout=10, capture_output=True)
  subprocess.run(["sudo", "-n", "touch", str(RESET_MARKER)], check=True, timeout=10)
  if RESET_MARKER.is_symlink() or not RESET_MARKER.is_file() or RESET_MARKER.stat().st_uid != 0:
    raise RuntimeError("Cannot write the factory reset marker")
  subprocess.run(["sync"], check=False, timeout=30)
  subprocess.Popen(["sudo", "-n", "reboot"], start_new_session=True)


dispatcher.add_method(factory_reset, method_name="factoryReset")


@dispatcher.add_method(names=either(one_of(None), list_of(one_of(*READABLE_SETTINGS))))
def getSettings(names: list[str] | None = None) -> dict[str, Any]:
  """VamOS settings by name. Without names: all readable settings. Program values use getParams."""
  settings = Settings()
  return {name: settings.get(name, return_default=True) for name in (READABLE_SETTINGS if names is None else dict.fromkeys(names))}


@dispatcher.add_method(settings=dict_of(one_of(*WRITABLE_SETTINGS), _json_value))
def setSettings(settings: dict[str, Any]) -> dict[str, Any]:
  """Write all given settings or none. null removes a setting (back to its default). Returns the new values."""
  from vamos.vamosd.service_hosts import service_host
  if not settings:
    raise ValueError("No settings given")
  if ACCESS_SETTINGS & settings.keys():
    program.require_idle()
  store = Settings()
  normalized: dict[str, Any] = {}
  for key, value in settings.items():
    if value is not None and not isinstance(value, KEYS[key][0]):
      raise ValueError(f"{key} must be a {KEYS[key][0].__name__}")
    normalized[key] = service_host(value, "https") if key == "ApiHost" and value is not None else value
  for key, value in normalized.items():
    if value is None:
      store.remove(key)
    else:
      store.put(key, value)
  if "ApiHost" in normalized:
    relayd.wake()
  return {key: store.get(key, return_default=True) for key in settings}


# Methods that also need the caller identity


def _stack_info(role: str | None = None, *, include_methods: bool = False) -> dict[str, Any] | None:
  installed = stack.installed()
  info = program.info(role) if role is not None else program.info()
  if installed is None and info is None:
    return None
  result: dict[str, Any] = {
    **(installed or {}),
    "name": info["name"] if info else None,
    "version": info["version"] if info else None,
  }
  if include_methods:
    result["methods"] = info["methods"] if info else []
  return result


def get_capabilities(permissions: dict[str, bool]) -> dict[str, Any]:
  """Methods that this peer's permissions allow: vamosd methods in os.methods, stack methods in stack.methods."""
  role = "write" if permissions["write"] else "read"
  return {"permissions": dict(permissions), "os": {"version": os_version(), "methods": agent_methods(permissions)},
          "stack": _stack_info(role, include_methods=True)}


def methods_for(sender: str, transport: str, permissions: dict[str, bool] | None = None) -> dict[str, Any]:
  perms = dict(FULL_PERMISSIONS) if permissions is None else permissions
  return dispatcher | {
    "getCapabilities": lambda: get_capabilities(perms),
    "getTimeChallenge": lambda: clock_challenges.challenge(sender),
    "syncTime": lambda challenge, unixTimeMs: clock_challenges.sync(sender, challenge, unixTimeMs),
    "startCommand": lambda command, cwd=None: agent_tools.commands.start(sender, command, cwd) if isinstance(command, str) and (cwd is None or isinstance(cwd, str)) else (_ for _ in ()).throw(TypeError("invalid param")),
    "pollCommand": lambda sessionId, maxBytes=None: agent_tools.commands.poll(sender, sessionId, maxBytes) if isinstance(sessionId, str) and (maxBytes is None or _int(maxBytes)) else (_ for _ in ()).throw(TypeError("invalid param")),
    "stopCommand": lambda sessionId: agent_tools.commands.stop(sender, sessionId) if isinstance(sessionId, str) else (_ for _ in ()).throw(TypeError("invalid param")),
  }


def agent_methods(permissions: dict[str, bool] | None = None) -> list[str]:
  """vamosd methods that the permissions allow. getCapabilities returns them as os.methods."""
  perms = dict(FULL_PERMISSIONS) if permissions is None else permissions
  return sorted(name for name in methods_for("", "", perms) if perms["write"] or name in READ_METHODS)


def _error(request_id: Any, code: int, message: str) -> dict:
  return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def route(sender: str, transport: str, body: dict) -> dict:
  """Run one JSON-RPC request from an authorized peer. Its permissions decide which methods it may call."""
  method = body.get("method")
  request_id = body.get("id")
  perms = app_permissions(sender)
  if not perms or not perms["read"]:
    return _error(request_id, NOT_AUTHORIZED, "App is not authorized")
  role = "write" if perms["write"] else "read"
  table = methods_for(sender, transport, perms)
  if isinstance(method, str) and method not in table and program.provides(method):
    params = body.get("params") or {}
    if not isinstance(params, dict):
      return _error(request_id, INVALID_PARAMS, "Invalid params")
    try:
      return {"jsonrpc": "2.0", "id": request_id, "result": program.call(sender, role, transport, method, params)}
    except ProgramError as e:
      return {"jsonrpc": "2.0", "id": request_id, "error": error_object(e)}
  if isinstance(method, str) and method not in table:
    return _error(request_id, METHOD_NOT_FOUND, "Method not available: no program provides it")
  if not perms["write"] and method not in READ_METHODS:
    return _error(request_id, NOT_ALLOWED, "This app's permissions do not allow this method")
  return json.loads(handle(body, table))


# Live state


def live_snapshot() -> dict[str, Any]:
  """Stack state keys first; agent keys win. The agent settings are in settings, never in the stack's params."""
  settings = Settings()
  return {
    **program.state(),
    "bootId": boot_id(),
    "ts": time.time(),  # noqa: TID251
    # Apps order snapshots by bootId and sampledAt (monotonic seconds) and drop a snapshot without them.
    "sampledAt": time.monotonic(),
    "deviceName": get_device_name(),
    "os": {"version": os_version()},
    "osUpdate": os_update_state(),
    "settings": {key: settings.get(key, return_default=True) for key in LIVE_SETTINGS},
    "stack": _stack_info(),
    "stackInstall": stack.state()["install"],
    "busy": program.busy(),
  }


__all__ = ["BLOCKING_METHODS", "LIVE_STATE_INTERVAL_S", "live_snapshot", "route"]
