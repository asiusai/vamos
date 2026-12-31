"""Program socket: an installed program adds app methods, live state, a busy lock, LEDs, and button events.

Protocol: docs/vamosd.md. One JSON object per line over /run/vamos/vamosd/vamosd.sock.
"""
from __future__ import annotations

import itertools
import json
import os
import select
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vamos.vamosd import keys
from vamos.vamosd.identity import is_identity
from vamos.vamosd.log import log
from vamos.vamosd.rpc import BUSY, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, NOT_ALLOWED, SERVER_ERROR, RpcError
from vamos.vamosd.settings import RUN_ROOT, atomic_write

PROTOCOL = 1
SOCKET_PATH = RUN_ROOT / "vamosd.sock"
BUSY_PATH = RUN_ROOT / "busy"
CALL_TIMEOUT_S = 60.
MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_CONNECTIONS = 16
# Agent frames to apps. A program never sends these: they carry pairing, session, and terminal state.
RESERVED_SEND_TYPES = frozenset({"hello", "pair-response", "status-key", "ble-error", "ble-session", "ble-pong"})
RESERVED_EVENTS = frozenset({"terminal", "ssh", "liveState"})


class BusyError(RpcError):
  def __init__(self, reason: str):
    super().__init__(BUSY, f"Device is busy: {reason}", {"reason": reason})


class ProgramError(RpcError):
  pass


class ProtocolError(Exception):
  """The connection does not speak this protocol. The agent answers with an error and closes it."""


class _Pending:
  def __init__(self):
    self.event = threading.Event()
    self.reply: dict | None = None


class ProgramConnection:
  def __init__(self, bridge: Program, sock: socket.socket):
    self.bridge, self.sock = bridge, sock
    self.name: str | None = None
    self.version: str | None = None
    self.methods: frozenset[str] = frozenset()
    self.read_methods: frozenset[str] = frozenset()
    self.state: dict[str, Any] = {}
    self.busy: str | None = None
    self.leds: list[list[float]] | None = None
    self.events: frozenset[str] = frozenset()
    self.send_lock = threading.Lock()
    self.pending: dict[int, _Pending] = {}
    self.closed = threading.Event()
    self.ready = False

  def send(self, message: dict) -> None:
    data = json.dumps(message, separators=(",", ":"), default=str).encode() + b"\n"
    with self.send_lock:
      self.sock.sendall(data)

  def close(self) -> None:
    if self.closed.is_set():
      return
    self.closed.set()
    try:
      self.sock.close()
    except OSError:
      pass
    for pending in list(self.pending.values()):
      pending.event.set()

  def handle(self, message: dict) -> None:
    if not isinstance(message, dict):
      raise ValueError("A message must be a JSON object")
    kind = message.get("type")
    if kind == "hello":
      protocol = message.get("protocol")
      if protocol != PROTOCOL or isinstance(protocol, bool):
        raise ProtocolError(f"Unsupported program protocol {protocol!r}: this VamOS speaks protocol {PROTOCOL}")
      methods = message.get("methods") or []
      if not isinstance(methods, list) or not all(isinstance(m, str) for m in methods):
        raise ValueError("methods must be a list of names")
      read_methods = message.get("readMethods") or []
      if not isinstance(read_methods, list) or not set(read_methods) <= set(methods):
        raise ProtocolError("readMethods must be a list of registered methods")
      self.name = str(message.get("name") or "program")[:64]
      self.version = str(message.get("version") or "")[:128]
      self.methods = frozenset(methods)
      self.read_methods = frozenset(read_methods)
      self.ready = True
      try:
        device = keys.public_keys()
      except (OSError, ValueError):
        log.exception("agent.program.identity_unavailable")
        device = None
      self.send({"type": "hello", "protocol": PROTOCOL, "device": device})
      log.event("agent.program.hello", name=self.name, version=self.version, methods=len(self.methods))
    elif not self.ready:
      raise ProtocolError("Send hello first")
    elif kind == "request":
      self.answer(message)
    elif kind == "result":
      pending = self.pending.get(message.get("id"))
      if pending is not None:
        pending.reply = message
        pending.event.set()
    elif kind == "state":
      state = message.get("state")
      if isinstance(state, dict):
        self.state = state
    elif kind == "send":
      to, body = message.get("to"), message.get("body")
      if not isinstance(to, str) or not is_identity(to) or not isinstance(body, dict):
        raise ValueError("Invalid peer message")
      if body.get("type") in RESERVED_SEND_TYPES or (body.get("type") == "event" and body.get("name") in RESERVED_EVENTS):
        raise ValueError("Reserved agent payload type")
      self.bridge.send_peer(to, body)
    elif kind == "busy":
      reason = message.get("reason") if message.get("busy") else None
      self.busy = (str(reason or "busy")[:80]) if message.get("busy") else None
      self.bridge.update_busy()
    elif kind == "leds":
      colors = message.get("colors")
      if colors is None:
        new_leds = None
      elif (isinstance(colors, list) and len(colors) == 8 and
            all(isinstance(c, list) and len(c) == 3 and all(isinstance(v, (int, float)) for v in c) for c in colors)):
        new_leds = [[max(0., min(255., float(v))) for v in color] for color in colors]
      else:
        raise ValueError("colors must be 8 [r, g, b] lists or null")
      changed = new_leds != self.leds or (new_leds is not None and self.bridge.led_owner is not self)
      self.leds = new_leds
      if new_leds is not None:
        self.bridge.led_owner = self
      if changed and self.bridge.on_leds_change is not None:
        self.bridge.on_leds_change()
    elif kind == "subscribe":
      events = message.get("events") or []
      if isinstance(events, list):
        had_speech = "pairing-speech" in self.events
        self.events = frozenset(str(e) for e in events)
        if had_speech != ("pairing-speech" in self.events):
          speech = sys.modules.get("vamos.vamosd.speech")
          if speech is not None:
            speech.notify()

  def answer(self, message: dict) -> None:
    """Device key requests (keys.py). The reply carries the request ID."""
    request_id = message.get("id")
    if not isinstance(request_id, int) or isinstance(request_id, bool):
      raise ValueError("A request needs an integer id")
    method = message.get("method")
    reply: dict[str, Any] = {"type": "reply", "id": request_id}
    handler = keys.REQUESTS.get(method) if isinstance(method, str) else None
    try:
      if handler is None:
        raise RpcError(METHOD_NOT_FOUND, f"Unknown request {method!r}")
      reply["result"] = handler(message.get("params"))
    except RpcError as error:
      reply["error"] = {"code": error.rpc_code, "message": str(error)}
    except keys.KeyRequestError as error:
      reply["error"] = {"code": INVALID_PARAMS, "message": str(error)}
    except (OSError, ValueError):
      log.exception("agent.program.key_request_failed method=%s", method)
      reply["error"] = {"code": SERVER_ERROR, "message": "Device identity unavailable"}
    if "error" in reply:
      params = message.get("params")
      log.event("agent.program.request_refused", name=self.name, method=method,
                purpose=params.get("purpose") if isinstance(params, dict) else None, error=reply["error"]["message"])
    self.send(reply)

  def call(self, call_id: int, sender: str, role: str, transport: str, method: str, params: dict) -> Any:
    pending = _Pending()
    self.pending[call_id] = pending
    try:
      self.send({"type": "call", "id": call_id, "sender": sender, "role": role, "transport": transport, "method": method, "params": params})
      if not pending.event.wait(CALL_TIMEOUT_S) or pending.reply is None:
        raise ProgramError(SERVER_ERROR, "The program did not answer")
      if "error" in pending.reply:
        error = pending.reply["error"] if isinstance(pending.reply["error"], dict) else {}
        code = error.get("code")
        raise ProgramError(code if isinstance(code, int) and not isinstance(code, bool) else SERVER_ERROR, str(error.get("message", "Program error")),
                           error.get("data"))
      return pending.reply.get("result")
    finally:
      self.pending.pop(call_id, None)


class Program:
  """Connections of the installed program. A program can use several (for example one per process).

  Methods, live state, and button subscriptions combine over all connections. The busy lock holds while any
  connection sets it. The LEDs follow the connection that set them last.
  """

  def __init__(self, path: Path = SOCKET_PATH, busy_path: Path = BUSY_PATH):
    self.path, self.busy_path = path, busy_path
    self.lock = threading.Lock()
    self.connections: list[ProgramConnection] = []
    self.ids = itertools.count(1)
    self.peer_sender: Callable[[str, dict], None] | None = None
    self.on_change: Callable[[], None] | None = None
    self.on_leds_change: Callable[[], None] | None = None
    self.led_owner: ProgramConnection | None = None

  # Agent side

  def active(self) -> list[ProgramConnection]:
    with self.lock:
      return [c for c in self.connections if not c.closed.is_set()]

  def current(self) -> ProgramConnection | None:
    """The connection that registered the program name, or the first one."""
    connections = self.active()
    return next((c for c in connections if c.name is not None), connections[0] if connections else None)

  def info(self, role: str = "write") -> dict | None:
    """The program and the methods that the role may call."""
    named = [c for c in self.active() if c.name is not None]
    if not named:
      return None
    methods = sorted({m for c in named for m in (c.methods if role == "write" else c.read_methods)})
    # Connections that only use device keys or LEDs register no methods: name the program after a method provider.
    primary = next((c for c in named if c.methods), named[0])
    return {"name": primary.name, "version": primary.version, "methods": methods}

  def _provider(self, method: str) -> ProgramConnection | None:
    return next((c for c in self.active() if method in c.methods), None)

  def provides(self, method: str) -> bool:
    return self._provider(method) is not None

  def allows(self, method: str, role: str) -> bool:
    connection = self._provider(method)
    return connection is not None and (role == "write" or method in connection.read_methods)

  def call(self, sender: str, role: str, transport: str, method: str, params: dict) -> Any:
    connection = self._provider(method)
    if connection is None:
      raise ProgramError(METHOD_NOT_FOUND, "Method not available: no program provides it")
    if not self.allows(method, role):
      raise ProgramError(NOT_ALLOWED, "This app's role does not allow this method")
    return connection.call(next(self.ids), sender, role, transport, method, params)

  def state(self) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for connection in self.active():
      state.update(connection.state)
    return state

  def speaks_pairing(self) -> bool:
    """A program that subscribes to `pairing-speech` owns the speaker and speaks pairing itself."""
    return any("pairing-speech" in c.events for c in self.active())

  def busy(self) -> str | None:
    return next((c.busy for c in self.active() if c.busy is not None), None)

  def require_idle(self) -> None:
    reason = self.busy()
    if reason is not None:
      raise BusyError(reason)

  def leds(self) -> list[list[float]] | None:
    owner = self.led_owner
    if owner is not None and not owner.closed.is_set() and owner.leds is not None:
      return owner.leds
    return next((c.leds for c in self.active() if c.leds is not None), None)

  def emit(self, event: str, message: dict) -> None:
    for connection in self.active():
      if event in connection.events:
        try:
          connection.send({"type": event, **message})
        except OSError:
          connection.close()

  def send_peer(self, to: str, body: dict) -> None:
    if self.peer_sender is not None:
      self.peer_sender(to, body)

  def update_busy(self) -> None:
    reason = self.busy()
    try:
      if reason is None:
        self.busy_path.unlink(missing_ok=True)
      else:
        atomic_write(self.busy_path, reason.encode(), 0o644)
    except OSError:
      log.exception("agent.program.busy_file_failed")
    if self.on_change is not None:
      self.on_change()

  # Socket server

  def serve(self, stop: threading.Event) -> None:
    self.path.parent.mkdir(parents=True, exist_ok=True)
    self.path.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(self.path))
    os.chmod(self.path, 0o660)
    server.listen(4)
    server.setblocking(False)
    stop_r, stop_w = os.pipe()
    os.set_blocking(stop_r, False)
    os.set_blocking(stop_w, False)

    def _wake_stop() -> None:
      stop.wait()
      try:
        os.write(stop_w, b"\x01")
      except OSError:
        pass

    threading.Thread(target=_wake_stop, daemon=True, name="program-stop").start()
    self.update_busy()
    try:
      while not stop.is_set():
        try:
          ready, _, _ = select.select([server, stop_r], [], [])
        except OSError:
          if stop.is_set():
            break
          continue
        if stop_r in ready or stop.is_set():
          break
        try:
          sock, _ = server.accept()
          sock.setblocking(True)
        except BlockingIOError:
          continue
        except OSError:
          log.exception("agent.program.accept_failed")
          continue
        connection = ProgramConnection(self, sock)
        with self.lock:
          self.connections = [c for c in self.connections if not c.closed.is_set()]
          if len(self.connections) >= MAX_CONNECTIONS:
            sock.close()
            continue
          self.connections.append(connection)
        threading.Thread(target=self._read, args=(connection,), daemon=True, name="program-read").start()
    finally:
      server.close()
      for fd in (stop_r, stop_w):
        try:
          os.close(fd)
        except OSError:
          pass

  def _read(self, connection: ProgramConnection) -> None:
    buffer = b""
    try:
      while not connection.closed.is_set():
        chunk = connection.sock.recv(65536)
        if not chunk:
          break
        buffer += chunk
        if len(buffer) > MAX_LINE_BYTES:
          raise ValueError("program message too large")
        while b"\n" in buffer:
          line, buffer = buffer.split(b"\n", 1)
          if line.strip():
            try:
              connection.handle(json.loads(line))
            except ProtocolError as error:
              log.event("agent.program.rejected", error=str(error))
              connection.send({"type": "error", "error": {"code": INVALID_REQUEST, "message": str(error)}})
              return
            except (ValueError, TypeError):
              log.exception("agent.program.bad_message")
    except (OSError, ValueError):
      pass
    finally:
      connection.close()
      with self.lock:
        if connection in self.connections:
          self.connections.remove(connection)
      log.event("agent.program.closed", name=connection.name)
      self.update_busy()
      if self.on_leds_change is not None:
        self.on_leds_change()
      if "pairing-speech" in connection.events:
        speech = sys.modules.get("vamos.vamosd.speech")
        if speech is not None:
          speech.notify()


program = Program()
