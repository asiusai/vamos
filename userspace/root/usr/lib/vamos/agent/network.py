"""Network and Tailscale methods."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from vamos.agent.device_name import device_hostname, get_device_name
from vamos.agent.dispatch import _string, dispatcher
from vamos.agent.log import log
from vamos.agent.program import program
from vamos.agent.rpc import boolean, one_of

VAMOS_WIFI_COMMAND = Path("/usr/bin/vamos-wifi")
TAILSCALE_COMMAND = ["sudo", "-n", "/data/tailscale/bin/tailscale"]
TAILSCALE_SOCKET = Path("/var/run/tailscale/tailscaled.sock")
TAILSCALE_ENABLED = Path("/data/tailscale/enabled")
TAILSCALE_SERVICE = Path("/var/service/tailscaled")


@dispatcher.add_method
def getTailscaleState() -> dict[str, Any]:
  if not TAILSCALE_SOCKET.exists():
    return {"running": False, "connected": False, "user": None}
  try:
    raw = subprocess.check_output([*TAILSCALE_COMMAND, "status", "--json"], stderr=subprocess.STDOUT, encoding="utf-8", timeout=5)
    status = json.loads(raw)
  except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
    return {"running": False, "connected": False, "user": None, "error": str(e)}

  connected = status.get("BackendState") == "Running"
  self_state = status.get("Self", {})
  user_id = str(self_state.get("UserID", ""))
  user = status.get("User", {}).get(user_id, {}).get("LoginName") or status.get("CurrentTailnet", {}).get("Name") if connected else None

  return {
    "running": True,
    "connected": connected,
    "user": user,
    "authUrl": status.get("AuthURL") or None,
    "ips": status.get("TailscaleIPs", []),
    "hostname": self_state.get("HostName") or None,
    "dnsName": self_state.get("DNSName") or None,
  }


@dispatcher.add_method(disconnect=boolean)
def configureTailscale(disconnect: bool = False) -> str | None:
  if not TAILSCALE_SERVICE.is_dir():
    raise RuntimeError("Tailscale is not available on this device.")
  if disconnect:
    subprocess.run([*TAILSCALE_COMMAND, "logout"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    subprocess.run(["sudo", "-n", "rm", "-f", str(TAILSCALE_ENABLED)], check=True)
    subprocess.run(["sudo", "-n", "sv", "down", "tailscaled"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["sudo", "-n", "sv", "down", "tailscaled/log"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return None

  subprocess.run(["sudo", "-n", "install", "-d", "-m", "700", str(TAILSCALE_ENABLED.parent)], check=True)
  # The image has no Tailscale binaries: download the pinned, verified release first.
  installed = subprocess.run(["sudo", "-n", "vamos-tailscale", "ensure"], check=False, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, encoding="utf-8", timeout=300)
  if installed.returncode != 0:
    raise RuntimeError(f"Tailscale download failed: {installed.stderr.strip() or installed.returncode}")
  subprocess.run(["sudo", "-n", "touch", str(TAILSCALE_ENABLED)], check=True)
  subprocess.run(["sudo", "-n", "rm", "-f", "/var/service/tailscaled/down"], check=True)
  subprocess.run(["sudo", "-n", "rm", "-f", "/var/service/tailscaled/log/down"], check=True)
  subprocess.run(["sudo", "-n", "sv", "up", "tailscaled/log"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
  subprocess.run(["sudo", "-n", "sv", "up", "tailscaled"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
  for _ in range(50):
    if TAILSCALE_SOCKET.exists():
      break
    time.sleep(0.1)

  state = getTailscaleState()
  if state["connected"]:
    return None
  if state.get("authUrl"):
    return cast(str, state["authUrl"])

  subprocess.run(
    [*TAILSCALE_COMMAND, "login", f"--hostname={device_hostname(get_device_name())}", "--accept-dns=false", "--ssh=false", "--timeout=1s"],
    check=False,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    timeout=3,
  )
  state = getTailscaleState()
  if state.get("authUrl"):
    return cast(str, state["authUrl"])
  raise RuntimeError("Tailscale did not provide a login URL")


def _local_ips() -> list[dict[str, str]]:
  try:
    output = subprocess.check_output(["ip", "-j", "addr", "show"], encoding="utf-8")
    interfaces = json.loads(output)
    return [
      {"interface": iface.get("ifname", ""), "address": addr.get("local", "")}
      for iface in interfaces
      for addr in iface.get("addr_info", [])
      if addr.get("family") == "inet" and addr.get("local")
    ]
  except Exception:
    log.exception("relayd.local_ips.exception")
    return []


def _nmcli(args: list[str], sensitive: bool = False, input_text: str | None = None) -> str:
  try:
    return subprocess.check_output(
      ["sudo", "-n", "nmcli", *args],
      input=input_text,
      stderr=subprocess.STDOUT,
      encoding="utf-8",
    )
  except subprocess.CalledProcessError as e:
    safe_args = args.copy()
    secrets = []
    if sensitive:
      for index in range(1, len(safe_args)):
        if safe_args[index - 1] in ("password", "802-11-wireless-security.psk"):
          secrets.append(safe_args[index])
          safe_args[index] = "<redacted>"
    output = e.output if not sensitive or secrets else ""
    for secret in secrets:
      output = output.replace(secret, "<redacted>")
    raise Exception(f"nmcli failed: {' '.join(safe_args)} {output}".strip()) from e


def _nmcli_fields(line: str) -> list[str]:
  fields = []
  current = []
  escaped = False
  for char in line.rstrip("\n"):
    if escaped:
      current.append(char)
      escaped = False
    elif char == "\\":
      escaped = True
    elif char == ":":
      fields.append("".join(current))
      current = []
    else:
      current.append(char)
  if escaped:
    current.append("\\")
  fields.append("".join(current))
  return fields


def _wifi_profiles(saved_only: bool = False) -> list[tuple[str, str]]:
  """Return (SSID, profile UUID) pairs, most recently connected first."""
  timestamps: dict[str, int] = {}
  for line in _nmcli(["-t", "-f", "UUID,TYPE,TIMESTAMP", "connection", "show"]).splitlines():
    fields = _nmcli_fields(line)
    if len(fields) == 3 and fields[1] == "802-11-wireless":
      timestamp = int(fields[2] or 0)
      # NetworkManager can keep a profile after an unsuccessful first join.
      if timestamp or not saved_only:
        timestamps[fields[0]] = timestamp
  if not timestamps:
    return []

  # A profile can be renamed, and several profiles can refer to the same SSID.
  args = [arg for uuid in timestamps for arg in ("uuid", uuid)]
  details = _nmcli(["-t", "-m", "multiline", "--escape", "yes", "-f", "connection.uuid,802-11-wireless.ssid", "connection", "show", *args])
  profiles = []
  uuid = ""
  for line in details.splitlines():
    match _nmcli_fields(line):
      case ["connection.uuid", value]:
        uuid = value
      case ["802-11-wireless.ssid", ssid] if uuid in timestamps and ssid:
        profiles.append((ssid, uuid))
  return sorted(profiles, key=lambda profile: timestamps[profile[1]], reverse=True)


def _delete_wifi_connections(ssid: str) -> None:
  for profile_ssid, uuid in _wifi_profiles():
    if profile_ssid == ssid:
      _nmcli(["connection", "delete", "uuid", uuid])


def _vamos_wifi(args: list[str], password: str = "") -> bool:
  if not VAMOS_WIFI_COMMAND.is_file():
    return False
  try:
    subprocess.check_output(
      ["sudo", "-n", str(VAMOS_WIFI_COMMAND), *args],
      input=f"{password}\n",
      stderr=subprocess.STDOUT,
      encoding="utf-8",
    )
  except subprocess.CalledProcessError as e:
    raise Exception(e.output.strip() or f"vamos-wifi {' '.join(args)} failed") from e
  return True


def _validate_ssid(ssid: str) -> None:
  if not ssid or len(ssid.encode("utf-8")) > 32 or ssid.startswith("-") or any(c in "\n\r\0" for c in ssid):
    raise ValueError("Invalid Wi-Fi network name")


def _validate_wifi_password(password: str) -> None:
  if any(c in "\n\r\0" for c in password):
    raise ValueError("Wi-Fi passwords cannot contain line breaks")


def _activate_new_wifi_connection(ssid: str, password: str, hidden: bool) -> None:
  _validate_ssid(ssid)
  _validate_wifi_password(password)
  if _vamos_wifi(["connect", ssid, *(["--hidden"] if hidden else [])], password):
    return

  name = f"vamos connection {ssid}"
  _delete_wifi_connections(ssid)

  try:
    # Give NetworkManager only the user intent. It completes the connection
    # from the selected AP's capabilities, including its security mode.
    args = [*(["--ask"] if password else []), "--wait", "45"]
    args += ["device", "wifi", "connect", ssid, "ifname", "wlan0", "name", name]
    if hidden:
      args += ["hidden", "yes"]
    _nmcli(args, sensitive=bool(password), input_text=f"{password}\n" if password else None)
  except Exception as e:
    _delete_wifi_connections(ssid)
    raise Exception(f"Could not connect to {ssid}. Check the password and hotspot settings.") from e


_network_operation_lock = threading.Lock()
_network_operation: dict[str, str | float] = {"action": "", "ssid": "", "state": "idle", "error": "", "updatedAt": 0.0}


def _network_operation_snapshot() -> dict[str, str | float]:
  with _network_operation_lock:
    return _network_operation.copy()


def _start_network_operation(action: str, ssid: str, callback: Callable[[], None]) -> dict[str, int | str]:
  global _network_operation
  with _network_operation_lock:
    if _network_operation["state"] == "running":
      return {"success": 0, "error": f"network {_network_operation['action']} already in progress"}
    _network_operation = {"action": action, "ssid": ssid, "state": "running", "error": "", "updatedAt": time.time()}  # noqa: TID251

  def worker() -> None:
    global _network_operation
    # Allow the RPC response to leave over the current Wi-Fi connection before
    # NetworkManager tears it down. Bluetooth callers benefit from the same
    # asynchronous, observable operation state.
    time.sleep(0.5)
    try:
      callback()
      state, error = "succeeded", ""
    except Exception as e:
      log.exception("app.network_operation_failed action=%s ssid=%s", action, ssid)
      state, error = "failed", str(e)
    with _network_operation_lock:
      _network_operation = {"action": action, "ssid": ssid, "state": state, "error": error, "updatedAt": time.time()}  # noqa: TID251

  threading.Thread(target=worker, daemon=True, name=f"network-{action}").start()
  return {"success": 1}


def _active_wifi_connection() -> str:
  output = _nmcli(["-t", "--escape", "yes", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"])
  for line in output.splitlines():
    fields = _nmcli_fields(line)
    if len(fields) >= 3 and fields[1] == "802-11-wireless" and fields[2] == "wlan0":
      return fields[0]
  return ""


def _active_ethernet_interface() -> str:
  output = _nmcli(["-t", "--escape", "yes", "-f", "DEVICE,TYPE,STATE", "device", "status"])
  for line in output.splitlines():
    fields = _nmcli_fields(line)
    if len(fields) >= 3 and fields[1] == "ethernet" and fields[2].startswith("connected"):
      return fields[0]
  return ""


def _nmcli_wifi_networks() -> list[dict[str, str | int | bool]]:
  saved = {ssid for ssid, _ in _wifi_profiles(saved_only=True)}
  operation = _network_operation_snapshot()
  networks_by_ssid: dict[str, dict[str, str | int | bool]] = {}
  output = _nmcli(["-t", "--escape", "yes", "-f", "ACTIVE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", "wlan0"])
  for line in output.splitlines():
    fields = _nmcli_fields(line)
    if len(fields) < 4:
      continue
    active, ssid, signal, security = fields[0], fields[1], fields[2], ":".join(fields[3:])
    if not ssid:
      continue

    network = {
      "ssid": ssid,
      "strength": int(signal or 0),
      "securityType": 0 if not security else 1,
      "saved": ssid in saved,
      "tethering": False,
      "connected": active == "yes",
      "connecting": operation["state"] == "running" and operation["action"] == "connect" and operation["ssid"] == ssid,
      "passwordRequired": bool(security) and ssid not in saved,
    }
    existing = networks_by_ssid.get(ssid)
    if existing is None or (network["connected"], network["strength"]) > (bool(existing["connected"]), int(existing["strength"])):
      networks_by_ssid[ssid] = network
  return sorted(networks_by_ssid.values(), key=lambda n: (not bool(n["connected"]), not bool(n["saved"]), -int(n["strength"]), str(n["ssid"]).lower()))


def _nmcli_wifi_state(networks: list[dict[str, str | int | bool]]) -> dict[str, str | int | None]:
  output = _nmcli(["-t", "--escape", "yes", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"])
  for line in output.splitlines():
    fields = _nmcli_fields(line)
    # VamOS can expose a separate AP while wlan0 remains the upstream station.
    if len(fields) >= 4 and fields[0] == "wlan0" and fields[1] == "wifi":
      status = 2 if fields[2].startswith("connected") else 1 if fields[2] == "connecting" else 0
      connection = (fields[3].removeprefix("vamos connection ") or None) if status else None
      if isinstance(connection, str) and connection.lower() in ("--", "none"):
        connection = None
      if status == 2:
        connection = next((str(network["ssid"]) for network in networks if network["connected"]), connection)
      return {"ssid": connection, "status": status}
  return {"ssid": None, "status": 0}


def _connection_metered() -> int:
  connection = _active_wifi_connection()
  if not connection:
    return 0
  value = _nmcli(["-t", "--escape", "yes", "-g", "connection.metered", "connection", "show", connection]).strip().lower()
  return {"yes": 1, "no": 2}.get(value, 0)


def _network_capabilities() -> dict[str, bool]:
  return {"hotspot": False, "cellular": False, "localVideo": program.provides("startLocalVideo")}


def _network_type(wifi_state: dict, ethernet_interface: str) -> int:
  # Values of the NetworkType enum that the app knows: none 0, wifi 1, ethernet 6.
  if wifi_state.get("status") == 2:
    return 1
  return 6 if ethernet_interface else 0


@dispatcher.add_method
def getNetworkState() -> dict:
  capabilities = _network_capabilities()
  local_ips = [ip for ip in _local_ips() if ip["interface"] != "lo"]
  wifi_ip = next((ip["address"] for ip in local_ips if ip["interface"] == "wlan0"), "")
  networks = _nmcli_wifi_networks()
  wifi_state = _nmcli_wifi_state(networks)
  ethernet_interface = _active_ethernet_interface()
  local_ip = wifi_ip or next((ip["address"] for ip in local_ips if ip["interface"] == ethernet_interface), "")
  metered = _connection_metered()
  return {
    "capabilities": capabilities,
    "networkType": _network_type(wifi_state, ethernet_interface),
    "networkMetered": metered == 1,
    "wifi": wifi_state,
    "networks": networks,
    "operation": _network_operation_snapshot(),
    "localIp": local_ip,
    "localIps": local_ips,
    "currentNetworkMetered": metered,
    "tetheringActive": False,
    "tetheringSsid": "",
    "tetheringPassword": "",
  }


@dispatcher.add_method
def refreshNetworks() -> dict:
  if not _vamos_wifi(["scan"]):
    _nmcli(["device", "wifi", "rescan", "ifname", "wlan0"])
  return getNetworkState()


@dispatcher.add_method(ssid=_string, password=_string, hidden=boolean)
def connectNetwork(ssid: str, password: str = "", hidden: bool = False) -> dict[str, int | str]:
  try:
    _validate_ssid(ssid)
    _validate_wifi_password(password)
  except ValueError as e:
    return {"success": 0, "error": str(e)}

  def connect() -> None:
    if not password:
      for profile_ssid, uuid in _wifi_profiles(saved_only=True):
        if profile_ssid == ssid:
          _nmcli(["--wait", "45", "connection", "up", "uuid", uuid, "ifname", "wlan0"])
          return

    _activate_new_wifi_connection(ssid, password, hidden)

  return _start_network_operation("connect", ssid, connect)


@dispatcher.add_method(ssid=_string)
def disconnectNetwork(ssid: str = "") -> dict[str, int | str]:
  active_ssid = str(_nmcli_wifi_state(_nmcli_wifi_networks())["ssid"] or "")
  if ssid and active_ssid != ssid:
    return {"success": 0, "error": f"{ssid} is not connected"}
  if not active_ssid:
    return {"success": 1}

  def disconnect() -> None:
    if not _vamos_wifi(["disconnect"]):
      _nmcli(["device", "disconnect", "wlan0"])

  return _start_network_operation("disconnect", active_ssid, disconnect)


@dispatcher.add_method(ssid=_string)
def forgetNetwork(ssid: str) -> dict[str, int | str]:
  try:
    _validate_ssid(ssid)
  except ValueError as e:
    return {"success": 0, "error": str(e)}

  def forget() -> None:
    if not _vamos_wifi(["forget", ssid]):
      _delete_wifi_connections(ssid)

  return _start_network_operation("forget", ssid, forget)


@dispatcher.add_method(enabled=boolean)
def setTethering(enabled: bool) -> dict[str, int | str]:
  return {"success": 0, "error": "Hotspot is not supported on this device"}


@dispatcher.add_method(password=_string)
def setTetheringPassword(password: str) -> dict[str, int | str]:
  return {"success": 0, "error": "Hotspot is not supported on this device"}


@dispatcher.add_method(metered=one_of("default", "metered", "unmetered", 0, 1, 2))
def setCurrentNetworkMetered(metered: int | str) -> dict[str, int]:
  connection = _active_wifi_connection()
  if not connection:
    return {"success": 0}
  value = {"default": "unknown", "metered": "yes", "unmetered": "no", 0: "unknown", 1: "yes", 2: "no"}.get(metered, "unknown")
  _nmcli(["connection", "modify", connection, "connection.metered", value])
  return {"success": 1}

