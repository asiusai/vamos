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

from vamos import bootdiag, resources

from vamos.update import (
  HEALTHY_MARKER,
  STAGE1_MARKER,
  TRIAL_MARKER,
  WATCHDOG_DEVICE,
  WATCHDOG_DISARMED_MARKER,
  WATCHDOG_LOG,
  WATCHDOG_PID_FILE,
  WATCHDOG_READY_MARKER,
  UpdateError,
  cmdline,
  commit_boot,
  current_slot,
  load_state,
  rollback_boot,
  save_state,
)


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
      raise UpdateError(f"boot watchdog exited during startup; see {WATCHDOG_LOG}")
    if WATCHDOG_READY_MARKER.exists():
      return
    time.sleep(0.05)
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
    time.sleep(0.05)
  raise UpdateError(f"boot watchdog did not become ready; see {WATCHDOG_LOG}")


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
        time.sleep(0.05)
    timeout = array.array("i", [WATCHDOG_TIMEOUT])
    fcntl.ioctl(fd, WDIOC_SETTIMEOUT, timeout, True)
    bootstatus = array.array("i", [0])
    fcntl.ioctl(fd, WDIOC_GETBOOTSTATUS, bootstatus, True)
    bootdiag.BOOTSTATUS.write_text(f"{bootstatus[0]}\n")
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


def commit() -> None:
  trial = TRIAL_MARKER.exists() or is_trial_boot()
  watchdog_required = trial or "vamos.watchdog=1" in cmdline().split()
  if watchdog_required and not WATCHDOG_READY_MARKER.exists():
    raise UpdateError("boot watchdog is not ready")
  if not STAGE1_MARKER.exists():
    raise UpdateError("runit stage 1 did not complete")
  if not os.path.ismount("/data"):
    raise UpdateError("persistent userdata is not mounted")
  try:
    resources.healthy()
  except (OSError, RuntimeError) as exc:
    raise UpdateError(f"resource policy is not healthy: {exc}") from exc

  if trial:
    state = load_state()
    active = current_slot()
    target = state.get("target_slot")
    previous = state.get("active_slot")
    if state.get("state") != "booting" or target != active or previous not in ("a", "b"):
      raise UpdateError("trial state does not match the running slot")

    version = str(state.get("version", ""))
    actual_version = VERSION_FILE.read_text().strip()
    if version not in ("", "unspecified") and version != actual_version:
      raise UpdateError(f"running OS version {actual_version!r} does not match update {version!r}")

  if watchdog_required:
    try:
      watchdog_pid = int(WATCHDOG_PID_FILE.read_text())
      os.kill(watchdog_pid, 0)
    except (FileNotFoundError, ValueError, ProcessLookupError) as exc:
      raise UpdateError("boot watchdog process is not running") from exc

  # Keep the timer armed while persisting health. An I/O failure here must
  # still reset an uncommitted trial instead of leaving it stuck indefinitely.
  bootdiag.diagnose("healthy")
  HEALTHY_MARKER.touch()
  if not watchdog_required:
    return

  deadline = time.monotonic() + WATCHDOG_STOP_DEADLINE
  while time.monotonic() < deadline and not WATCHDOG_DISARMED_MARKER.exists():
    time.sleep(0.05)
  if not WATCHDOG_DISARMED_MARKER.exists():
    HEALTHY_MARKER.unlink(missing_ok=True)
    raise UpdateError("boot watchdog did not disarm")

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
                      choices=("early", "watchdog", "diagnose", "status", "reconcile", "commit"))
  args = parser.parse_args(argv)
  result = 0
  for command in args.command:
    try:
      if command == "early":
        start_watchdog()
      elif command == "watchdog":
        watchdog()
      elif command == "diagnose":
        bootdiag.diagnose("userspace")
      elif command == "status":
        print(json.dumps(bootdiag.status(), indent=2))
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
