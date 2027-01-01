from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from vamos.vamosd.live_state import LiveStateEncoder
from typing import Annotated, Any

from dbus_fast import BusType, DBusError, Message, MessageType, PropertyAccess, Variant
from dbus_fast.annotations import DBusBool, DBusBytes, DBusDict, DBusObjectPath, DBusSignature, DBusStr, DBusUInt32
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_method, dbus_property

from vamos.vamosd.log import log
from vamos.vamosd import methods
from vamos.vamosd.bluez_startup import wait_for_owned_adapter
from vamos.vamosd.device_name import get_device_name
from vamos.vamosd.program import BusyError, program
from vamos.vamosd.identity import get_device_identity, is_identity, get_device_private_key
from vamos.vamosd.session import SecureSession, wrap_peer, unwrap_peer
from vamos.vamosd.bluetooth_wire import BLUETOOTH_PROTOCOL, MAX_BYTES, encode_message, decode_message
from vamos.vamosd.device_type import device_type
from vamos.vamosd.pairing_confirmation import Confirmation
from vamos.vamosd.terminal import TerminalManager
from vamos.vamosd.pairing_mode import disable_pairing_mode, enable_pairing_mode, pairing_mode_active
from vamos.vamosd.relayd import FULL_PERMISSIONS, app_permissions, authorize_app, connecting_apps
from vamos.vamosd.rpc import NOT_AUTHORIZED, PAIRING_MODE_OFF, PAIRING_NOT_CONFIRMED, RpcError, error_object

BLUEZ_SERVICE = "org.bluez"
DBUS_PROPERTIES = "org.freedesktop.DBus.Properties"
DBUS_OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"
GATT_MANAGER = "org.bluez.GattManager1"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHARACTERISTIC = "org.bluez.GattCharacteristic1"
ADVERTISING_MANAGER = "org.bluez.LEAdvertisingManager1"
ADVERTISEMENT = "org.bluez.LEAdvertisement1"
ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
AGENT_MANAGER = "org.bluez.AgentManager1"
AGENT = "org.bluez.Agent1"

APPLICATION_PATH = "/ai/asius/ble"
SERVICE_PATH = f"{APPLICATION_PATH}/service0"
RX_PATH = f"{SERVICE_PATH}/rx"
TX_PATH = f"{SERVICE_PATH}/tx"
STATUS_PATH = f"{SERVICE_PATH}/status"
ADVERTISEMENT_PATH = "/ai/asius/advertisement0"
AGENT_PATH = "/ai/asius/agent0"

ACTIVE_PEER_SECONDS = 45.
TERMINAL_OUTPUT_QUEUE_SIZE = 64
NOTIFICATION_FRAME_DELAY_SECONDS = 0.004
STARTUP_RETRY_SECONDS = 0.2
REGISTER_RETRY_SECONDS = 3.
NETWORK_ONLY_METHODS = {"startStream"}


def _bluetooth_blocked(body: dict[str, Any]) -> bool:
  if body.get("method") not in NETWORK_ONLY_METHODS:
    return False
  # Local hotspot streams carry a lease and signal over Bluetooth.
  params = body.get("params")
  return not (body.get("method") == "startStream" and isinstance(params, dict) and isinstance(params.get("lease"), str) and bool(params["lease"]))

BLE_SERVICE_UUID = "84a48ccf-5c26-56f7-91b8-5c39abd40cb9"
BLE_PAIRING_UUID = "49898f6f-f19b-51a5-bbf6-9e41be3161a9"
BLE_RX_UUID = "756e901e-4d8e-53ca-a196-41927498a27d"
BLE_TX_UUID = "6871393b-21dc-5830-b5b1-0debe5fd29c8"
BLE_STATUS_UUID = "0673914b-aee6-53b5-bb41-53674b7f9510"
FRAME_START = 1
FRAME_END = 2
FRAME_HEADER = struct.Struct(">BBHH")
INITIAL_FRAME_BYTES = 20
MAX_FRAME_BYTES = 180
ASSEMBLY_TIMEOUT_SECONDS = 10.

active_engine: BlePeerEngine | None = None

DBusStrList = Annotated[list[str], DBusSignature("as")]
DBusUInt16 = Annotated[int, DBusSignature("q")]


class FrameError(ValueError):
  pass


def encode_frames(payload: bytes, frame_bytes: int) -> list[bytes]:
  message_id = secrets.randbelow(2**16)
  chunk_bytes = frame_bytes - FRAME_HEADER.size
  chunks = [payload[offset:offset + chunk_bytes] for offset in range(0, len(payload), chunk_bytes)] or [b""]

  frames = []
  for sequence, chunk in enumerate(chunks):
    flags = (FRAME_START if sequence == 0 else 0) | (FRAME_END if sequence == len(chunks) - 1 else 0)
    frames.append(FRAME_HEADER.pack(BLUETOOTH_PROTOCOL, flags, message_id, sequence) + chunk)
  return frames


@dataclass
class PartialMessage:
  message_id: int
  next_sequence: int
  payload: bytearray
  updated_at: float


class FrameAssembler:
  """Reassembles messages per connection. The app may interleave the frames of concurrent messages."""
  MAX_PARTIAL_PER_PEER = 8

  def __init__(self):
    self.partial: dict[tuple[str, int], PartialMessage] = {}

  def feed(self, peer: str, frame: bytes) -> bytes | None:
    now = time.monotonic()
    self.partial = {key: value for key, value in self.partial.items() if now - value.updated_at <= ASSEMBLY_TIMEOUT_SECONDS}

    if len(frame) < FRAME_HEADER.size:
      raise FrameError("frame is shorter than its header")

    version, flags, message_id, sequence = FRAME_HEADER.unpack_from(frame)
    if version != BLUETOOTH_PROTOCOL:
      raise FrameError("unsupported frame version")
    if flags & ~(FRAME_START | FRAME_END):
      raise FrameError("unsupported frame flags")

    key = (peer, message_id)
    if flags & FRAME_START:
      if sequence != 0:
        raise FrameError("first frame sequence must be zero")
      if key not in self.partial and sum(1 for p, _ in self.partial if p == peer) >= self.MAX_PARTIAL_PER_PEER:
        raise FrameError("too many messages in assembly")
      partial = self.partial[key] = PartialMessage(message_id, 0, bytearray(), now)
    elif (partial := self.partial.get(key)) is None:
      raise FrameError("continuation frame has no start")

    if partial.next_sequence != sequence:
      self.partial.pop(key, None)
      raise FrameError("frame sequence is not contiguous")

    partial.payload.extend(frame[FRAME_HEADER.size:])
    partial.next_sequence += 1
    partial.updated_at = now
    if len(partial.payload) > MAX_BYTES:
      self.partial.pop(key, None)
      raise FrameError("message is too large")

    if not flags & FRAME_END:
      return None

    self.partial.pop(key, None)
    return bytes(partial.payload)

  def forget(self, peer: str) -> None:
    self.partial = {key: value for key, value in self.partial.items() if key[0] != peer}


def variant_value(value: Any) -> Any:
  return value.value if isinstance(value, Variant) else value


class GattService(ServiceInterface):
  def __init__(self):
    super().__init__(GATT_SERVICE)

  @dbus_property(access=PropertyAccess.READ)
  def UUID(self) -> DBusStr:
    return BLE_SERVICE_UUID

  @dbus_property(access=PropertyAccess.READ)
  def Primary(self) -> DBusBool:
    return True

  @dbus_property(access=PropertyAccess.READWRITE)
  def Handle(self) -> DBusUInt16:
    # Keep bonded phones' GATT caches valid across process restarts. BlueZ's
    # automatic allocation advances the service range after each registration.
    return 0x0100

  @Handle.setter
  def Handle(self, value: DBusUInt16):
    if value != 0x0100:
      raise DBusError("org.bluez.Error.InvalidArguments", "Asius service handle is fixed")


class GattCharacteristic(ServiceInterface):
  def __init__(self, uuid: str, flags: list[str]):
    super().__init__(GATT_CHARACTERISTIC)
    self.uuid = uuid
    self.flags = flags

  @dbus_property(access=PropertyAccess.READ)
  def UUID(self) -> DBusStr:
    return self.uuid

  @dbus_property(access=PropertyAccess.READ)
  def Service(self) -> DBusObjectPath:
    return SERVICE_PATH

  @dbus_property(access=PropertyAccess.READ)
  def Flags(self) -> DBusStrList:
    return self.flags


class StatusCharacteristic(GattCharacteristic):
  def __init__(self, public_key: str | None):
    # Public discovery information only. Commands still require encrypted GATT
    # and an authorized, authenticated app envelope.
    super().__init__(BLE_STATUS_UUID, ["read"])
    self.public_key = public_key

  @dbus_method()
  def ReadValue(self, options: DBusDict) -> DBusBytes:
    value = json.dumps({"v": BLUETOOTH_PROTOCOL, "publicKey": self.public_key, "pairingMode": pairing_mode_active()}, separators=(",", ":")).encode()
    offset = int(variant_value(options.get("offset", Variant("q", 0))))
    if offset > len(value):
      raise DBusError("org.bluez.Error.InvalidOffset", "invalid status offset")
    return value[offset:]


class RxCharacteristic(GattCharacteristic):
  def __init__(self, on_frame: Callable[[str, bytes], None]):
    super().__init__(BLE_RX_UUID, ["read", "write", "write-without-response", "secure-read", "secure-write"])
    self.on_frame = on_frame

  @dbus_method()
  def ReadValue(self, options: DBusDict) -> DBusBytes:
    # Complete authenticated bonding before the client subscribes. BlueZ can
    # lose a subscription made before the peer's private address is resolved.
    offset = int(variant_value(options.get("offset", Variant("q", 0))))
    if offset > 1:
      raise DBusError("org.bluez.Error.InvalidOffset", "invalid security status offset")
    return bytes([BLUETOOTH_PROTOCOL])[offset:]

  @dbus_method()
  def WriteValue(self, value: DBusBytes, options: DBusDict):
    device = str(variant_value(options.get("device", Variant("o", "/unknown"))))
    self.on_frame(device, bytes(value))


class TxCharacteristic(GattCharacteristic):
  def __init__(self):
    super().__init__(BLE_TX_UUID, ["notify", "secure-read"])
    self.notifying = False
    self.value = b""
    self.send_lock = asyncio.Lock()
    self.on_start: Callable[[], None] | None = None
    self.on_stop: Callable[[], None] | None = None

  @dbus_property(access=PropertyAccess.READ)
  def Value(self) -> DBusBytes:
    return self.value

  @dbus_property(access=PropertyAccess.READ)
  def Notifying(self) -> DBusBool:
    return self.notifying

  @dbus_method()
  def StartNotify(self):
    if not self.notifying:
      self.notifying = True
      self.emit_properties_changed({"Notifying": True})
      if self.on_start is not None:
        self.on_start()

  @dbus_method()
  def StopNotify(self):
    if self.notifying:
      self.notifying = False
      self.emit_properties_changed({"Notifying": False})
      if self.on_stop is not None:
        self.on_stop()

  async def send_text(self, text: str, initial: bool = False) -> bool:
    if not self.notifying:
      return False

    frame_bytes = INITIAL_FRAME_BYTES if initial else MAX_FRAME_BYTES
    async with self.send_lock:
      for frame in encode_frames(encode_message(text), frame_bytes=frame_bytes):
        if not self.notifying:
          return False
        self.value = frame
        self.emit_properties_changed({"Value": self.value})
        await asyncio.sleep(NOTIFICATION_FRAME_DELAY_SECONDS)
    return True


class Advertisement(ServiceInterface):
  def __init__(self):
    super().__init__(ADVERTISEMENT)

  @dbus_property(access=PropertyAccess.READ)
  def Type(self) -> DBusStr:
    return "peripheral"

  @dbus_property(access=PropertyAccess.READ)
  def ServiceUUIDs(self) -> DBusStrList:
    # One advertised UUID fits legacy advertising. Saved clients connect directly
    # to the unchanged GATT service; new-device pickers use only the pairing UUID.
    return [BLE_PAIRING_UUID if pairing_mode_active() else BLE_SERVICE_UUID]

  @dbus_property(access=PropertyAccess.READ)
  def LocalName(self) -> DBusStr:
    return get_device_name() if pairing_mode_active() else ""

  @dbus_property(access=PropertyAccess.READ)
  def Discoverable(self) -> DBusBool:
    return pairing_mode_active()

  @dbus_property(access=PropertyAccess.READ)
  def MinInterval(self) -> DBusUInt32:
    return 100

  @dbus_property(access=PropertyAccess.READ)
  def MaxInterval(self) -> DBusUInt32:
    return 150

  @dbus_method()
  def Release(self):
    log.warning("asius.bluetooth.advertisement_released")


class PairingAgent(ServiceInterface):
  def __init__(self, confirmation: Confirmation):
    super().__init__(AGENT)
    self.confirmation = confirmation

  @dbus_method()
  def Release(self):
    self.confirmation.cancel()

  @dbus_method()
  async def RequestConfirmation(self, device: DBusObjectPath, passkey: DBusUInt32):
    if not pairing_mode_active():
      raise DBusError("org.bluez.Error.Rejected", "physical pairing mode is not active")
    try:
      await self.confirmation.request(device, passkey)
    except (PermissionError, TimeoutError):
      raise DBusError("org.bluez.Error.Rejected", "Physical confirmation was canceled or expired") from None

  @dbus_method()
  def RequestAuthorization(self, device: DBusObjectPath):
    raise DBusError("org.bluez.Error.Rejected", "Numeric Comparison is required")

  @dbus_method()
  def AuthorizeService(self, device: DBusObjectPath, uuid: DBusStr):
    if uuid.lower() != BLE_SERVICE_UUID.lower():
      raise DBusError("org.bluez.Error.Rejected", "service is not authorized")

  @dbus_method()
  def Cancel(self):
    self.confirmation.cancel()


class BlePeerEngine:
  def __init__(self, tx: TxCharacteristic):
    self.tx = tx
    self.tx.on_start = self._wake_live_state
    self.tx.on_stop = self.clear_active_peers
    self._live_wake = asyncio.Event()
    self.assembler = FrameAssembler()
    self.incoming: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue(maxsize=64)
    self.sessions: dict[str, SecureSession] = {}
    self.peer_devices: dict[str, str] = {}
    self.pairing_confirmation: Confirmation | None = None
    self.active_peers: dict[str, float] = {}
    self.rpc_active = 0
    self.dongle_id = get_device_identity()
    self.loop: asyncio.AbstractEventLoop | None = None
    self.terminal_output: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=TERMINAL_OUTPUT_QUEUE_SIZE)
    self.terminal_manager = TerminalManager(self.queue_terminal_output)

  def queue_terminal_output(self, peer: str, body: dict[str, Any]) -> None:
    if self.loop is None:
      return

    def enqueue() -> None:
      try:
        self.terminal_output.put_nowait((peer, body))
      except asyncio.QueueFull:
        log.event("asius.bluetooth.terminal_output_full", peer=peer, error=True)

    self.loop.call_soon_threadsafe(enqueue)

  def post(self, peer: str, body: dict[str, Any]) -> bool:
    """Send from another thread (program messages). Return False when the app is not connected over Bluetooth."""
    if self.loop is None or peer not in self.peer_devices:
      return False
    asyncio.run_coroutine_threadsafe(self.send_body(peer, body), self.loop)
    return True

  def receive_frame(self, device: str, frame: bytes) -> None:
    try:
      payload = self.assembler.feed(device, frame)
      if payload is not None:
        self.incoming.put_nowait((device, payload))
    except (FrameError, asyncio.QueueFull) as error:
      log.event("asius.bluetooth.invalid_frame", device=device, error=str(error))

  def _wake_live_state(self) -> None:
    self._live_wake.set()

  def clear_active_peers(self) -> None:
    self.active_peers.clear()
    self.sessions.clear()
    self.peer_devices.clear()
    self.terminal_manager.close_all()

  def disconnect(self, device: str) -> None:
    self.sessions.pop(device, None)
    self.assembler.forget(device)
    for peer, path in list(self.peer_devices.items()):
      if path == device:
        self.peer_devices.pop(peer, None)
        self.active_peers.pop(peer, None)
        self.terminal_manager.close_peer(peer)
    if self.pairing_confirmation:
      self.pairing_confirmation.cancel_pending(device)

  async def send_body(self, recipient: str, body: dict[str, Any], expected_sid: str | None = None, *, allow_unauthorized: bool = False) -> bool:
    session = self.sessions.get(self.peer_devices.get(recipient, ''))
    if session is None or not session.ready(recipient):
      return False
    if expected_sid is not None and session.session_id(recipient) != expected_sid:
      return False
    if not allow_unauthorized and recipient not in connecting_apps():
      return False
    return await self.tx.send_text(wrap_peer(session.encrypt(recipient, json.dumps(body), expected_sid=expected_sid)))

  async def send_error(self, recipient: str, error: Exception, request_id: Any = None) -> None:
    await self.send_body(recipient, {"type": "ble-error", "id": request_id, "error": error_object(error)}, allow_unauthorized=True)

  async def handle_hello(self) -> None:
    response = {
      "type": "hello",
      "v": BLUETOOTH_PROTOCOL,
      "publicKey": self.dongle_id,
      "deviceType": device_type(),
      "name": get_device_name(),
      "maxFrameBytes": MAX_FRAME_BYTES,
    }
    await self.tx.send_text(json.dumps(response, separators=(",", ":")), initial=True)

  def complete_confirmed_rebond(self, device: str) -> None:
    if self.pairing_confirmation and self.pairing_confirmation.consume(device):
      disable_pairing_mode(completed=True)

  async def handle_pair_request(self, sender: str, body: dict[str, Any], device: str, authorized: bool) -> None:
    request_id = body.get("id")
    if body.get("publicKey") != sender:
      raise ValueError("pair request sender mismatch")
    if not isinstance(request_id, str):
      raise ValueError("pair request ID is missing")
    label = body.get("label") if isinstance(body.get("label"), str) else None

    if not is_identity(sender):
      raise ValueError("invalid app public key")
    if not request_id or len(request_id) > 64:
      raise ValueError("invalid pairing request ID")
    if label is not None and len(label) > 80:
      raise ValueError("pairing label is too long")

    if authorized:
      # A repeat setup request proves possession of an existing app key. Keep
      # its saved permissions and recording key, even when Android reused a bond.
      self.complete_confirmed_rebond(device)
    else:
      if not pairing_mode_active():
        raise RpcError(PAIRING_MODE_OFF, "Pairing mode is not active")
      if self.pairing_confirmation is None or not self.pairing_confirmation.consume(device):
        log.event("asius.bluetooth.pairing_missing_comparison")
        confirm = "Match the six digits, then hold the device button for three seconds."
        raise RpcError(PAIRING_NOT_CONFIRMED, "Bluetooth is connected, but this app needs a new pairing. " +
                       "Forget this device in your phone's Bluetooth settings and pair again in Asius. " + confirm)
      try:
        storage_public_key = body.get("storagePublicKey")
        if not isinstance(storage_public_key, str):
          raise ValueError("Invalid recording public key")
        authorize_app(sender, storage_public_key, FULL_PERMISSIONS, label)
      except Exception:
        self.pairing_confirmation.failed(device)
        raise
      disable_pairing_mode(completed=True)
      log.event("asius.bluetooth.paired", sender=sender, request_id=request_id)
    self.active_peers[sender] = time.monotonic()
    self._live_wake.set()
    await self.send_body(sender, {
      "type": "pair-response",
      "publicKey": self.dongle_id,
      "deviceType": device_type(),
      "name": get_device_name(),
      "permissions": app_permissions(sender),
    })

  async def handle_rpc(self, sender: str, body: dict[str, Any]) -> None:
    session = self.sessions.get(self.peer_devices.get(sender, ''))
    sid = session.session_id(sender) if session else None
    if sid is None:
      return

    async def respond(response):
      await self.send_body(sender, response, expected_sid=sid)

    if _bluetooth_blocked(body):
      await respond({"jsonrpc": "2.0", "id": body.get("id"),
                                    "error": {"code": -32000, "message": "Live video requires a network connection"}})
      return
    # Program methods can wait for each other (for example search results in chunks). Limit only the agent's own methods.
    limited = not program.provides(str(body.get("method")))
    if limited and self.rpc_active >= 4:
      await respond({"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32000, "message": "Too many requests. Try again."}})
      return
    self.rpc_active += limited
    try:
      response = await asyncio.to_thread(methods.route, sender, "bluetooth", body)
    finally:
      self.rpc_active -= limited
    await respond(response)

  async def handle_encrypted(self, payload: bytes, device: str) -> None:
    if device not in self.sessions:
      if len(self.sessions) >= 8:
        raise ValueError('Too many Bluetooth connections')
      self.sessions[device] = SecureSession(get_device_private_key(), 'bluetooth')
    session = self.sessions[device]
    result = session.receive(unwrap_peer(payload.decode(), self.dongle_id))
    sender = result['peer']
    if 'reply' in result:
      await self.tx.send_text(wrap_peer(result['reply']))
    if 'text' not in result:
      return
    self.peer_devices[sender] = device
    body = {}
    try:
      body = json.loads(result['text'])
      if not isinstance(body, dict):
        body = {}
        raise ValueError('Invalid session body')
      await self.handle_authenticated(sender, body, device)
    except Exception as error:
      if body.get('jsonrpc') == '2.0':
        await self.send_body(sender, {'jsonrpc': '2.0', 'id': body.get('id'), 'error': error_object(error)}, allow_unauthorized=True)
      else:
        await self.send_error(sender, error, body.get('id'))
    finally:
      if sender not in connecting_apps():
        session.forget(sender)
        self.peer_devices.pop(sender, None)
        self.terminal_manager.close_peer(sender)

  async def handle_authenticated(self, sender: str, body: dict[str, Any], device: str) -> None:
    perms = app_permissions(sender)
    authorized = bool(perms and perms["read"])
    if body.get('type') == 'ble-pair-request':
      # Bluetooth pairing grants full permissions. A read-only app pairs again with the button to get write.
      await self.handle_pair_request(sender, body, device, bool(perms and perms["write"]))
      return
    if not authorized:
      raise RpcError(NOT_AUTHORIZED, 'App is not authorized')

    self.active_peers[sender] = time.monotonic()
    self._live_wake.set()
    message_type = body.get("type")
    if message_type == "ble-session":
      self.complete_confirmed_rebond(device)
      await self.send_body(sender, {"type": "ble-session", "ready": True, "id": body.get("id")})
    elif message_type == "ble-ping":
      await self.send_body(sender, {"type": "ble-pong", "id": body.get("id")})
    elif body.get("method"):
      await self.handle_rpc(sender, body)
    elif message_type == "event":
      if body.get("name") == "terminal":
        # The terminal is a root-capable shell: write permission only.
        if perms and perms["write"]:
          self.terminal_manager.handle(sender, body.get("payload"), identity=sender)
      else:
        log.event("asius.bluetooth.event", sender=sender, name=body.get("name"), payload=body.get("payload"))

  async def _queue_get_or_stop(self, q: asyncio.Queue, stop: asyncio.Event):
    get_task = asyncio.create_task(q.get())
    stop_task = asyncio.create_task(stop.wait())
    try:
      done, _ = await asyncio.wait((get_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
      if get_task in done:
        return get_task.result()
      return None
    finally:
      for task in (get_task, stop_task):
        if not task.done():
          task.cancel()
          with contextlib.suppress(asyncio.CancelledError):
            await task

  async def send_terminal_output(self, stop: asyncio.Event) -> None:
    while not stop.is_set():
      try:
        item = await self._queue_get_or_stop(self.terminal_output, stop)
        if item is None:
          break
        peer, body = item
        if not (app_permissions(peer) or {}).get("write"):
          self.terminal_manager.close_peer(peer)
          continue
        await self.send_body(peer, body)
      except Exception:
        log.exception("asius.bluetooth.terminal_output_failed")

  async def process_messages(self, stop: asyncio.Event) -> None:
    pending = set()
    while not stop.is_set():
      payload = b""
      try:
        item = await self._queue_get_or_stop(self.incoming, stop)
        if item is None:
          break
        device, payload = item
        payload = decode_message(payload).encode()
        message = json.loads(payload)
        if isinstance(message, dict) and message.get("type") == "hello":
          await self.handle_hello()
        else:
          # Disk/HTTP RPCs must not block other control requests.
          if len(pending) >= 32:
            log.warning("Bluetooth request queue is full")
          else:
            async def process(data, device):
              try:
                await self.handle_encrypted(data, device)
              except Exception as error:
                log.warning("Bluetooth request rejected: %s", type(error).__name__)
            task = asyncio.create_task(process(payload, device))
            pending.add(task)
            task.add_done_callback(pending.discard)
      except Exception:
        log.exception("asius.bluetooth.message_failed")

    if pending:
      await asyncio.gather(*pending, return_exceptions=True)

  async def live_state(self, stop: asyncio.Event) -> None:
    encoders = {}
    while not stop.is_set():
      if not (self.tx.notifying and self.active_peers):
        self._live_wake.clear()
        if not (self.tx.notifying and self.active_peers):
          wake_task = asyncio.create_task(self._live_wake.wait())
          stop_task = asyncio.create_task(stop.wait())
          try:
            await asyncio.wait((wake_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
          finally:
            for task in (wake_task, stop_task):
              if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                  await task
          continue
      started = time.monotonic()
      try:
        self.active_peers = {peer: seen for peer, seen in self.active_peers.items() if started - seen < ACTIVE_PEER_SECONDS}
        if self.tx.notifying and self.active_peers:
          snapshot = methods.live_snapshot()
          for peer in list(self.active_peers):
            if peer in connecting_apps():
              session = self.sessions.get(self.peer_devices.get(peer, ''))
              sid = session.session_id(peer) if session else None
              if sid is None:
                continue
              if peer not in encoders or encoders[peer][0] != sid:
                encoders[peer] = (sid, LiveStateEncoder())
              await self.send_body(peer, {"type": "event", "name": "liveState", "payload": encoders[peer][1].encode(snapshot)})
      except Exception:
        log.exception("asius.bluetooth.live_state_failed")
      encoders = {peer: encoder for peer, encoder in encoders.items() if peer in self.active_peers}
      await asyncio.sleep(max(0.01, methods.LIVE_STATE_INTERVAL_S - (time.monotonic() - started)))

  async def run(self, stop: asyncio.Event) -> None:
    self.loop = asyncio.get_running_loop()
    tasks = [
      asyncio.create_task(self.process_messages(stop)),
      asyncio.create_task(self.live_state(stop)),
      asyncio.create_task(self.send_terminal_output(stop)),
    ]
    try:
      await stop.wait()
    finally:
      for task in tasks:
        task.cancel()
      await asyncio.gather(*tasks, return_exceptions=True)


def method_call(path: str, interface: str, member: str, signature: str = "", body: list[Any] | None = None) -> Message:
  return Message(
    destination=BLUEZ_SERVICE,
    path=path,
    interface=interface,
    member=member,
    signature=signature,
    body=body or [],
  )


async def checked_call(bus: MessageBus, message: Message) -> Message:
  reply = await bus.call(message)
  if reply.message_type == MessageType.ERROR:
    raise DBusError._from_message(reply)
  return reply


async def find_adapter(bus: MessageBus) -> str:
  reply = await checked_call(bus, method_call("/", DBUS_OBJECT_MANAGER, "GetManagedObjects"))
  for path, interfaces in reply.body[0].items():
    if GATT_MANAGER in interfaces and ADVERTISING_MANAGER in interfaces:
      return path
  raise RuntimeError("no Bluetooth LE peripheral adapter found")


async def wait_for_adapter(bus: MessageBus, stop: asyncio.Event) -> str | None:
  """Return the BLE adapter as soon as BlueZ exports it, without waiting a full retry interval."""
  changed = asyncio.Event()

  def on_signal(message: Message) -> None:
    if message.message_type != MessageType.SIGNAL:
      return
    if message.interface == DBUS_OBJECT_MANAGER and message.member == "InterfacesAdded":
      changed.set()
    elif message.interface == "org.freedesktop.DBus" and message.member == "NameOwnerChanged" and len(message.body) >= 1 and message.body[0] == BLUEZ_SERVICE:
      changed.set()

  bus.add_message_handler(on_signal)
  try:
    for rule in (
      "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager',member='InterfacesAdded'",
      "type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluez'",
    ):
      with contextlib.suppress(Exception):
        await checked_call(bus, Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                                        interface="org.freedesktop.DBus", member="AddMatch", signature="s", body=[rule]))

    async def has_bluez_owner() -> bool:
      reply = await checked_call(bus, Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                                              interface="org.freedesktop.DBus", member="NameHasOwner",
                                              signature="s", body=[BLUEZ_SERVICE]))
      return bool(reply.body[0])

    return await wait_for_owned_adapter(
      has_bluez_owner,
      lambda: find_adapter(bus),
      changed,
      stop,
      STARTUP_RETRY_SECONDS,
      (DBusError, RuntimeError),
    )
  finally:
    bus.remove_message_handler(on_signal)


async def set_adapter_property(bus: MessageBus, adapter: str, name: str, value: Variant) -> None:
  await checked_call(bus, method_call(adapter, DBUS_PROPERTIES, "Set", "ssv", [ADAPTER, name, value]))


async def register_bluez(bus: MessageBus, adapter: str) -> tuple[bool, str]:
  name = get_device_name()
  pairing = pairing_mode_active()
  await set_adapter_property(bus, adapter, "Powered", Variant("b", True))
  await set_adapter_property(bus, adapter, "Alias", Variant("s", name))
  await set_adapter_property(bus, adapter, "Pairable", Variant("b", pairing))
  await checked_call(bus, method_call("/org/bluez", AGENT_MANAGER, "RegisterAgent", "os", [AGENT_PATH, "DisplayYesNo"]))
  await checked_call(bus, method_call("/org/bluez", AGENT_MANAGER, "RequestDefaultAgent", "o", [AGENT_PATH]))
  await checked_call(bus, method_call(adapter, GATT_MANAGER, "RegisterApplication", "oa{sv}", [APPLICATION_PATH, {}]))
  await checked_call(bus, method_call(adapter, ADVERTISING_MANAGER, "RegisterAdvertisement", "oa{sv}", [ADVERTISEMENT_PATH, {}]))
  return pairing, name


async def unregister_bluez(bus: MessageBus, adapter: str) -> None:
  for path, interface, member, target in ((adapter, ADVERTISING_MANAGER, "UnregisterAdvertisement", ADVERTISEMENT_PATH),
                                          (adapter, GATT_MANAGER, "UnregisterApplication", APPLICATION_PATH),
                                          ("/org/bluez", AGENT_MANAGER, "UnregisterAgent", AGENT_PATH)):
    with contextlib.suppress(Exception):
      await checked_call(bus, method_call(path, interface, member, "o", [target]))


async def connected_device_count(bus: MessageBus, adapter: str) -> int:
  reply = await checked_call(bus, method_call("/", DBUS_OBJECT_MANAGER, "GetManagedObjects"))
  return sum(
    path.startswith(f"{adapter}/dev_") and DEVICE in interfaces and bool(variant_value(interfaces[DEVICE].get("Connected", False)))
    for path, interfaces in reply.body[0].items()
  )


async def refresh_advertisement(bus: MessageBus, adapter: str) -> None:
  with contextlib.suppress(Exception):
    await checked_call(bus, method_call(adapter, ADVERTISING_MANAGER, "UnregisterAdvertisement", "o", [ADVERTISEMENT_PATH]))
  await checked_call(bus, method_call(adapter, ADVERTISING_MANAGER, "RegisterAdvertisement", "oa{sv}", [ADVERTISEMENT_PATH, {}]))


_adv_wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def wake_advertisement() -> None:
  ref = _adv_wake
  if ref is not None:
    loop, event = ref
    if not loop.is_closed():
      loop.call_soon_threadsafe(event.set)


async def keep_advertising(bus: MessageBus, adapter: str, stop: asyncio.Event, wake: asyncio.Event,
                           initial_pairing: bool | None = None, initial_name: str | None = None) -> None:
  connected = 0 if initial_pairing is not None else -1
  pairing: bool | None = initial_pairing
  name: str | None = initial_name
  first_tick = initial_pairing is not None
  while not stop.is_set():
    wake.clear()
    retry_seconds = 0.25 if pairing else 60.0
    if not first_tick:
      try:
        current = await connected_device_count(bus, adapter)
        current_pairing = pairing_mode_active()
        current_name = get_device_name()
        if current_pairing != pairing:
          await set_adapter_property(bus, adapter, "Pairable", Variant("b", current_pairing))
        if current_name != name:
          await set_adapter_property(bus, adapter, "Alias", Variant("s", current_name))
        if current != connected or current_name != name or current_pairing != pairing:
          await refresh_advertisement(bus, adapter)
          connected = current
          pairing = current_pairing
          name = current_name
          retry_seconds = 0.25 if pairing else 60.0
          log.event("asius.bluetooth.advertisement_refreshed", connected=current, pairing=current_pairing)
      except Exception:
        # A failed refresh removes the old advertisement. Retry even if the
        # connection count returns to its previous value after disconnect.
        connected = -1
        retry_seconds = REGISTER_RETRY_SECONDS
        log.exception("asius.bluetooth.advertisement_refresh_failed")
    first_tick = False
    stop_task = asyncio.create_task(stop.wait())
    wake_task = asyncio.create_task(wake.wait())
    try:
      await asyncio.wait((stop_task, wake_task), timeout=retry_seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
      for task in (stop_task, wake_task):
        if not task.done():
          task.cancel()
          with contextlib.suppress(asyncio.CancelledError):
            await task


def bluez_registration_lost(message: Message, adapter: str) -> bool:
  if message.message_type != MessageType.SIGNAL:
    return False
  if message.interface == DBUS_OBJECT_MANAGER and message.member == "InterfacesRemoved":
    return len(message.body) == 2 and message.body[0] == adapter and any(
      interface in message.body[1] for interface in (ADAPTER, GATT_MANAGER, ADVERTISING_MANAGER)
    )
  if message.interface == "org.freedesktop.DBus" and message.member == "NameOwnerChanged":
    return len(message.body) == 3 and message.body[0] == BLUEZ_SERVICE and bool(message.body[1])
  return False


async def watch_bluez(bus: MessageBus, adapter: str, lost: asyncio.Event, wake: asyncio.Event, engine: BlePeerEngine) -> None:
  def changed(message: Message) -> None:
    if bluez_registration_lost(message, adapter):
      lost.set()
    elif (message.message_type == MessageType.SIGNAL and message.interface == DBUS_PROPERTIES and
          message.member == 'PropertiesChanged' and len(message.body) == 3 and message.body[0] == DEVICE and
          'Connected' in message.body[1] and message.path is not None):
      if variant_value(message.body[1].get('Connected')) is False:
        engine.disconnect(message.path)
      wake.set()
    elif (message.message_type == MessageType.SIGNAL and message.interface == DBUS_OBJECT_MANAGER and
          message.member in ('InterfacesAdded', 'InterfacesRemoved') and len(message.body) == 2 and DEVICE in message.body[1]):
      if message.member == 'InterfacesRemoved':
        engine.disconnect(message.body[0])
      wake.set()

  bus.add_message_handler(changed)
  for rule in (
    "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager',member='InterfacesAdded'",
    "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'",
    "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',arg0='org.bluez.Device1'",
    "type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluez'",
  ):
    await checked_call(bus, Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                                    interface="org.freedesktop.DBus", member="AddMatch", signature="s", body=[rule]))


async def run_bluez(stop: asyncio.Event) -> None:
  while not stop.is_set():
    bus: MessageBus | None = None
    adapter: str | None = None
    engine_task: asyncio.Task | None = None
    advertising_task: asyncio.Task | None = None
    button_task: asyncio.Task | None = None
    waiters: list[asyncio.Task] = []
    try:
      try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
      except OSError:
        with contextlib.suppress(TimeoutError):
          await asyncio.wait_for(stop.wait(), timeout=STARTUP_RETRY_SECONDS)
        continue
      service = GattService()
      tx = TxCharacteristic()
      engine = BlePeerEngine(tx)
      global active_engine
      active_engine = engine
      if not is_identity(engine.dongle_id):
        raise RuntimeError('Device identity is unavailable; Bluetooth pairing cannot start')
      adapter = await wait_for_adapter(bus, stop)
      if adapter is None:
        break
      async def discard_unpaired(device: str, connection=bus, path=adapter) -> None:
        try:
          await checked_call(connection, method_call(path, ADAPTER, 'RemoveDevice', 'o', [device]))
        except Exception:
          log.exception('asius.bluetooth.remove_failed_pairing')
      engine.pairing_confirmation = Confirmation(pairing_mode_active,
                                                 on_reject=lambda device: asyncio.create_task(discard_unpaired(device)))
      rx = RxCharacteristic(engine.receive_frame)
      advertisement = Advertisement()

      bus.export(SERVICE_PATH, service)
      bus.export(RX_PATH, rx)
      bus.export(TX_PATH, tx)
      bus.export(STATUS_PATH, StatusCharacteristic(engine.dongle_id))
      bus.export(ADVERTISEMENT_PATH, advertisement)
      bus.export(AGENT_PATH, PairingAgent(engine.pairing_confirmation))

      lost = asyncio.Event()
      wake = asyncio.Event()
      global _adv_wake
      _adv_wake = (asyncio.get_running_loop(), wake)
      await watch_bluez(bus, adapter, lost, wake, engine)
      initial_pairing, initial_name = await register_bluez(bus, adapter)
      log.event("asius.bluetooth.ready", adapter=adapter, service_uuid=BLE_SERVICE_UUID)

      def _open_pairing(event: asyncio.Event = wake) -> None:
        try:
          enable_pairing_mode()
        except BusyError:
          return
        event.set()

      engine_task = asyncio.create_task(engine.run(stop))
      advertising_task = asyncio.create_task(keep_advertising(bus, adapter, stop, wake, initial_pairing, initial_name))
      button_task = asyncio.create_task(engine.pairing_confirmation.buttons(_open_pairing))
      waiters = [asyncio.create_task(stop.wait()), asyncio.create_task(lost.wait())]
      done, _ = await asyncio.wait([*waiters, engine_task, advertising_task, button_task], return_when=asyncio.FIRST_COMPLETED)
      if not stop.is_set():
        for task in done:
          task.result()
        raise RuntimeError("Bluetooth registration was lost; registering the service again")
    except Exception:
      log.exception("asius.bluetooth.service_failed")
      with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=REGISTER_RETRY_SECONDS)
    finally:
      _adv_wake = None
      for task in (*waiters, advertising_task, button_task, engine_task):
        if task is not None:
          task.cancel()
          await asyncio.gather(task, return_exceptions=True)
      if bus is not None and adapter is not None:
        await unregister_bluez(bus, adapter)
      if bus is not None:
        bus.disconnect()
