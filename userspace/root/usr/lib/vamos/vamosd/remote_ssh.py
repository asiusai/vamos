"""Remote SSH over the relay (docs/vamosd.md, "Remote SSH").

A computer joins the device room with admission sha256("asius-ssh-v1\\n<key>") for a key in GithubSshKeys.
In the encrypted session it opens an "ssh" byte stream (stream.py) with a signature of
"asius-ssh-v1\\n<device>\\n<session id>" by that SSH key (namespace asius-ssh).
The agent then forwards the stream to the local sshd, which checks the same key again.
The connection gets no app methods, no live state, and no recordings.
"""
from __future__ import annotations

import hashlib
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from vamos.vamosd.log import log
from vamos.vamosd.settings import Settings
from vamos.vamosd.stream import SSH, RateLimit, Stream

CONTEXT = "asius-ssh-v1"
NAMESPACE = "asius-ssh"
SSHD = ("127.0.0.1", 22)
# The relay allows 8 MB/s from the device. SSH output stays well below it.
OUTPUT_BYTES_PER_SECOND = 2 * 1024 * 1024
MAX_KEYS = 32
MAX_SIGNATURE = 16 * 1024
KEYS_TTL_S = 1.0


def key_id(line: str) -> str | None:
  """The key type and blob of an authorized_keys line, without the comment."""
  parts = line.split()
  return f"{parts[0]} {parts[1]}" if len(parts) >= 2 else None


def admission(key: str) -> str:
  return hashlib.sha256(f"{CONTEXT}\n{key}".encode()).hexdigest()


def signed_message(device: str, sid: str) -> bytes:
  return f"{CONTEXT}\n{device}\n{sid}".encode()


class AllowedKeys:
  """Admission hash to key, for the keys that sshd accepts. Empty while SshEnabled is off."""

  def __init__(self, settings=None, now=time.monotonic):
    self.settings = settings if settings is not None else Settings()
    self.now = now
    self.lock = threading.Lock()
    self.cached: tuple[float, dict[str, str]] | None = None

  def current(self) -> dict[str, str]:
    with self.lock:
      if self.cached is not None and self.now() - self.cached[0] < KEYS_TTL_S:
        return self.cached[1]
      keys: dict[str, str] = {}
      if self.settings.get_bool("SshEnabled"):
        for line in (self.settings.get("GithubSshKeys") or "").splitlines():
          key = key_id(line)
          if key is not None and len(keys) < MAX_KEYS:
            keys[admission(key)] = key
      self.cached = (self.now(), keys)
      return keys

  def admissions(self) -> frozenset[str]:
    return frozenset(self.current())

  def key_for(self, value: str) -> str | None:
    return self.current().get(value) if isinstance(value, str) else None

  def allows(self, key: str | None) -> bool:
    return key is not None and key in self.current().values()


allowed_keys = AllowedKeys()


def verify(key: str, device: str, sid: str, signature: Any, keygen: str = "ssh-keygen") -> bool:
  """Check an SSHSIG signature (ssh-keygen -Y sign -n asius-ssh) of this device and session by `key`."""
  if not isinstance(signature, str) or not 0 < len(signature) <= MAX_SIGNATURE or not allowed_keys.allows(key):
    return False
  with tempfile.TemporaryDirectory(prefix="vamosd-ssh-") as directory:
    signers, signature_file = Path(directory) / "allowed_signers", Path(directory) / "signature"
    signers.write_text(f'asius namespaces="{NAMESPACE}" {key}\n')
    signature_file.write_text(signature)
    try:
      result = subprocess.run([keygen, "-Y", "verify", "-f", str(signers), "-I", "asius", "-n", NAMESPACE, "-s", str(signature_file)],
                              input=signed_message(device, sid), capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
      log.exception("asius.ssh.verify_failed")
      return False
  return result.returncode == 0


def _socket_stream(sock: socket.socket):
  sock.settimeout(1.0)

  def read(size: int) -> bytes | None:
    try:
      return sock.recv(size)
    except TimeoutError:
      return None

  def close() -> None:
    try:
      sock.shutdown(socket.SHUT_RDWR)
    except OSError:
      pass
    sock.close()
  return read, sock.sendall, close


class RemoteSsh:
  """SSH streams of one relay room. The room admits and removes the connections."""

  def __init__(self, keygen: str = "ssh-keygen", address=SSHD):
    self.keygen, self.address = keygen, address
    self.streams: dict[str, tuple[Stream, str]] = {}  # connection: (stream, session id of the relay session)
    self.lock = threading.Lock()
    self.limit = RateLimit(OUTPUT_BYTES_PER_SECOND, SSH.window)

  def handle(self, room, connection: str, sender: str, sid: str, device: str, payload: Any) -> None:
    if not isinstance(payload, dict):
      room.remove(connection)
      return
    action = payload.get("action")
    if action == "open":
      self._open(room, connection, sender, sid, device, payload)
      return
    with self.lock:
      stream, stream_sid = self.streams.get(connection, (None, None))
    if stream is None or stream_sid != sid or payload.get("sessionId") != stream.session_id:
      room.remove(connection)
      return
    try:
      if action == "data":
        stream.data(payload.get("data"))
      elif action == "ack":
        stream.ack(payload.get("bytes"))
      elif action == "ping":
        pass  # keeps an idle relay connection open
      elif action == "close":
        stream.close()
        room.remove(connection)
      else:
        raise ValueError("Invalid SSH action")
    except ValueError:
      log.warning("asius.ssh.invalid_message")
      stream.close()
      room.remove(connection)

  def _open(self, room, connection: str, sender: str, sid: str, device: str, payload: dict[str, Any]) -> None:
    key = room.ssh_key(connection, sender)
    session_id = payload.get("sessionId")
    with self.lock:
      # No tunnel cap: parallel sessions (scp) are allowed. The relay room caps sockets per device.
      full = connection in self.streams
    if (key is None or full or payload.get("key") != key or not isinstance(session_id, str) or not 1 <= len(session_id) <= 64
        or not verify(key, device, sid, payload.get("signature"), self.keygen) or not room.accept_ssh(connection, sender, sid)):
      log.event("asius.ssh.refused", connection=connection)
      room.remove(connection)
      return
    try:
      sock = socket.create_connection(self.address, timeout=5)
    except OSError:
      log.exception("asius.ssh.sshd_unavailable")
      room.remove(connection)
      return
    read, write, close = _socket_stream(sock)
    send = lambda body: room.send(connection, {"type": "event", "name": "ssh", "payload": body}, sid, ssh=True)  # noqa: E731
    stream = Stream(session_id, SSH, send, read, write, close, on_close=lambda: self._forget(connection),
                    keep_open=lambda: allowed_keys.allows(key), limit=self.limit)
    with self.lock:
      self.streams[connection] = (stream, sid)
    log.event("asius.ssh.opened", connection=connection, key=key.split()[0])
    stream.send("opened")
    stream.start()

  def _forget(self, connection: str) -> None:
    with self.lock:
      self.streams.pop(connection, None)

  def close(self, connection: str) -> None:
    with self.lock:
      stream, _ = self.streams.pop(connection, (None, None))
    if stream is not None:
      stream.close()

  def close_all(self) -> None:
    with self.lock:
      streams = [stream for stream, _ in self.streams.values()]
      self.streams.clear()
    for stream in streams:
      stream.close()
