"""Agent app methods and the router to the program's methods. Both transports (relay and Bluetooth) use route()."""
from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import requests

from vamos.agent import network as _network  # noqa: F401  registers the network methods
from vamos.agent import keys, software
from vamos.agent.clock import ClockChallenges
from vamos.agent.device_name import DEFAULT_NAME, get_device_name
from vamos.agent.dispatch import _json_value, _string, dispatcher
from vamos.agent.identity import get_device_identity
from vamos.agent.log import log
from vamos.agent.program import ProgramError, program
from vamos.agent.relayd import CONNECTING_ROLES, ROLES, add_storage_app, app_role, forget_app, load_authorized_apps, pairing_url, set_app_role
from vamos.agent.rpc import INVALID_PARAMS, METHOD_NOT_FOUND, NOT_ALLOWED, NOT_AUTHORIZED, dict_of, either, error_object, handle, list_of, one_of, regex
from vamos.agent.service_hosts import api_origin
from vamos.agent.session import b64
from vamos.agent.settings import KEYS, Settings

OS_VERSION_FILE = Path("/VERSION")
OS_UPDATE_STATE_FILE = Path("/data/vamos-update/state.json")
OS_UPDATE_MANIFEST = "https://dist.asius.ai/vamos/vamos.json"
BOOT_ID_FILE = Path("/proc/sys/kernel/random/boot_id")
RESET_MARKER = Path("/data/__system_reset__")
# Version of the Asius Terms of Service that registration accepts. The API and the app use the same value.
SERVICE_TERMS = "2026-12-15"
FACTORY_CERTIFICATE = Path("/persist/device-certificate")
LIVE_STATE_INTERVAL_S = 0.2
# Settings the app reads with getSettings and the live state. The other keys are internal.
READABLE_SETTINGS = ("ApiEnabled", "ApiHost", "AppTerminalEnabled", "DeviceName", "GithubSshKeys", "GithubUsername", "PhysicalPasswordLogin", "SshEnabled")
# Settings the app may change with setSettings. Other settings have their own methods (setDeviceName, setGithubUsername, setServiceHosts).
WRITABLE_SETTINGS = {"SshEnabled", "PhysicalPasswordLogin", "ApiEnabled"}
# Settings that change device access: the busy lock blocks them.
ACCESS_SETTINGS = {"SshEnabled", "PhysicalPasswordLogin"}
LIVE_SETTINGS = ("SshEnabled", "PhysicalPasswordLogin", "AppTerminalEnabled", "ApiEnabled", "ApiHost")
# Agent methods for the read role. Every other agent method and the terminal need the write role.
READ_METHODS = frozenset({"echo", "getCapabilities", "getSoftware", "getDeviceName", "getSettings", "getNetworkState", "getTimeChallenge", "syncTime"})
# Methods that can take long. Transports run them outside their receive loop.
BLOCKING_METHODS = {"installSoftware", "checkOsUpdate", "getSoftwareBranches", "uninstallSoftware", "connectNetwork", "configureTailscale", "setGithubUsername", "factoryReset",
                    "installOsUpdate", "refreshNetworks"}

clock_challenges = ClockChallenges()


def os_version() -> str:
  try:
    return OS_VERSION_FILE.read_text().strip()
  except OSError:
    return ""


def boot_id() -> str:
  try:
    return BOOT_ID_FILE.read_text().strip()
  except OSError:
    return ""


def os_update_state() -> dict[str, Any] | None:
  """The vamos-update install state: {state, phase, progress, version, error}, or None before the first install."""
  try:
    value = json.loads(OS_UPDATE_STATE_FILE.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  if not isinstance(value, dict) or not isinstance(value.get("state"), str):
    return None
  progress = value.get("progress")
  return {
    "state": value["state"],
    "phase": str(value["phase"]) if isinstance(value.get("phase"), str) else None,
    "progress": progress if isinstance(progress, (int, float)) and not isinstance(progress, bool) else None,
    "version": str(value["version"]) if isinstance(value.get("version"), str) else None,
    "error": str(value["error"])[-4096:] if value.get("error") else None,
  }


# Agent methods

dispatcher.add_method(lambda s: s, method_name="echo", s=_json_value)


@dispatcher.add_method
def getSoftware() -> dict[str, Any]:
  return software.state()


@dispatcher.add_method(url=_string, branch=either(one_of(None), _string))
def installSoftware(url: str, branch: str | None = None) -> dict[str, Any]:
  return software.install(url, branch)


@dispatcher.add_method(url=_string)
def getSoftwareBranches(url: str) -> dict[str, Any]:
  return software.branches(url)


@dispatcher.add_method
def uninstallSoftware() -> dict[str, Any]:
  return software.uninstall()


@dispatcher.add_method
def getDeviceName() -> str:
  return get_device_name()


@dispatcher.add_method(name=_string)
def setDeviceName(name: str) -> dict[str, str]:
  name = name.strip()
  if not name or len(name) > 40 or not name.isprintable():
    raise ValueError("device name must be 1-40 printable characters")
  Settings().put("DeviceName", name)
  from vamos.agent.device_name import sync_device_hostname
  try:
    sync_device_hostname(name)
  except Exception:
    log.exception("agent.hostname_failed")
  return {"name": name}


def _peer(app: dict[str, Any]) -> dict[str, Any]:
  return {"publicKey": app["publicKey"], "label": app.get("label"), "createdAt": app.get("createdAt"), "role": app["role"]}


@dispatcher.add_method
def getAuthorizedPeers() -> dict[str, Any]:
  return {"peers": [_peer(app) for app in load_authorized_apps().values()]}


@dispatcher.add_method(publicKey=_string)
def removeAuthorizedPeer(publicKey: str) -> dict[str, Any]:
  return {"removed": forget_app(publicKey)}


@dispatcher.add_method(publicKey=_string, role=one_of(*ROLES))
def setPeerRole(publicKey: str, role: str) -> dict[str, Any]:
  return _peer(set_app_role(publicKey, role))


@dispatcher.add_method(publicKey=_string, storagePublicKey=_string, label=regex(r"[^\x00-\x1f]{1,80}"))
def addStoragePeer(publicKey: str, storagePublicKey: str, label: str) -> dict[str, Any]:
  """Recording access only, for a key that never connects (for example "Share with Asius")."""
  return _peer(add_storage_app(publicKey, storagePublicKey, label))


@dispatcher.add_method(role=one_of(*sorted(CONNECTING_ROLES)))
def getPairingUrl(role: str) -> str:
  program.require_idle()
  return pairing_url(get_device_identity(), role)


@dispatcher.add_method(username=regex(r'\s*(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?)?\s*'))
def setGithubUsername(username: str) -> dict[str, str | None]:
  program.require_idle()
  params = Settings()
  username = username.strip()
  if not username:
    params.remove("GithubUsername")
    params.remove("GithubSshKeys")
    return {"username": None}
  response = requests.get(f"https://github.com/{username}.keys", timeout=15)
  response.raise_for_status()
  keys = response.text.strip()
  if not keys:
    raise ValueError(f"No SSH keys found for user '{username}'")
  program.require_idle()
  params.put("GithubUsername", username)
  params.put("GithubSshKeys", keys)
  return {"username": username}


@dispatcher.add_method(terms=_string)
def getServiceRegistration(terms: str) -> dict[str, str]:
  """The signed registration request of this device: the app sends `body` with `authorization` to the API.
  The body names the Asius terms and carries the factory certificate."""
  if terms != SERVICE_TERMS:
    raise ValueError("Service terms changed. Update the app and the device.")
  registration: dict[str, str] = {"terms": terms}
  try:
    # The factory signature of this device key (vamos-identity). Devices without one register without it.
    certificate = FACTORY_CERTIFICATE.read_text().strip()
    if certificate:
      registration["factoryCertificate"] = certificate
  except OSError:
    pass
  body = json.dumps(registration, separators=(",", ":"))
  path = f"/v1/devices/{get_device_identity()}/registration"
  digest = b64(hashlib.sha256(body.encode()).digest())
  return {"authorization": keys.authorization(api_origin(), "POST", path, digest), "body": body}


@dispatcher.add_method
def checkOsUpdate() -> dict[str, Any]:
  """Read the signed release manifest. available is None when the device runs the released version."""
  from vamos.update import load_manifest
  current = os_version()
  manifest = load_manifest(OS_UPDATE_MANIFEST)
  return {"current": current, "available": {"version": manifest.version} if manifest.version != current else None, "state": os_update_state()}


@dispatcher.add_method
def installOsUpdate() -> None:
  program.require_idle()
  subprocess.Popen(["sudo", "-n", "vamos-update", "install", OS_UPDATE_MANIFEST, "--reboot"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   start_new_session=True)


def factory_reset() -> None:
  program.require_idle()
  if Path("/run/vamos-trial-boot").exists():
    raise RuntimeError("Wait for the VamOS update to finish before resetting")
  subprocess.run(["sudo", "-n", "touch", str(RESET_MARKER)], check=True, timeout=10)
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
  if not settings:
    raise ValueError("No settings given")
  if ACCESS_SETTINGS & settings.keys():
    program.require_idle()
  store = Settings()
  for key, value in settings.items():
    if value is not None and not isinstance(value, KEYS[key][0]):
      raise ValueError(f"{key} must be a {KEYS[key][0].__name__}")
  for key, value in settings.items():
    if value is None:
      store.remove(key)
    else:
      store.put(key, value)
  return {key: store.get(key, return_default=True) for key in settings}


# Methods that also need the caller identity


def set_service_hosts(sender: str, transport: str, api: str, storage: str) -> dict[str, Any]:
  """The agent owns ApiHost and ApiEnabled. The program receives the storage host (if it provides setServiceHosts)."""
  from vamos.agent.service_hosts import service_host
  program.require_idle()
  api_host = service_host(api, "https")
  settings = Settings()
  settings.put("ApiEnabled", False)
  settings.put("ApiHost", api_host)
  settings.put("ApiEnabled", bool(api_host))
  result = program.call(sender, "write", transport, "setServiceHosts", {"storage": storage}) if program.provides("setServiceHosts") else None
  return {"api": api_host, "storage": result.get("storage") if isinstance(result, dict) else None}


def get_capabilities(role: str) -> dict[str, Any]:
  """Methods that this app's role may call: agent methods in os.methods, program methods in program.methods."""
  return {"role": role, "os": {"version": os_version(), "methods": agent_methods(role)}, "program": program.info(role), "software": software.installed()}


def methods_for(sender: str, transport: str, role: str = "write") -> dict[str, Any]:
  return dispatcher | {
    "getCapabilities": lambda: get_capabilities(role),
    "setServiceHosts": lambda api, storage: set_service_hosts(sender, transport, api, storage),
    "getTimeChallenge": lambda: clock_challenges.challenge(sender),
    "syncTime": lambda challenge, unixTimeMs: clock_challenges.sync(sender, challenge, unixTimeMs),
  }


def agent_methods(role: str = "write") -> list[str]:
  """Agent methods that the role may call. getCapabilities returns them as os.methods."""
  return sorted(name for name in methods_for("", "") if role == "write" or name in READ_METHODS)


_CHECKS = {"setServiceHosts": {"api": _string, "storage": _string}}


def _error(request_id: Any, code: int, message: str) -> dict:
  return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def route(sender: str, transport: str, body: dict) -> dict:
  """Run one JSON-RPC request from an authorized app. The app's role decides which methods it may call. Return the JSON-RPC reply."""
  method = body.get("method")
  request_id = body.get("id")
  role = app_role(sender)
  if role not in CONNECTING_ROLES:
    return _error(request_id, NOT_AUTHORIZED, "App is not authorized")
  table = methods_for(sender, transport, role)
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
  if role != "write" and method not in READ_METHODS:
    return _error(request_id, NOT_ALLOWED, "This app's role does not allow this method")
  checks = _CHECKS.get(method or "")
  if checks:
    params = body.get("params") or {}
    if not isinstance(params, dict) or any(key not in checks or not checks[key](value) for key, value in params.items()):
      return _error(request_id, INVALID_PARAMS, "Invalid params")
  return json.loads(handle(body, table))


# Live state


def live_snapshot() -> dict[str, Any]:
  """Program state keys first; agent keys win. The agent settings are in settings, never in the program's params."""
  settings = Settings()
  info = program.info()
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
    "software": software.installed(),
    "softwareInstall": software.state()["install"],
    "program": {"name": info["name"], "version": info["version"]} if info else None,
    "busy": program.busy(),
  }


__all__ = ["BLOCKING_METHODS", "DEFAULT_NAME", "LIVE_STATE_INTERVAL_S", "live_snapshot", "route", "threading"]
