"""App terminal: a login shell of the owner as a byte stream ("terminal" events, stream.py). Write role only.

The terminal and remote SSH (remote_ssh.py) use the same stream messages and flow control.
"""
import contextlib
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import termios
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from vamos.vamosd.program import program
from vamos.vamosd.relayd import app_permissions
from vamos.vamosd.settings import Settings
from vamos.vamosd.stream import TERMINAL, Stream

SESSION_TIMEOUT_SECONDS = 30 * 60
# A login shell of the owner (/etc/sudoers.d/vamosd). setsid -c makes the PTY its controlling terminal (job control).
OWNER_SHELL = ("/usr/bin/setsid", "-c", "sudo", "-n", "-u", "vamos", "-i")
Send = Callable[[str, dict[str, Any]], None]
# Open sessions of every manager (relay and Bluetooth). AppTerminalEnabled is true while one is open.
_open_sessions: set[int] = set()
_open_lock = threading.Lock()


@dataclass
class TerminalSession:
  stream: Stream
  fd: int
  process: subprocess.Popen
  identity: str
  timeout: threading.Timer


def _size(value: Any, default: int) -> int:
  try:
    return max(1, min(500, int(value)))
  except (TypeError, ValueError):
    return default


def _pty_io(fd: int, process: subprocess.Popen):
  """read, write, resize, and close for a PTY. A lock keeps reads and writes off a closed (and reused) descriptor."""
  lock = threading.Lock()
  state = {"closed": False}

  def read(size: int) -> bytes | None:
    if not select.select([fd], [], [], 0.25)[0]:
      return None
    with lock:
      if state["closed"]:
        return b""
      try:
        return os.read(fd, size)
      except BlockingIOError:
        return None
      except OSError:
        return b""  # EIO: the shell exited

  def write(data: bytes) -> None:
    view = memoryview(data)
    while view:
      with lock:
        if state["closed"]:
          raise ValueError("terminal session closed")
        try:
          view = view[os.write(fd, view):]
          continue
        except BlockingIOError:
          pass
      select.select([], [fd], [], 1.0)

  def resize(cols: Any, rows: Any) -> None:
    with lock:
      if not state["closed"]:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", _size(rows, 24), _size(cols, 80), 0, 0))

  def close() -> int | None:
    with lock:
      if not state["closed"]:
        state["closed"] = True
        with contextlib.suppress(OSError):
          os.close(fd)
    def kill(sig: int) -> None:
      try:
        os.killpg(process.pid, sig)
      except ProcessLookupError:  # before setsid made the group
        with contextlib.suppress(ProcessLookupError):
          process.send_signal(sig)
    if process.poll() is None:
      kill(signal.SIGTERM)
      try:
        process.wait(timeout=1)
      except subprocess.TimeoutExpired:
        kill(signal.SIGKILL)
        process.wait(timeout=1)
    return process.poll()
  return read, write, resize, close


class TerminalManager:
  def __init__(self, send: Send, params=None, is_allowed: Callable[[str], bool] | None = None):
    self.send = send
    self.params = params if params is not None else Settings()
    self.is_allowed = is_allowed if is_allowed is not None else (lambda identity: bool((app_permissions(identity) or {}).get("write")))
    self.sessions: dict[str, TerminalSession] = {}
    self.resizers: dict[str, Callable[[Any, Any], None]] = {}
    self.lock = threading.Lock()

  def _send(self, peer: str, payload: dict[str, Any]) -> None:
    self.send(peer, {"type": "event", "name": "terminal", "payload": payload})

  def _spawn(self, cols: Any, rows: Any) -> tuple[int, subprocess.Popen]:
    # The terminal is an owner shell (user vamos, with sudo), never an agent or program shell.
    env = {"PATH": "/usr/bin:/bin", "TERM": "xterm-256color", "LANG": os.environ.get("LANG", "C.UTF-8")}
    master_fd, slave_fd = pty.openpty()
    os.set_blocking(master_fd, False)
    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", _size(rows, 24), _size(cols, 80), 0, 0))
    try:
      process = subprocess.Popen([*OWNER_SHELL], cwd="/", env=env, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd, close_fds=True)
      return master_fd, process
    except Exception:
      os.close(master_fd)
      raise
    finally:
      os.close(slave_fd)

  def _allowed(self, identity: str) -> bool:
    return self.params.get_bool("AppTerminalEnabled") and program.busy() is None and self.is_allowed(identity)

  def _forget(self, peer: str, session: TerminalSession) -> None:
    with self.lock:
      if self.sessions.get(peer) is session:
        self.sessions.pop(peer)
        self.resizers.pop(peer, None)
    session.timeout.cancel()
    with _open_lock:
      _open_sessions.discard(id(session))
      if not _open_sessions:
        with contextlib.suppress(OSError):
          self.params.put_bool("AppTerminalEnabled", False)

  def _open(self, peer: str, session_id: str, cols: Any, rows: Any, identity: str) -> None:
    with self.lock:
      if not self.is_allowed(identity):
        raise PermissionError("This app's role does not allow terminal access")
      if peer in self.sessions:
        raise ValueError("terminal session limit reached")
      program.require_idle()
      fd, process = self._spawn(cols, rows)
      read, write, resize, close = _pty_io(fd, process)
      session: TerminalSession | None = None

      def on_close() -> None:
        if session is not None:
          self._forget(peer, session)
      stream = Stream(session_id, TERMINAL, lambda payload: self._send(peer, payload), read, write, close,
                      on_close=on_close, keep_open=lambda: self._allowed(identity))
      timer = threading.Timer(SESSION_TIMEOUT_SECONDS, lambda: stream.close(notify=True))
      timer.daemon = True
      session = TerminalSession(stream, fd, process, identity, timer)
      try:
        with _open_lock:
          self.params.put_bool("AppTerminalEnabled", True)
          _open_sessions.add(id(session))
      except Exception:
        close()
        raise
      self.sessions[peer] = session
      self.resizers[peer] = resize
    timer.start()
    stream.send("opened")
    stream.start()

  def close_peer(self, peer: str) -> None:
    with self.lock:
      session = self.sessions.get(peer)
    if session is not None:
      session.stream.close()

  def close_identity(self, identity: str) -> None:
    with self.lock:
      matches = [session for session in self.sessions.values() if session.identity == identity]
    for session in matches:
      session.stream.close()

  def close_all(self) -> None:
    with self.lock:
      sessions = list(self.sessions.values())
    for session in sessions:
      session.stream.close()

  def handle(self, peer: str, payload: Any, identity: str | None = None) -> None:
    if not isinstance(payload, dict):
      raise ValueError("terminal payload must be an object")
    action, session_id = payload.get("action"), payload.get("sessionId")
    if not isinstance(session_id, str) or not 1 <= len(session_id) <= 64 or not all(c.isalnum() or c in "_-" for c in session_id):
      raise ValueError("invalid terminal session ID")
    identity = peer if identity is None else identity
    try:
      if action == "open":
        return self._open(peer, session_id, payload.get("cols"), payload.get("rows"), identity)
      with self.lock:
        session = self.sessions.get(peer)
        resize = self.resizers.get(peer)
      if session is None or session.stream.session_id != session_id:
        raise ValueError("terminal session not found")
      if action == "close":
        session.stream.close()
        return
      if not self.is_allowed(session.identity):
        session.stream.close()
        raise PermissionError("This app's role does not allow terminal access")
      if program.busy() is not None:
        session.stream.close()
        raise PermissionError(f"Device is busy: {program.busy()}. The terminal session was closed.")
      if action in ("data", "ack"):
        try:
          session.stream.data(payload.get("data")) if action == "data" else session.stream.ack(payload.get("bytes"))
        except ValueError:
          session.stream.close(notify=True)
          raise
      elif action == "resize" and resize is not None:
        resize(payload.get("cols"), payload.get("rows"))
      elif action != "ping":
        raise ValueError("unknown terminal action")
    except Exception as error:
      self._send(peer, {"action": "error", "sessionId": session_id, "error": str(error)})
