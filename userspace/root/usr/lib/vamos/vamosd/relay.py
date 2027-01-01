"""Relay room transport: app RPC, terminal events, pairing, remote SSH, and the live-state stream over the Asius relay."""
from __future__ import annotations

import json
import os
import select
import socket
import sys
import threading
import time

from websocket import ABNF, WebSocket, WebSocketTimeoutException

from vamos.vamosd import methods
from vamos.vamosd.device_name import get_device_name
from vamos.vamosd.device_type import device_type
from vamos.vamosd.identity import get_device_private_key
from vamos.vamosd.log import log
from vamos.vamosd.pairing_invitation import active_admissions, permits_admission
from vamos.vamosd.program import program
from vamos.vamosd.relay_room import RelayRoom
from vamos.vamosd.relayd import app_permissions, authorize_app, connecting_apps, verify_pair_token
from vamos.vamosd.remote_ssh import RemoteSsh, allowed_keys
from vamos.vamosd.settings import Settings
from vamos.vamosd.terminal import TerminalManager

# TCP_USER_TIMEOUT finds a dead TCP connection. These find a relay that still acknowledges TCP but sends
# no WebSocket frames (Four, 2026-12-18): reconnect after 30 s without a pong, three pings.
PING_INTERVAL_S = 10
RECONNECT_TIMEOUT_S = 30
WS_FRAME_SIZE = 4096
RELAY_DSCP_TOS = 0xb8  # DSCP EF (46): prioritize relay control traffic over bulk video and uploads.

relay_room: RelayRoom | None = None
_active_poll: tuple[threading.Event, str] | None = None


def send_peer_payload(to: str, body: dict) -> None:
  room = relay_room
  if room is not None:
    room.send(to, body)


def notify_allowlist() -> None:
  room = relay_room
  if room is not None:
    room.wakeup.set()


def notify_host_change() -> None:
  active = _active_poll
  if active is not None:
    event, host = active
    if Settings().get("ApiHost", return_default=True) != host:
      event.set()


terminal_manager = TerminalManager(send_peer_payload)
remote_ssh = RemoteSsh()
network_rpc_slots = threading.BoundedSemaphore(4)


def keepalive(ws: WebSocket) -> None:
  sock = ws.sock
  if sock is None:
    return
  if sys.platform == 'linux':
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 16000)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 7)
  sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 7)
  sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 2)
  try:
    if sock.family == socket.AF_INET:
      sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, RELAY_DSCP_TOS)
    elif sock.family == socket.AF_INET6:
      sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_TCLASS, RELAY_DSCP_TOS)
  except OSError:
    pass


def handle_rpc(sender: str, body: dict, connection: str, sid: str) -> None:
  room = relay_room
  if room is None:
    return
  method = body.get("method")
  if method not in methods.BLOCKING_METHODS and not program.provides(str(method)):
    room.send(connection, methods.route(sender, "relay", body), sid)
    return
  # Program calls and slow agent methods run outside the relay receiver.
  if not network_rpc_slots.acquire(blocking=False):
    room.send(connection, {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32000, "message": "Too many requests. Try again."}}, sid)
    return

  def run():
    try:
      room.send(connection, methods.route(sender, "relay", body), sid)
    finally:
      network_rpc_slots.release()
  threading.Thread(target=run, daemon=True, name="relay-rpc").start()


def handle_peer_message(connection: str, sender: str, body: dict, sid: str, owner: str) -> None:
  room = relay_room
  if room is None:
    return
  try:
    if room.is_ssh_connection(connection):
      if body.get("type") == "event" and body.get("name") == "ssh":
        # Remote SSH: the room admitted this connection with an SSH admission, never as an app.
        remote_ssh.handle(room, connection, sender, sid, owner, body.get("payload"))
      else:
        room.remove(connection)
      return
    if body.get("type") == "event" and body.get("name") == "ssh":
      room.remove(connection)
      return
    if body.get("type") == "pair-request":
      verified = verify_pair_token(body.get("pairToken"), owner) if body.get("publicKey") == sender else None
      if verified is None:
        raise ValueError("Invalid pairing invitation")
      perms, expires_at = verified
      storage_public_key = body.get("storagePublicKey")
      if not isinstance(storage_public_key, str):
        raise ValueError("Invalid recording public key")
      authorize_app(sender, storage_public_key, perms, label=body.get("label") if isinstance(body.get("label"), str) else None, expires_at=expires_at)
      room.send(connection, {"type": "pair-response", "publicKey": owner, "deviceType": device_type(), "name": get_device_name(), "permissions": perms}, sid,
                pairing=True)
      return
    perms = app_permissions(sender)
    if not perms or not perms["read"]:
      return
    if body.get("type") == "event":
      # The terminal is a root-capable shell: write permission only.
      if body.get("name") == "terminal" and perms["write"]:
        terminal_manager.handle(connection, body.get("payload"), identity=sender)
    elif body.get("method"):
      handle_rpc(sender, body, connection, sid)
  except Exception:
    log.exception("relayd.websocket.handle_peer_message_failed")


def readable(ws: WebSocket, timeout: float, wake_fd: int | None = None) -> bool:
  sock = ws.sock
  if sock is None:
    raise ConnectionError("Relay socket is closed")
  # TLS can hold decrypted bytes that select() does not see.
  if getattr(sock, "pending", lambda: 0)():
    return True
  fds = [sock] if wake_fd is None else [sock, wake_fd]
  ready = select.select(fds, [], [], timeout)[0]
  return sock in ready


def ws_recv(ws: WebSocket, end_event: threading.Event, io: threading.Lock) -> None:
  """io: one TLS connection must not read and write in two threads at the same time.
  OpenSSL forbids it, and heavy traffic in both directions then corrupts the stream and the relay drops the device."""
  last_ping = time.monotonic()
  last_ping_sent = 0.0
  wake_r, wake_w = os.pipe()
  os.set_blocking(wake_r, False)
  os.set_blocking(wake_w, False)

  def _wake_end() -> None:
    end_event.wait()
    try:
      os.write(wake_w, b"\x01")
    except OSError:
      pass

  threading.Thread(target=_wake_end, daemon=True, name="ws-recv-stop").start()
  try:
    while not end_event.is_set():
      try:
        # Cloudflare's hibernating relay answers control pings without an object timer.
        now = time.monotonic()
        if now - last_ping_sent >= PING_INTERVAL_S:
          with io:
            if end_event.is_set():
              break
            try:
              ws.ping()
            except WebSocketTimeoutException:
              raise
            except Exception:
              if not end_event.is_set():
                log.exception("relayd.ws_recv.exception")
                end_event.set()
              break
          last_ping_sent = now
        now = time.monotonic()
        wait_s = max(0.05, min(PING_INTERVAL_S - (now - last_ping_sent), RECONNECT_TIMEOUT_S - (now - last_ping)))
        if not readable(ws, wait_s, wake_r):
          if end_event.is_set():
            break
          if time.monotonic() - last_ping > RECONNECT_TIMEOUT_S:
            log.event("relayd.ws_recv.timeout")
            end_event.set()
          continue
        with io:
          if end_event.is_set():
            break
          try:
            opcode, data = ws.recv_data(control_frame=True)
          except WebSocketTimeoutException:
            raise
          except Exception:
            if not end_event.is_set():
              log.exception("relayd.ws_recv.exception")
              end_event.set()
            break
        if opcode == ABNF.OPCODE_TEXT:
          message = json.loads(data)
          if relay_room is not None:
            try:
              relay_room.receive(message)
            except BufferError as error:
              log.event("relayd.ws_recv.queue_full", error=str(error))
              end_event.set()
              break
            except (ValueError, KeyError, TypeError):
              log.warning("Rejected invalid encrypted relay message")
        elif opcode in (ABNF.OPCODE_PING, ABNF.OPCODE_PONG):
          last_ping = time.monotonic()
        elif opcode == ABNF.OPCODE_CLOSE:
          code = int.from_bytes(data[:2], "big") if len(data) >= 2 else None
          log.event("relayd.ws_recv.closed", code=code, reason=data[2:].decode("utf-8", "replace"))
          end_event.set()
      except WebSocketTimeoutException:
        if end_event.is_set():
          break
        if time.monotonic() - last_ping > RECONNECT_TIMEOUT_S:
          log.exception("relayd.ws_recv.timeout")
          end_event.set()
      except Exception:
        if not end_event.is_set():
          log.exception("relayd.ws_recv.exception")
          end_event.set()
  finally:
    for fd in (wake_r, wake_w):
      try:
        os.close(fd)
      except OSError:
        pass


def ws_send(ws: WebSocket, end_event: threading.Event, io: threading.Lock) -> None:
  while not end_event.is_set():
    try:
      room = relay_room
      if room is None:
        end_event.wait(0.1)
        continue
      room.wakeup.clear()
      if end_event.is_set():
        break
      data = room.next_message()
      if data is None:
        room.wakeup.wait(15.0 if getattr(room, "members", None) else 60.0)
        continue
      for i in range(0, len(data), WS_FRAME_SIZE):
        frame = data[i:i+WS_FRAME_SIZE]
        last = i + WS_FRAME_SIZE >= len(data)
        opcode = ABNF.OPCODE_TEXT if i == 0 else ABNF.OPCODE_CONT
        # Lock each frame: the receiver can read between the frames of a large message.
        with io:
          if end_event.is_set():
            return
          try:
            ws.send_frame(ABNF.create_frame(frame, opcode, last))
          except Exception:
            if not end_event.is_set():
              log.exception("relayd.ws_send.exception")
              end_event.set()
            return
    except Exception:
      if not end_event.is_set():
        log.exception("relayd.ws_send.exception")
        end_event.set()


def live_state_handler(end_event: threading.Event) -> None:
  while not end_event.is_set():
    started = time.monotonic()
    has_subs = False
    try:
      room = relay_room
      if room is not None:
        room.subscribers_event.clear()
        if end_event.is_set():
          break
        has_subs = room.has_subscribers()
        if has_subs:
          room.publish(methods.live_snapshot())
        else:
          room.subscribers_event.wait()
          continue
    except Exception:
      log.exception("relayd.live_state_handler.exception")
    wait_s = methods.LIVE_STATE_INTERVAL_S if has_subs else 1.0
    end_event.wait(max(0., wait_s - (time.monotonic() - started)))


def on_remove(connection: str) -> None:
  terminal_manager.close_peer(connection)
  remote_ssh.close(connection)


def handle_long_poll(ws: WebSocket, relay_host: str, owner: str) -> None:
  global relay_room, _active_poll
  params = Settings()
  relay_room = RelayRoom(get_device_private_key(), connecting_apps,
                         lambda admission: permits_admission(admission, owner),
                         lambda connection, sender, body, sid: handle_peer_message(connection, sender, body, sid, owner),
                         on_remove=on_remove,
                         admissions=lambda: active_admissions(owner) | allowed_keys.admissions(),
                         ssh_key_for=allowed_keys.key_for, ssh_allows=allowed_keys.allows)
  relay_room.wakeup.set()
  keepalive(ws)
  end_event = threading.Event()
  _active_poll = (end_event, relay_host)
  io = threading.Lock()
  threads = [
    threading.Thread(target=ws_recv, args=(ws, end_event, io), name='ws_recv'),
    threading.Thread(target=ws_send, args=(ws, end_event, io), name='ws_send'),
    threading.Thread(target=live_state_handler, args=(end_event,), name='live_state_handler'),
  ]
  for thread in threads:
    thread.start()
  try:
    while not end_event.wait(30.0):
      if params.get("ApiHost", return_default=True) != relay_host:
        end_event.set()
  finally:
    _active_poll = None
    end_event.set()
    relay_room.wakeup.set()
    relay_room.subscribers_event.set()
    for thread in threads:
      thread.join()
    relay_room.clear()
    relay_room = None
    terminal_manager.close_all()
    remote_ssh.close_all()
