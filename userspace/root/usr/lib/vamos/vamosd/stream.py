"""Flow-controlled byte streams over an app session (docs/vamosd.md, "Byte streams").

The app terminal (a PTY) and remote SSH (sshd) use the same messages. Each one is an event in the encrypted session:
{"type": "event", "name": "terminal" | "ssh", "payload": {"action": ..., "sessionId": ...}}.

- data  {"data": base64 of at most `chunk` bytes}: both directions.
- ack   {"bytes": n}: the receiver consumed n bytes. A sender keeps at most `window` bytes unacknowledged.
- close {"exitCode"?}: either side. Then the stream ends.
- open, resize (terminal), ping: from the app. opened, error {"error"}: from the device.
"""
from __future__ import annotations

import base64
import binascii
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from vamos.vamosd.log import log


@dataclass(frozen=True)
class Limits:
  chunk: int
  window: int


# The terminal also runs over Bluetooth: small chunks. Terminal output is for a person to read.
TERMINAL = Limits(chunk=4 * 1024, window=64 * 1024)
# Remote SSH runs over the relay only. 12 chunks are about 700 kB after base64 and encryption.
# The relay allows 32 messages and 1 MB unacknowledged per socket.
SSH = Limits(chunk=32 * 1024, window=384 * 1024)

Send = Callable[[dict[str, Any]], None]


class RateLimit:
  """Token bucket for bytes that streams send to a transport."""

  def __init__(self, rate: int, burst: int, now=time.monotonic, sleep=time.sleep):
    self.rate, self.burst, self.now, self.sleep = rate, burst, now, sleep
    self.tokens = float(burst)
    self.updated = now()
    self.lock = threading.Lock()

  def take(self, size: int) -> None:
    while True:
      with self.lock:
        current = self.now()
        self.tokens = min(self.burst, self.tokens + (current - self.updated) * self.rate)
        self.updated = current
        if self.tokens >= size:
          self.tokens -= size
          return
        wait = (size - self.tokens) / self.rate
      self.sleep(wait)


class Stream:
  """One stream between the app and a local byte source and sink.

  read(n) returns data, b"" at the end, or None when nothing arrived yet (then keep_open() is checked again).
  write(data) writes all bytes. close_io() releases the source and returns an exit code or None.
  """

  def __init__(self, session_id: str, limits: Limits, send: Send, read: Callable[[int], bytes | None],
               write: Callable[[bytes], None], close_io: Callable[[], int | None], on_close: Callable[[], None] | None = None,
               keep_open: Callable[[], bool] = lambda: True, limit: RateLimit | None = None):
    self.session_id, self.limits = session_id, limits
    self._send, self._read_io, self._write_io, self._close_io = send, read, write, close_io
    self.on_close, self.keep_open, self.limit = on_close, keep_open, limit
    self.lock = threading.Condition()
    self.in_flight = 0  # sent to the app, not yet acknowledged
    self.unacked = 0  # received from the app, not yet written and acknowledged
    self.writes: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
    self.closed = False

  def send(self, action: str, **values: Any) -> None:
    self._send({"action": action, "sessionId": self.session_id, **values})

  def start(self) -> None:
    threading.Thread(target=self._reader, daemon=True, name="stream-read").start()
    threading.Thread(target=self._writer, daemon=True, name="stream-write").start()

  def data(self, encoded: Any) -> None:
    if not isinstance(encoded, str) or len(encoded) > (self.limits.chunk + 2) // 3 * 4:
      raise ValueError("Invalid stream data")
    try:
      data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
      raise ValueError("Invalid stream data") from error
    if not 0 < len(data) <= self.limits.chunk:
      raise ValueError("Invalid stream data")
    with self.lock:
      if self.closed:
        return
      if self.unacked + len(data) > self.limits.window:
        raise ValueError("Stream window exceeded")
      self.unacked += len(data)
    self.writes.put(data)

  def ack(self, size: Any) -> None:
    with self.lock:
      if type(size) is not int or not 0 < size <= self.in_flight:
        raise ValueError("Invalid stream acknowledgement")
      self.in_flight -= size
      self.lock.notify_all()

  def close(self, notify: bool = False) -> None:
    with self.lock:
      if self.closed:
        return
      self.closed = True
      self.lock.notify_all()
    self.writes.put(None)
    try:
      exit_code = self._close_io()
    except Exception:
      log.exception("asius.stream.close_failed")
      exit_code = None
    if notify:
      try:
        self.send("close", **({"exitCode": exit_code} if exit_code is not None else {}))
      except Exception:
        log.exception("asius.stream.close_notify_failed")
    if self.on_close is not None:
      self.on_close()

  def _reader(self) -> None:
    try:
      while self.keep_open():
        with self.lock:
          while not self.closed and self.in_flight >= self.limits.window:
            self.lock.wait(1.0)
          if self.closed:
            return
          room = min(self.limits.chunk, self.limits.window - self.in_flight)
        data = self._read_io(room)
        if data is None:
          continue
        if not data:
          break
        if self.limit is not None:
          self.limit.take(len(data))
        with self.lock:
          if self.closed:
            return
          self.in_flight += len(data)
        self.send("data", data=base64.b64encode(data).decode())
    except (OSError, ValueError):
      pass  # The source ended, or close() released it.
    except Exception:
      log.exception("asius.stream.read_failed")
    self.close(notify=True)

  def _writer(self) -> None:
    try:
      while True:
        data = self.writes.get()
        acknowledged = 0
        # Acknowledge queued writes together. Each acknowledgement is one transport message.
        while data is not None:
          self._write_io(data)
          acknowledged += len(data)
          try:
            data = self.writes.get_nowait()
          except queue.Empty:
            break
        if acknowledged:
          with self.lock:
            self.unacked -= acknowledged
            closed = self.closed
          if not closed:
            self.send("ack", bytes=acknowledged)
        if data is None:
          return
    except (OSError, ValueError, TimeoutError):
      pass
    except Exception:
      log.exception("asius.stream.write_failed")
    self.close(notify=True)
