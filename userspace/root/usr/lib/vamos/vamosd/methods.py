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

from vamos.vamosd import network as _network  # noqa: F401  registers the network methods
from vamos.vamosd import keys, relayd, stack
from vamos.vamosd.clock import ClockChallenges
from vamos.vamosd.device_name import DEFAULT_NAME, get_device_name
from vamos.vamosd.dispatch import _json_value, _string, dispatcher
from vamos.vamosd.identity import get_device_identity
from vamos.vamosd.log import log
from vamos.vamosd.program import ProgramError, program
from vamos.vamosd.relayd import CONNECTING_ROLES, ROLES, add_storage_app, app_role, forget_app, load_authorized_apps, pairing_url, set_app_role
from vamos.vamosd.rpc import INVALID_PARAMS, METHOD_NOT_FOUND, NOT_ALLOWED, NOT_AUTHORIZED, dict_of, either, error_object, handle, list_of, one_of, regex
from vamos.vamosd.service_hosts import api_origin
from vamos.vamosd.session import b64
from vamos.vamosd.settings import KEYS, Settings

OS_VERSION_FILE = Path("/VERSION")
OS_UPDATE_STATE_FILE = Path("/data/vamos-update/state.json")
BOOT_ID_FILE = Path("/proc/sys/kernel/random/boot_id")
RESET_MARKER = Path("/data/__system_reset__")
# Version of the Asius Terms of Service that registration accepts. The API and the app use the same value.
SERVICE_TERMS = "2026-12-15"
LIVE_STATE_INTERVAL_S = 0.2
# Settings the app reads with getSettings and the live state. The other keys are internal.
READABLE_SETTINGS = ("ApiHost", "AppTerminalEnabled", "DeviceName", "GithubSshKeys", "GithubUsername", "PhysicalPasswordLogin", "SshEnabled")
# Settings the app may change with setSettings. Other settings have their own methods (setDeviceName, setGithubUsername).
WRITABLE_SETTINGS = {"SshEnabled", "PhysicalPasswordLogin", "ApiHost"}
# Settings that change device access: the busy lock blocks them.
ACCESS_SETTINGS = {"SshEnabled", "PhysicalPasswordLogin", "ApiHost"}
LIVE_SETTINGS = ("SshEnabled", "PhysicalPasswordLogin", "AppTerminalEnabled", "ApiHost")
# vamosd methods for the read role. Every other vamosd method and the terminal need the write role.
READ_METHODS = frozenset({"echo", "getCapabilities", "getSettings", "getNetworkState", "getTimeChallenge", "syncTime"})
# Methods that can take long. Transports run them outside their receive loop.
BLOCKING_METHODS = {"installStack", "getStackBranches", "uninstallStack", "connectNetwork", "configureTailscale", "setGithubUsername", "factoryReset",
                    "getNetworkState"}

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
  return {"name": name}


def _peer(app: dict[str, Any]) -> dict[str, Any]:
  return {"publicKey": app["publicKey"], "label": app.get("label"), "createdAt": app.get("createdAt"), "role": app["role"]}


@dispatcher.add_method
def getAuthorizedPeers() -> dict[str, Any]:
  return {"peers": [_peer(app) for app in load_authorized_apps().values()]}


@dispatcher.add_method(publicKey=_string)
def removeAuthorizedPeer(publicKey: str) -> dict[str, Any]:
  return {"removed": forget_app(publicKey)}


@dispatcher.add_method(publicKey=_string, role=one_of(*ROLES),
                       storagePublicKey=either(one_of(None), _string),
                       label=either(one_of(None), regex(r"[^\x00-\x1f]{1,80}")))
def setAuthorizedPeer(publicKey: str, role: str, storagePublicKey: str | None = None, label: str | None = None) -> dict[str, Any]:
  """Add a storage-only peer (with storagePublicKey and label) or change an existing peer's role."""
  if storagePublicKey is not None or label is not None:
    if role != "storage" or not storagePublicKey or not label:
      raise ValueError("Adding a peer requires role='storage', storagePublicKey, and label")
    return _peer(add_storage_app(publicKey, storagePublicKey, label))
  return _peer(set_app_role(publicKey, role))


@dispatcher.add_method(role=one_of(*ROLES))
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


def get_capabilities(role: str) -> dict[str, Any]:
  """Methods that this app's role may call: vamosd methods in os.methods, stack methods in stack.methods."""
  return {"role": role, "os": {"version": os_version(), "methods": agent_methods(role)}, "stack": _stack_info(role, include_methods=True)}


def methods_for(sender: str, transport: str, role: str = "write") -> dict[str, Any]:
  return dispatcher | {
    "getCapabilities": lambda: get_capabilities(role),
    "getTimeChallenge": lambda: clock_challenges.challenge(sender),
    "syncTime": lambda challenge, unixTimeMs: clock_challenges.sync(sender, challenge, unixTimeMs),
  }


def agent_methods(role: str = "write") -> list[str]:
  """vamosd methods that the role may call. getCapabilities returns them as os.methods."""
  return sorted(name for name in methods_for("", "") if role == "write" or name in READ_METHODS)


_CHECKS: dict[str, dict[str, Any]] = {}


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


__all__ = ["BLOCKING_METHODS", "DEFAULT_NAME", "LIVE_STATE_INTERVAL_S", "live_snapshot", "route", "threading"]
