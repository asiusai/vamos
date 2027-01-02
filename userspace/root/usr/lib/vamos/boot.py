#!/usr/bin/env python3
from __future__ import annotations

import argparse
import array
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Sequence


def check_resources_healthy() -> None:
  result = subprocess.run(["/usr/bin/vamos-resources", "health"], capture_output=True, text=True)
  if result.returncode != 0:
    detail = (result.stderr or result.stdout).strip() or f"exit status {result.returncode}"
    raise RuntimeError(detail)


HEALTHY_MARKER = Path("/run/vamos-boot-healthy")
STAGE1_MARKER = Path("/run/vamos-stage1-ready")
TRIAL_MARKER = Path("/run/vamos-trial-boot")
WATCHDOG_DEVICE = Path("/dev/watchdog0")
WATCHDOG_DISARMED_MARKER = Path("/run/vamos-watchdog-disarmed")
WATCHDOG_LOG = Path("/run/vamos-watchdog.log")
WATCHDOG_PID_FILE = Path("/run/vamos-watchdog.pid")
WATCHDOG_READY_MARKER = Path("/run/vamos-watchdog-ready")
BOOTSTATUS_FILE = Path("/run/vamos-watchdog-bootstatus")
BOOT_STATE_ASYNC = Path("/run/vamos-boot-state-async")
BOOT_STATE_READY = Path("/run/vamos-boot-state-ready")


def cmdline() -> str:
  try:
    return Path("/proc/cmdline").read_text(encoding="utf-8", errors="replace")
  except OSError:
    return ""


def _update():
  from vamos import update
  return update


def _bootdiag():
  from vamos import bootdiag
  return bootdiag


def commit_boot(*args, **kwargs):
  return _update().commit_boot(*args, **kwargs)


def current_slot(*args, **kwargs):
  return _update().current_slot(*args, **kwargs)


def load_state(*args, **kwargs):
  return _update().load_state(*args, **kwargs)


def rollback_boot(*args, **kwargs):
  return _update().rollback_boot(*args, **kwargs)


def save_state(*args, **kwargs):
  return _update().save_state(*args, **kwargs)


def _update_error(message: str) -> Exception:
  return _update().UpdateError(message)


WDIOC_SETTIMEOUT = (3 << 30) | (4 << 16) | (ord("W") << 8) | 6
WDIOC_GETBOOTSTATUS = (2 << 30) | (4 << 16) | (ord("W") << 8) | 2
WATCHDOG_TIMEOUT = 30
BOOT_HEALTH_DEADLINE = 180
# The built-in QCOM driver can defer probing until its clock provider is ready.
# The kernel services the inherited timer for at most 45 seconds before open.
WATCHDOG_START_DEADLINE = 30
WATCHDOG_STOP_DEADLINE = 10
WATCHDOG_PET_INTERVAL = 5.0
WATCHDOG_POLL_INTERVAL = 0.2
VERSION_FILE = Path("/VERSION")


def is_trial_boot() -> bool:
  return "vamos.trial=1" in cmdline().split()


def spawn_watchdog() -> int:
  """Continue as the watchdog in a forked child. Return the child's process ID."""
  pid = os.fork()
  if pid:
    return pid
  # The child keeps the loaded interpreter. A second Python start cost 0.3 s of
  # boot time before stage 1 could continue.
  status = 1
  try:
    # Stage 1 runs on the big cores. The watchdog stays, so it gets all CPUs.
    with contextlib.suppress(OSError):
      os.sched_setaffinity(0, range(os.cpu_count() or 1))
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for descriptor in (0, 1, 2):
      os.dup2(null, descriptor)
    for name in os.listdir("/proc/self/fd"):
      if int(name) > 2:
        with contextlib.suppress(OSError):
          os.close(int(name))
    watchdog()
    status = 0
  finally:
    os._exit(status)


def watchdog_exited(pid: int) -> bool:
  finished, _status = os.waitpid(pid, os.WNOHANG)
  return finished == pid


def start_watchdog() -> None:
  if not is_trial_boot() and "vamos.watchdog=1" not in cmdline().split():
    return
  if is_trial_boot():
    TRIAL_MARKER.touch()
  WATCHDOG_PID_FILE.unlink(missing_ok=True)
  WATCHDOG_READY_MARKER.unlink(missing_ok=True)
  WATCHDOG_DISARMED_MARKER.unlink(missing_ok=True)
  WATCHDOG_LOG.write_text("boot watchdog launcher starting\n")
  pid = spawn_watchdog()
  with WATCHDOG_LOG.open("a") as output:
    output.write(f"boot watchdog child {pid} launched\n")
  deadline = time.monotonic() + WATCHDOG_START_DEADLINE
  while time.monotonic() < deadline:
    if watchdog_exited(pid):
      raise _update_error(f"boot watchdog exited during startup; see {WATCHDOG_LOG}")
    if WATCHDOG_READY_MARKER.exists():
      return
    time.sleep(0.005)
  with WATCHDOG_LOG.open("a") as output:
    output.write(f"boot watchdog child {pid} did not become ready\n")
    for detail in ("status", "wchan", "cmdline"):
      with contextlib.suppress(OSError):
        value = Path(f"/proc/{pid}/{detail}").read_text(errors="replace")
        output.write(f"/proc/{pid}/{detail}:\n{value}\n")
  with contextlib.suppress(ProcessLookupError):
    os.kill(pid, signal.SIGTERM)
  stop = time.monotonic() + 5
  while time.monotonic() < stop and not watchdog_exited(pid):
    time.sleep(0.005)
  raise _update_error(f"boot watchdog did not become ready; see {WATCHDOG_LOG}")


def watchdog() -> None:
  with WATCHDOG_LOG.open("a") as output:
    output.write("boot watchdog starting\n")
  try:
    deadline = time.monotonic() + BOOT_HEALTH_DEADLINE
    open_deadline = time.monotonic() + WATCHDOG_START_DEADLINE
    while True:
      try:
        fd = os.open(WATCHDOG_DEVICE, os.O_WRONLY)
        break
      except OSError:
        if time.monotonic() >= open_deadline:
          raise
        time.sleep(0.005)
    timeout = array.array("i", [WATCHDOG_TIMEOUT])
    fcntl.ioctl(fd, WDIOC_SETTIMEOUT, timeout, True)
    bootstatus = array.array("i", [0])
    fcntl.ioctl(fd, WDIOC_GETBOOTSTATUS, bootstatus, True)
    bootstatus_path = sys.modules["vamos.bootdiag"].BOOTSTATUS if "vamos.bootdiag" in sys.modules else BOOTSTATUS_FILE
    bootstatus_path.write_text(f"{bootstatus[0]}\n")
    WATCHDOG_PID_FILE.write_text(f"{os.getpid()}\n")
    WATCHDOG_READY_MARKER.touch()
    last_pet = 0.0
    while True:
      if HEALTHY_MARKER.exists():
        os.write(fd, b"V")
        os.close(fd)
        fd = -1
        WATCHDOG_DISARMED_MARKER.touch()
        WATCHDOG_LOG.write_text("boot healthy; watchdog disarmed\n")
        return
      now = time.monotonic()
      if now >= deadline:
        with WATCHDOG_LOG.open("a") as output:
          output.write("boot health deadline expired; waiting for hardware reset\n")
        while True:
          time.sleep(WATCHDOG_TIMEOUT * 2)
      if now - last_pet >= WATCHDOG_PET_INTERVAL:
        os.write(fd, b"\0")
        last_pet = now
      time.sleep(WATCHDOG_POLL_INTERVAL)
  except Exception as exc:
    with WATCHDOG_LOG.open("a") as output:
      output.write(f"boot watchdog failed: {type(exc).__name__}: {exc}\n")
    raise
  finally:
    if "fd" in locals() and fd >= 0:
      with contextlib.suppress(OSError):
        os.close(fd)
    WATCHDOG_READY_MARKER.unlink(missing_ok=True)
    WATCHDOG_PID_FILE.unlink(missing_ok=True)


def reconcile() -> None:
  state = load_state()
  state_name = state.get("state")
  target = state.get("target_slot")
  if state_name not in ("ready", "booting") or target not in ("a", "b"):
    return
  active = current_slot()
  if is_trial_boot() and active == target:
    state["state"] = "booting"
    state["phase"] = "booting"
    state["boot_attempts"] = int(state.get("boot_attempts", 0)) + 1
    state["boot_started_at"] = int(time.time())
    save_state(state, "trial-booted")
    return

  if active != target:
    rollback_boot(active, target)
    state["state"] = "rolled_back"
    state["phase"] = "rolled_back"
    state["rolled_back_at"] = int(time.time())
    state["error"] = "trial slot did not commit before fallback boot"
    save_state(state, "rolled-back")


def stage1_state() -> None:
  """Record userspace boot stage and reconcile trial state.

  On non-trial boots, run in a forked child so importing vamos.update and
  syncing ESP/userdata diagnostics do not stall runit stage 1.
  """
  if is_trial_boot():
    _bootdiag().diagnose("userspace")
    reconcile()
    BOOT_STATE_READY.touch()
    return
  BOOT_STATE_READY.unlink(missing_ok=True)
  BOOT_STATE_ASYNC.touch()
  pid = os.fork()
  if pid:
    return
  status = 1
  try:
    with contextlib.suppress(OSError):
      os.sched_setaffinity(0, range(os.cpu_count() or 1))
    for name in os.listdir("/proc/self/fd"):
      if int(name) > 2:
        with contextlib.suppress(OSError):
          os.close(int(name))
    for step in (lambda: _bootdiag().diagnose("userspace"), reconcile):
      try:
        step()
      except Exception as exc:
        print(f"vamos-boot: ERROR: stage1-state: {exc}", file=sys.stderr, flush=True)
    status = 0
  finally:
    with contextlib.suppress(OSError):
      BOOT_STATE_READY.touch()
    os._exit(status)


def commit() -> None:
  trial = TRIAL_MARKER.exists() or is_trial_boot()
  watchdog_required = trial or "vamos.watchdog=1" in cmdline().split()
  if watchdog_required and not WATCHDOG_READY_MARKER.exists():
    raise _update_error("boot watchdog is not ready")
  if not STAGE1_MARKER.exists():
    raise _update_error("runit stage 1 did not complete")
  if not os.path.ismount("/data"):
    raise _update_error("persistent userdata is not mounted")
  try:
    check_resources_healthy()
  except (OSError, RuntimeError) as exc:
    raise _update_error(f"resource policy is not healthy: {exc}") from exc

  if trial:
    state = load_state()
    active = current_slot()
    target = state.get("target_slot")
    previous = state.get("active_slot")
    if state.get("state") != "booting" or target != active or previous not in ("a", "b"):
      raise _update_error("trial state does not match the running slot")

    version = str(state.get("version", ""))
    actual_version = VERSION_FILE.read_text().strip()
    if version not in ("", "unspecified") and version != actual_version:
      raise _update_error(f"running OS version {actual_version!r} does not match update {version!r}")

  if watchdog_required:
    try:
      watchdog_pid = int(WATCHDOG_PID_FILE.read_text())
      os.kill(watchdog_pid, 0)
    except (FileNotFoundError, ValueError, ProcessLookupError) as exc:
      raise _update_error("boot watchdog process is not running") from exc

  # Keep the timer armed while persisting health. An I/O failure here must
  # still reset an uncommitted trial instead of leaving it stuck indefinitely.
  if BOOT_STATE_ASYNC.exists():
    wait_deadline = time.monotonic() + 5.0
    while time.monotonic() < wait_deadline and not BOOT_STATE_READY.exists():
      time.sleep(0.01)
  _bootdiag().diagnose("healthy")
  HEALTHY_MARKER.touch()
  if not watchdog_required:
    return

  deadline = time.monotonic() + WATCHDOG_STOP_DEADLINE
  while time.monotonic() < deadline and not WATCHDOG_DISARMED_MARKER.exists():
    time.sleep(0.05)
  if not WATCHDOG_DISARMED_MARKER.exists():
    HEALTHY_MARKER.unlink(missing_ok=True)
    raise _update_error("boot watchdog did not disarm")

  if not trial:
    return

  try:
    boot_generation = commit_boot(active, previous)
  except Exception:
    rollback_boot(previous, active)
    subprocess.run(["reboot", "-f"], check=False)
    raise
  state.update({
    "state": "committed",
    "phase": "committed",
    "progress": 100,
    "committed_at": int(time.time()),
    "previous_slot": previous,
    "active_slot": active,
    "boot_generation": boot_generation,
  })
  save_state(state, "committed")
  TRIAL_MARKER.unlink(missing_ok=True)
  os.sync()


def main(argv: Sequence[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="vamOS boot supervision and diagnostics")
  # Several commands share one interpreter start: each start costs boot time.
  parser.add_argument("command", nargs="+",
                      choices=("early", "watchdog", "diagnose", "stage1-state", "status", "reconcile", "commit"))
  args = parser.parse_args(argv)
  result = 0
  for command in args.command:
    try:
      if command == "early":
        start_watchdog()
      elif command == "watchdog":
        watchdog()
      elif command == "diagnose":
        _bootdiag().diagnose("userspace")
      elif command == "stage1-state":
        stage1_state()
      elif command == "status":
        print(json.dumps(_bootdiag().status(), indent=2))
      elif command == "reconcile":
        reconcile()
      elif command == "commit":
        commit()
    except Exception as exc:
      print(f"vamos-boot: ERROR: {command}: {exc}", file=sys.stderr)
      result = 1
  return result


if __name__ == "__main__":
  raise SystemExit(main())
