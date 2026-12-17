"""Network and Tailscale methods."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from vamos.vamosd.device_name import device_hostname, get_device_name
from vamos.vamosd.dispatch import _string, dispatcher
from vamos.vamosd.log import log
from vamos.vamosd import relayd
from vamos.vamosd.rpc import boolean, one_of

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
    "ips": status.get("TailscaleIPs") or [],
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
  for _ in range(200):
    if TAILSCALE_SOCKET.exists():
      break
    time.sleep(0.1)
  if not TAILSCALE_SOCKET.exists():
    raise RuntimeError("Tailscale daemon did not start")

  state = getTailscaleState()
  if state["connected"]:
    return None
  if state.get("authUrl"):
    return cast(str, state["authUrl"])

  login = subprocess.Popen(
    [*TAILSCALE_COMMAND, "login", f"--hostname={device_hostname(get_device_name())}", "--accept-dns=false", "--ssh=false"],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.PIPE,
    encoding="utf-8",
  )
  try:
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
      state = getTailscaleState()
      if state["connected"]:
        return None
      if state.get("authUrl"):
        return cast(str, state["authUrl"])
      if login.poll() is not None:
        err = (login.stderr.read() if login.stderr else "").strip()
        if err:
          raise RuntimeError(f"Tailscale login failed: {err}")
        break
      time.sleep(0.3)
  finally:
    if login.poll() is None:
      login.terminate()
      try:
        login.wait(timeout=2)
      except subprocess.TimeoutExpired:
        login.kill()
        login.wait(timeout=2)
    if login.stderr:
      login.stderr.close()

  state = getTailscaleState()
  if state["connected"]:
    return None
  if state.get("authUrl"):
    return cast(str, state["authUrl"])
  raise RuntimeError("Tailscale did not provide a login URL. Check internet access.")


def _interface_has_link(iface: dict[str, Any]) -> bool:
  flags = iface.get("flags", [])
  if "NO-CARRIER" in flags:
    return False
  if "LOWER_UP" in flags:
    return True
  return iface.get("operstate") == "UP"


def _local_ips() -> list[dict[str, str]]:
  try:
    output = subprocess.check_output(["ip", "-j", "addr", "show"], encoding="utf-8")
    interfaces = json.loads(output)
    return [
      {"interface": iface.get("ifname", ""), "address": addr.get("local", "")}
      for iface in interfaces
      if _interface_has_link(iface)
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


def _start_network_operation(action: str, ssid: str, callback: Callable[[], None]) -> None:
  """Start a network change in the background. getNetworkState().operation reports its result."""
  global _network_operation
  with _network_operation_lock:
    if _network_operation["state"] == "running":
      raise RuntimeError(f"Network {_network_operation['action']} is already in progress")
    _network_operation = {"action": action, "ssid": ssid, "state": "running", "error": "", "updatedAt": time.time()}  # noqa: TID251

  def worker() -> None:
    global _network_operation
    # Allow the RPC response to leave over the current Wi-Fi connection before
    # NetworkManager tears it down. Bluetooth callers benefit from the same
    # asynchronous, observable operation state.
    time.sleep(0.5)
    try:
      callback()
      if action == "connect":
        relayd.wake()
      state, error = "succeeded", ""
    except Exception as e:
      log.exception("app.network_operation_failed action=%s ssid=%s", action, ssid)
      state, error = "failed", str(e)
    with _network_operation_lock:
      _network_operation = {"action": action, "ssid": ssid, "state": state, "error": error, "updatedAt": time.time()}  # noqa: TID251

  threading.Thread(target=worker, daemon=True, name=f"network-{action}").start()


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
      "secured": bool(security),
      "saved": ssid in saved,
      "connected": active == "yes",
      "connecting": operation["state"] == "running" and operation["action"] == "connect" and operation["ssid"] == ssid,
      "passwordRequired": bool(security) and ssid not in saved,
    }
    existing = networks_by_ssid.get(ssid)
    if existing is None or (network["connected"], network["strength"]) > (bool(existing["connected"]), int(existing["strength"])):
      networks_by_ssid[ssid] = network
  return sorted(networks_by_ssid.values(), key=lambda n: (not bool(n["connected"]), not bool(n["saved"]), -int(n["strength"]), str(n["ssid"]).lower()))


def _nmcli_wifi_state(networks: list[dict[str, str | int | bool]]) -> dict[str, str | None]:
  output = _nmcli(["-t", "--escape", "yes", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"])
  for line in output.splitlines():
    fields = _nmcli_fields(line)
    # VamOS can expose a separate AP while wlan0 remains the upstream station.
    if len(fields) >= 4 and fields[0] == "wlan0" and fields[1] == "wifi":
      status = "connected" if fields[2].startswith("connected") else "connecting" if fields[2] == "connecting" else "disconnected"
      connection = (fields[3].removeprefix("vamos connection ") or None) if status != "disconnected" else None
      if isinstance(connection, str) and connection.lower() in ("--", "none"):
        connection = None
      if status == "connected":
        connection = next((str(network["ssid"]) for network in networks if network["connected"]), connection)
      return {"ssid": connection, "status": status}
  return {"ssid": None, "status": "disconnected"}


METERED = {"default": "unknown", "metered": "yes", "unmetered": "no"}


def _connection_metered() -> str:
  """The metered setting of the active Wi-Fi connection: "metered", "unmetered", or "default" (NetworkManager decides)."""
  connection = _active_wifi_connection()
  if not connection:
    return "default"
  value = _nmcli(["-t", "--escape", "yes", "-g", "connection.metered", "connection", "show", connection]).strip().lower()
  return {"yes": "metered", "no": "unmetered"}.get(value, "default")


def _network_type(wifi_state: dict, ethernet_interface: str) -> str:
  if wifi_state.get("status") == "connected":
    return "wifi"
  return "ethernet" if ethernet_interface else "none"


_last_network_type = "none"


@dispatcher.add_method(scan=boolean)
def getNetworkState(scan: bool = False) -> dict:
  global _last_network_type
  if scan and not _vamos_wifi(["scan"]):
    _nmcli(["device", "wifi", "rescan", "ifname", "wlan0"])
  local_ips = [ip for ip in _local_ips() if ip["interface"] != "lo"]
  wifi_ip = next((ip["address"] for ip in local_ips if ip["interface"] == "wlan0"), "")
  networks = _nmcli_wifi_networks()
  wifi_state = _nmcli_wifi_state(networks)
  ethernet_interface = _active_ethernet_interface()
  local_ip = wifi_ip or next((ip["address"] for ip in local_ips if ip["interface"] == ethernet_interface), "")
  network_type = _network_type(wifi_state, ethernet_interface)
  if network_type != "none" and _last_network_type == "none":
    relayd.wake()
  _last_network_type = network_type
  return {
    "networkType": network_type,
    "metered": _connection_metered(),
    "wifi": wifi_state,
    "networks": networks,
    "operation": _network_operation_snapshot(),
    "localIp": local_ip,
    "localIps": local_ips,
  }


@dispatcher.add_method(ssid=_string, password=_string, hidden=boolean)
def connectNetwork(ssid: str, password: str = "", hidden: bool = False) -> None:
  _validate_ssid(ssid)
  _validate_wifi_password(password)

  def connect() -> None:
    if not password:
      for profile_ssid, uuid in _wifi_profiles(saved_only=True):
        if profile_ssid == ssid:
          _nmcli(["--wait", "45", "connection", "up", "uuid", uuid, "ifname", "wlan0"])
          return

    _activate_new_wifi_connection(ssid, password, hidden)

  _start_network_operation("connect", ssid, connect)


@dispatcher.add_method(ssid=_string)
def disconnectNetwork(ssid: str = "") -> None:
  active_ssid = str(_nmcli_wifi_state(_nmcli_wifi_networks())["ssid"] or "")
  if ssid and active_ssid != ssid:
    raise ValueError(f"{ssid} is not connected")
  if not active_ssid:
    return

  def disconnect() -> None:
    if not _vamos_wifi(["disconnect"]):
      _nmcli(["device", "disconnect", "wlan0"])

  _start_network_operation("disconnect", active_ssid, disconnect)


@dispatcher.add_method(ssid=_string)
def forgetNetwork(ssid: str) -> None:
  _validate_ssid(ssid)

  def forget() -> None:
    if not _vamos_wifi(["forget", ssid]):
      _delete_wifi_connections(ssid)

  _start_network_operation("forget", ssid, forget)


@dispatcher.add_method(metered=one_of(*METERED))
def setNetworkMetered(metered: str) -> None:
  """Set the metered flag of the active Wi-Fi connection."""
  connection = _active_wifi_connection()
  if not connection:
    raise RuntimeError("No Wi-Fi network is connected")
  _nmcli(["connection", "modify", connection, "connection.metered", METERED[metered]])

