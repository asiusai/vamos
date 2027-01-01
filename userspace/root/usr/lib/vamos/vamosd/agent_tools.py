"""Agent command execution and file RPCs for write-authorized peers.

All commands and file operations run as the device owner (`vamos`, /etc/sudoers.d/vamosd),
never as `vamosd`. Mutating operations and shell commands require the busy lock to be clear.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vamos.vamosd.program import program

# Owner command prefix. Tests override this to [] on hosts without a vamos user.
AS_OWNER: list[str] = ["sudo", "-n", "-H", "-u", "vamos"]

DEFAULT_TIMEOUT_MS = 30_000
MAX_TIMEOUT_MS = 120_000
MIN_TIMEOUT_MS = 100
DEFAULT_MAX_OUTPUT_BYTES = 32 * 1024
MAX_OUTPUT_BYTES = 128 * 1024
MAX_FILE_WRITE_BYTES = 128 * 1024
MAX_BG_COMMANDS = 8
BG_COMMAND_TTL_S = 30 * 60
BG_BUFFER_BYTES = 256 * 1024

_FILE_HELPER = r"""
import json, os, sys, tempfile
from pathlib import Path

req = json.loads(sys.stdin.read())
op = req["op"]

def resolve_path(raw: str) -> Path:
  if not isinstance(raw, str) or not raw or "\x00" in raw:
    raise ValueError("Invalid path")
  p = Path(raw).expanduser()
  if not p.is_absolute():
    base = Path("/data") if Path("/data").is_dir() else Path.home()
    p = base / p
  return p

if op == "list":
  p = resolve_path(req["path"])
  if not p.exists():
    raise FileNotFoundError(f"Path not found: {p}")
  if not p.is_dir():
    raise ValueError(f"Not a directory: {p}")
  limit = max(1, min(1000, int(req.get("maxEntries", 200))))
  offset = max(0, int(req.get("offset") or 0))
  names = sorted(os.listdir(p))
  total_entries = len(names)
  page = names[offset:offset + limit]
  truncated = offset + len(page) < total_entries
  entries = []
  for name in page:
    child = p / name
    try:
      st = child.lstat()
      if child.is_symlink():
        kind = "symlink"
      elif child.is_dir():
        kind = "dir"
      elif child.is_file():
        kind = "file"
      else:
        kind = "other"
      entries.append({"name": name, "type": kind, "size": int(st.st_size), "mtime": int(st.st_mtime)})
    except OSError:
      entries.append({"name": name, "type": "other", "size": 0, "mtime": 0})
  print(json.dumps({"path": str(p), "offset": offset, "totalEntries": total_entries, "entries": entries, "truncated": truncated}))

elif op == "read":
  p = resolve_path(req["path"])
  if not p.exists():
    raise FileNotFoundError(f"File not found: {p}")
  if not p.is_file():
    raise ValueError(f"Not a file: {p}")
  size = p.stat().st_size
  if size > 10 * 1024 * 1024:
    raise ValueError("File exceeds 10 MiB read limit")
  max_bytes = max(1024, min(131072, int(req.get("maxBytes", 65536))))
  start_line = max(1, int(req.get("startLine") or 1))
  end_line = req.get("endLine")
  if end_line is not None:
    end_line = int(end_line)
    if end_line < start_line:
      raise ValueError(f"end_line ({end_line}) must be >= start_line ({start_line})")
  raw = p.read_bytes()
  if b"\x00" in raw[:8192]:
    raise ValueError("File appears to be binary")
  text = raw.decode("utf-8", errors="replace")
  lines = text.splitlines(keepends=True)
  total_lines = len(lines)
  if total_lines == 0 or start_line > total_lines:
    print(json.dumps({
      "path": str(p),
      "content": "",
      "totalLines": total_lines,
      "startLine": 0,
      "endLine": 0,
      "size": int(size),
      "truncated": False,
    }))
    sys.exit(0)
  slice_end = min(total_lines, end_line) if end_line is not None else total_lines
  selected = lines[start_line - 1:slice_end]
  out_parts = []
  used = 0
  truncated = False
  actual_end = start_line - 1
  for idx, line in enumerate(selected, start=start_line):
    encoded = line.encode("utf-8")
    if used + len(encoded) > max_bytes:
      if not out_parts:
        out_parts.append(encoded[:max_bytes].decode("utf-8", errors="ignore"))
        actual_end = idx
      truncated = True
      break
    out_parts.append(line)
    used += len(encoded)
    actual_end = idx
  print(json.dumps({
    "path": str(p),
    "content": "".join(out_parts),
    "totalLines": total_lines,
    "startLine": start_line,
    "endLine": actual_end,
    "size": int(size),
    "truncated": truncated,
  }))

elif op == "write":
  p = resolve_path(req["path"])
  content = req["content"]
  data = content.encode("utf-8")
  if len(data) > 131072:
    raise ValueError("File content exceeds 128 KiB single-call limit")
  try:
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = p.stat().st_mode & 0o777 if p.exists() and not p.is_symlink() else 0o644
    fd, tmp = tempfile.mkstemp(prefix=".asius-write-", dir=str(p.parent))
  except PermissionError:
    raise PermissionError(f"Permission denied writing {p}") from None
  try:
    with os.fdopen(fd, "wb") as f:
      f.write(data)
      f.flush()
      os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, p)
  except PermissionError:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise PermissionError(f"Permission denied writing {p}") from None
  except Exception:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
  print(json.dumps({"path": str(p), "bytes": len(data)}))

elif op == "edit":
  p = resolve_path(req["path"])
  if not p.exists() or not p.is_file():
    raise FileNotFoundError(f"File not found: {p}")
  old_text = req["oldText"]
  new_text = req["newText"]
  replace_all = bool(req.get("replaceAll", False))
  if not old_text:
    raise ValueError("old_text must not be empty")
  if p.stat().st_size > 1024 * 1024:
    raise ValueError("File exceeds 1 MiB edit limit")
  raw = p.read_bytes()
  if b"\x00" in raw[:8192]:
    raise ValueError("Cannot edit a binary file")
  text = raw.decode("utf-8")
  count = text.count(old_text)
  if count == 0:
    raise ValueError("old_text not found in file")
  if count > 1 and not replace_all:
    raise ValueError(f"old_text matches {count} times; provide more context or set replace_all=true")
  updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
  data = updated.encode("utf-8")
  if len(data) > 1024 * 1024:
    raise ValueError("Edited file exceeds 1 MiB limit")
  mode = p.stat().st_mode & 0o777
  try:
    fd, tmp = tempfile.mkstemp(prefix=".asius-edit-", dir=str(p.parent))
  except PermissionError:
    raise PermissionError(f"Permission denied editing {p}") from None
  try:
    with os.fdopen(fd, "wb") as f:
      f.write(data)
      f.flush()
      os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, p)
  except PermissionError:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise PermissionError(f"Permission denied editing {p}") from None
  except Exception:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
  print(json.dumps({"path": str(p), "replacements": count if replace_all else 1}))

elif op == "search":
  p = resolve_path(req["path"])
  query = req["query"]
  if not query:
    raise ValueError("query must not be empty")
  limit = max(1, min(200, int(req.get("maxMatches", 100))))
  skip_dirs = {".git", "node_modules", ".venv", "__pycache__", ".cache"}
  matches = []
  truncated = False
  files = [p] if p.is_file() else []
  if p.is_dir():
    for root, dirs, filenames in os.walk(p):
      dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
      for fn in sorted(filenames):
        files.append(Path(root) / fn)
  elif not p.exists():
    raise FileNotFoundError(f"Path not found: {p}")
  for fp in files:
    if len(matches) >= limit:
      truncated = True
      break
    try:
      if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > 2 * 1024 * 1024:
        continue
      raw = fp.read_bytes()
      if b"\x00" in raw[:4096]:
        continue
      for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
        if query in line:
          matches.append({"path": str(fp), "line": lineno, "text": line[:400]})
          if len(matches) >= limit:
            truncated = True
            break
    except OSError:
      continue
  print(json.dumps({"path": str(p), "matches": matches, "truncated": truncated}))

else:
  raise ValueError(f"Unknown file operation: {op}")
"""


def _default_cwd() -> str:
  for candidate in ("/data", "/home/vamos", "/"):
    if os.path.isdir(candidate):
      return candidate
  return "/"


def _owner_command(*args: str) -> list[str]:
  if AS_OWNER:
    return [*AS_OWNER, "--", *args]
  return list(args)


def _owner_env() -> dict[str, str]:
  return {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "TERM": "dumb",
    "LANG": os.environ.get("LANG", "C.UTF-8"),
    **({"HOME": "/home/vamos"} if AS_OWNER else {"HOME": os.environ.get("HOME", "/")}),
  }


def _shell_command(workdir: str, command: str) -> list[str]:
  if AS_OWNER:
    return _owner_command("setsid", "-w", "bash", "-lc", f"cd -- {shlex.quote(workdir)} && {command}")
  return ["bash", "-lc", command]


def _descendant_pgids(root_pid: int) -> set[int]:
  children: dict[int, list[int]] = {}
  pgrps: dict[int, int] = {}
  try:
    entries = os.listdir("/proc")
  except OSError:
    return set()
  for name in entries:
    if not name.isdigit():
      continue
    pid = int(name)
    try:
      stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
      continue
    end = stat_text.rfind(")")
    if end < 0:
      continue
    fields = stat_text[end + 2:].split()
    if len(fields) < 3:
      continue
    try:
      ppid = int(fields[1])
      pgrp = int(fields[2])
    except ValueError:
      continue
    children.setdefault(ppid, []).append(pid)
    pgrps[pid] = pgrp
  root_pgrp = pgrps.get(root_pid, root_pid)
  own_pgrp = os.getpgrp()
  pgids: set[int] = set()
  stack = list(children.get(root_pid, ()))
  seen: set[int] = {root_pid}
  while stack:
    pid = stack.pop()
    if pid in seen:
      continue
    seen.add(pid)
    pgid = pgrps.get(pid, 0)
    if pgid > 1 and pgid != own_pgrp and pgid != root_pgrp:
      pgids.add(pgid)
    stack.extend(children.get(pid, ()))
  return pgids


def _signal_owner_pgid(pgid: int, sig: signal.Signals) -> None:
  if pgid <= 1:
    return
  sig_name = "KILL" if sig == signal.SIGKILL else "TERM"
  try:
    subprocess.run(
      _owner_command("kill", f"-{sig_name}", "--", f"-{pgid}"),
      env=_owner_env(),
      stdin=subprocess.DEVNULL,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=5,
      check=False,
    )
  except (OSError, subprocess.TimeoutExpired):
    pass


def _signal_process_group(process: subprocess.Popen, sig: signal.Signals, pgids: set[int] | None = None) -> set[int]:
  targets: set[int] = set()
  if AS_OWNER:
    targets = _descendant_pgids(process.pid)
    if pgids:
      targets |= pgids
    for pgid in sorted(targets or {process.pid}):
      _signal_owner_pgid(pgid, sig)
  try:
    os.killpg(process.pid, sig)
  except (ProcessLookupError, PermissionError):
    try:
      process.send_signal(sig)
    except (ProcessLookupError, PermissionError):
      pass
  return targets


def _kill_process_group(process: subprocess.Popen) -> None:
  seen_pgids = _signal_process_group(process, signal.SIGTERM)
  try:
    process.wait(timeout=1.0)
  except subprocess.TimeoutExpired:
    _signal_process_group(process, signal.SIGKILL, seen_pgids)
    try:
      process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
      pass


def _run_file_helper(payload: dict[str, Any]) -> dict[str, Any]:
  cmd = _owner_command("python3", "-c", _FILE_HELPER)
  result = subprocess.run(
    cmd,
    input=json.dumps(payload),
    text=True,
    capture_output=True,
    timeout=30,
    env=_owner_env(),
    check=False,
  )
  if result.returncode != 0:
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    message = lines[-1] if lines else f"File operation failed (exit {result.returncode})"
    raise ValueError(message)
  return json.loads(result.stdout)


def _bounded_read(stream, sink: bytearray, budget: list[int], lock: threading.Lock, flag: list[bool]) -> None:
  try:
    while True:
      chunk = stream.read(4096)
      if not chunk:
        break
      with lock:
        remaining = budget[0]
        if remaining > 0:
          take = chunk[:remaining]
          sink.extend(take)
          budget[0] -= len(take)
        if len(chunk) > remaining:
          flag[0] = True
  except OSError:
    pass
  finally:
    try:
      stream.close()
    except OSError:
      pass


def _validate_cwd(workdir: str) -> None:
  check = subprocess.run(
    _owner_command("test", "-d", workdir),
    env=_owner_env(),
    stdin=subprocess.DEVNULL,
    capture_output=True,
    timeout=5,
    check=False,
  )
  if check.returncode != 0:
    raise ValueError(f"Working directory not found: {workdir}")


def exec_command(command: str, cwd: str | None = None, timeout_ms: int | None = None, max_output_bytes: int | None = None) -> dict[str, Any]:
  program.require_idle()
  if not command.strip():
    raise ValueError("command must not be empty")
  timeout = max(MIN_TIMEOUT_MS, min(MAX_TIMEOUT_MS, DEFAULT_TIMEOUT_MS if timeout_ms is None else int(timeout_ms)))
  cap = max(1024, min(MAX_OUTPUT_BYTES, DEFAULT_MAX_OUTPUT_BYTES if max_output_bytes is None else int(max_output_bytes)))
  workdir = cwd or _default_cwd()
  if "\x00" in workdir or "\x00" in command:
    raise ValueError("Invalid null byte in command")
  _validate_cwd(workdir)
  shell_cmd = _shell_command(workdir, command)
  process = subprocess.Popen(
    shell_cmd,
    cwd=None if AS_OWNER else workdir,
    env=_owner_env(),
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    bufsize=0,
    start_new_session=True,
  )
  out_buf = bytearray()
  err_buf = bytearray()
  budget = [cap]
  buf_lock = threading.Lock()
  truncated = [False]
  t_out = threading.Thread(target=_bounded_read, args=(process.stdout, out_buf, budget, buf_lock, truncated), daemon=True)
  t_err = threading.Thread(target=_bounded_read, args=(process.stderr, err_buf, budget, buf_lock, truncated), daemon=True)
  t_out.start()
  t_err.start()
  deadline = time.monotonic() + timeout / 1000.0
  timed_out = False
  busy_killed = False
  while process.poll() is None:
    if program.busy() is not None:
      busy_killed = True
      _kill_process_group(process)
      break
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      timed_out = True
      _kill_process_group(process)
      break
    time.sleep(min(0.05, remaining))
  t_out.join(timeout=1.0)
  t_err.join(timeout=1.0)
  if busy_killed:
    program.require_idle()
  return {
    "exitCode": process.returncode,
    "stdout": out_buf.decode("utf-8", errors="replace"),
    "stderr": err_buf.decode("utf-8", errors="replace"),
    "timedOut": timed_out,
    "truncated": truncated[0],
  }


@dataclass
class _BgCommand:
  session_id: str
  owner: str
  process: subprocess.Popen
  started_at: float
  stdout: deque[bytes] = field(default_factory=deque)
  stderr: deque[bytes] = field(default_factory=deque)
  stdout_bytes: int = 0
  stderr_bytes: int = 0
  truncated: bool = False
  lock: threading.Lock = field(default_factory=threading.Lock)


class CommandManager:
  def __init__(self):
    self._lock = threading.Lock()
    self._sessions: dict[str, _BgCommand] = {}

  def _pump(self, session: _BgCommand, stream, is_stderr: bool) -> None:
    try:
      while True:
        chunk = stream.read(4096)
        if not chunk:
          break
        with session.lock:
          if is_stderr:
            if session.stderr_bytes + len(chunk) <= BG_BUFFER_BYTES:
              session.stderr.append(chunk)
              session.stderr_bytes += len(chunk)
            else:
              session.truncated = True
          else:
            if session.stdout_bytes + len(chunk) <= BG_BUFFER_BYTES:
              session.stdout.append(chunk)
              session.stdout_bytes += len(chunk)
            else:
              session.truncated = True
    except OSError:
      pass
    finally:
      try:
        stream.close()
      except OSError:
        pass

  def _reap_locked(self) -> None:
    now = time.monotonic()
    busy = program.busy() is not None
    expired = [
      sid for sid, session in self._sessions.items()
      if (busy and session.process.poll() is None) or (now - session.started_at > BG_COMMAND_TTL_S)
    ]
    for sid in expired:
      session = self._sessions.pop(sid)
      if session.process.poll() is None:
        _kill_process_group(session.process)

  def start(self, owner: str, command: str, cwd: str | None = None) -> dict[str, Any]:
    program.require_idle()
    if not command.strip():
      raise ValueError("command must not be empty")
    workdir = cwd or _default_cwd()
    if "\x00" in workdir or "\x00" in command:
      raise ValueError("Invalid null byte in command")
    _validate_cwd(workdir)
    with self._lock:
      self._reap_locked()
      running = sum(1 for s in self._sessions.values() if s.process.poll() is None)
      if running >= MAX_BG_COMMANDS:
        raise ValueError("Too many running background commands")
      session_id = secrets.token_hex(12)
      shell_cmd = _shell_command(workdir, command)
      process = subprocess.Popen(
        shell_cmd,
        cwd=None if AS_OWNER else workdir,
        env=_owner_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
      )
      session = _BgCommand(session_id=session_id, owner=owner, process=process, started_at=time.monotonic())
      self._sessions[session_id] = session
    threading.Thread(target=self._pump, args=(session, process.stdout, False), daemon=True).start()
    threading.Thread(target=self._pump, args=(session, process.stderr, True), daemon=True).start()
    return {"sessionId": session_id}

  def poll(self, owner: str, session_id: str, max_bytes: int | None = None) -> dict[str, Any]:
    cap = max(1024, min(MAX_OUTPUT_BYTES, DEFAULT_MAX_OUTPUT_BYTES if max_bytes is None else int(max_bytes)))
    with self._lock:
      self._reap_locked()
      session = self._sessions.get(session_id)
      if session is None or session.owner != owner:
        raise ValueError("Unknown command session")
      code = session.process.poll()
      running = code is None
      with session.lock:
        out_data, out_more = _drain(session.stdout, cap)
        session.stdout_bytes -= len(out_data)
        err_cap = max(0, cap - len(out_data))
        err_data, err_more = _drain(session.stderr, err_cap)
        session.stderr_bytes -= len(err_data)
        truncated = session.truncated or out_more or err_more
        session.truncated = False
        done = not running and not session.stdout and not session.stderr
      if done:
        self._sessions.pop(session_id, None)
    return {
      "sessionId": session_id,
      "running": running,
      "exitCode": code,
      "stdout": out_data.decode("utf-8", errors="replace"),
      "stderr": err_data.decode("utf-8", errors="replace"),
      "truncated": truncated,
    }

  def stop(self, owner: str, session_id: str) -> dict[str, Any]:
    with self._lock:
      session = self._sessions.get(session_id)
      if session is None or session.owner != owner:
        raise ValueError("Unknown command session")
      self._sessions.pop(session_id, None)
    was_running = session.process.poll() is None
    if was_running:
      _kill_process_group(session.process)
    with session.lock:
      out_data, out_more = _drain(session.stdout, DEFAULT_MAX_OUTPUT_BYTES)
      session.stdout_bytes -= len(out_data)
      err_cap = max(0, DEFAULT_MAX_OUTPUT_BYTES - len(out_data))
      err_data, err_more = _drain(session.stderr, err_cap)
      session.stderr_bytes -= len(err_data)
      truncated = session.truncated or out_more or err_more
    return {
      "sessionId": session_id,
      "stopped": was_running,
      "exitCode": session.process.poll(),
      "stdout": out_data.decode("utf-8", errors="replace"),
      "stderr": err_data.decode("utf-8", errors="replace"),
      "truncated": truncated,
    }

  def close_owner(self, owner: str) -> None:
    with self._lock:
      matches = [self._sessions.pop(sid) for sid, s in list(self._sessions.items()) if s.owner == owner]
    for session in matches:
      if session.process.poll() is None:
        _kill_process_group(session.process)

  def has_sessions(self) -> bool:
    return bool(self._sessions)

  def reap(self) -> None:
    if not self._sessions:
      return
    with self._lock:
      self._reap_locked()

  def close_unauthorized(self, is_allowed) -> None:
    if not self._sessions:
      return
    with self._lock:
      matches = [self._sessions.pop(sid) for sid, s in list(self._sessions.items()) if not is_allowed(s.owner)]
    for session in matches:
      if session.process.poll() is None:
        _kill_process_group(session.process)

  def close_all(self) -> None:
    with self._lock:
      sessions = list(self._sessions.values())
      self._sessions.clear()
    for session in sessions:
      if session.process.poll() is None:
        _kill_process_group(session.process)


def _drain(queue: deque[bytes], cap: int) -> tuple[bytes, bool]:
  chunks: list[bytes] = []
  total = 0
  more = False
  while queue:
    head = queue[0]
    if total + len(head) <= cap:
      chunks.append(queue.popleft())
      total += len(head)
    else:
      remaining = cap - total
      if remaining > 0:
        chunks.append(head[:remaining])
        queue[0] = head[remaining:]
      more = True
      break
  return b"".join(chunks), more


commands = CommandManager()


def watch_commands(stop: threading.Event, is_allowed, interval_s: float = 1.0) -> None:
  """Periodically kill background commands whose owner lost write permission, expired, or hit busy/TTL."""
  while not stop.wait(interval_s):
    if commands.has_sessions():
      commands.close_unauthorized(is_allowed)
      commands.reap()


def list_files(path: str, max_entries: int | None = None, offset: int | None = None) -> dict[str, Any]:
  return _run_file_helper({
    "op": "list",
    "path": path,
    "maxEntries": 200 if max_entries is None else int(max_entries),
    "offset": 0 if offset is None else int(offset),
  })


def read_file(path: str, start_line: int | None = None, end_line: int | None = None, max_bytes: int | None = None) -> dict[str, Any]:
  return _run_file_helper({
    "op": "read",
    "path": path,
    "startLine": 1 if start_line is None else int(start_line),
    "endLine": None if end_line is None else int(end_line),
    "maxBytes": 65536 if max_bytes is None else int(max_bytes),
  })


def write_file(path: str, content: str) -> dict[str, Any]:
  program.require_idle()
  if len(content.encode("utf-8")) > MAX_FILE_WRITE_BYTES:
    raise ValueError("File content exceeds 128 KiB single-call limit")
  return _run_file_helper({"op": "write", "path": path, "content": content})


def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> dict[str, Any]:
  program.require_idle()
  return _run_file_helper({"op": "edit", "path": path, "oldText": old_text, "newText": new_text, "replaceAll": bool(replace_all)})


def search_files(path: str, query: str, max_matches: int | None = None) -> dict[str, Any]:
  return _run_file_helper({"op": "search", "path": path, "query": query, "maxMatches": 100 if max_matches is None else int(max_matches)})
