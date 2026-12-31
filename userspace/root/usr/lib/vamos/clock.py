"""Persistent clock floor and forward-only runtime synchronization."""
import argparse
import contextlib
import ctypes
import fcntl
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

STATE = Path('/data/vamos/clock/state.json')
RUNTIME = Path('/run/vamos-clock.json')
SYNCED = Path('/run/vamos-time-synced')
CHECKPOINTED = Path('/run/vamos-clock-checkpointed')
BUILD = Path('/etc/vamos-build-time')
BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
TEN_YEARS = 315576000
MAX_APP_CHECKPOINT_JUMP = 86400
NTS_RETRY_BACKOFF = (2, 5, 15, 30)
_LIBC = None


def _libc():
  global _LIBC
  if _LIBC is None:
    _LIBC = ctypes.CDLL(None, use_errno=True)
  return _LIBC


def read_json(path):
  try:
    value = json.loads(path.read_text())
    return value if isinstance(value, dict) else {}
  except (OSError, ValueError):
    return {}


def atomic_json(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  temp = path.with_suffix('.tmp')
  persist_sync = not str(path).startswith('/run/')
  with temp.open('w') as f:
    json.dump(value, f)
    f.flush()
    if persist_sync:
      os.fsync(f.fileno())
  os.replace(temp, path)
  if persist_sync:
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
      os.fsync(fd)
    finally:
      os.close(fd)


@contextlib.contextmanager
def locked():
  with open('/run/vamos-clock.lock', 'w') as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    yield


def valid_epoch(value, build):
  return isinstance(value, (float, int)) and math.isfinite(value) and build <= value <= build + TEN_YEARS


def boot_floor(build, saved):
  """Recover without trusting any clock value supplied by the board."""
  return max(value for value in (build, saved) if valid_epoch(value, build))


def slew(seconds):
  # adjtime slows/speeds CLOCK_REALTIME without ever stepping it backwards.
  # Bound each adjustment for libc's timeval range; subsequent polls continue it.
  class Timeval(ctypes.Structure):
    _fields_ = [('tv_sec', ctypes.c_long), ('tv_usec', ctypes.c_long)]
  delta = max(-2000.0, min(2000.0, seconds))
  whole = math.trunc(delta)
  value = Timeval(whole, math.trunc((delta - whole) * 1_000_000))
  if _libc().adjtime(ctypes.byref(value), None) != 0:
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error))


def checkpoint(source=None, authenticated_target=None):
  build = int(BUILD.read_text())
  if source == 'nts' and authenticated_target is not None:
    if not valid_epoch(authenticated_target, build):
      raise ValueError('Refusing to checkpoint an implausible clock')
    # Authenticated NTS can repair a boot floor poisoned by an unverified future jump.
    atomic_json(STATE, {'unixTime': authenticated_target})
    return
  now = time.time()
  state = read_json(STATE)
  saved = state.get('unixTime', build)
  if not valid_epoch(now, build):
    raise ValueError('Refusing to checkpoint an implausible clock')
  base = saved if valid_epoch(saved, build) else build
  effective_source = source or read_json(RUNTIME).get('source')
  if effective_source == 'app' and now > base + MAX_APP_CHECKPOINT_JUMP:
    # Do not let an unverified app clock leap permanently advance the boot floor years ahead.
    return
  new_time = max(now, base)
  if STATE.exists() and saved == new_time:
    return
  atomic_json(STATE, {'unixTime': new_time})


def restore():
  # Only stage 1 calls restore. Never let a service restart reset a live clock.
  boot = BOOT_ID.read_text().strip()
  if read_json(RUNTIME).get('bootId') == boot:
    return
  build = int(BUILD.read_text())
  now = time.time()
  # No RTC is available for retention on Asius v0. Even a plausible hardware
  # date is untrusted; the checkpoint is the only saved clock across power loss.
  saved_raw = read_json(STATE).get('unixTime')
  target = boot_floor(build, saved_raw)
  if target != now:
    time.clock_settime(time.CLOCK_REALTIME, target)
  atomic_json(RUNTIME, {'bootId': boot})
  if not STATE.exists() or saved_raw != target:
    checkpoint()
  print(f'clock: restored {target:.3f}', flush=True)


def synchronize(target, source, sample_mono=None):
  mono = time.monotonic()
  if source == 'gps':
    if sample_mono is None or not math.isfinite(sample_mono) or not 0 <= mono - sample_mono <= 2:
      raise ValueError('GPS time sample is stale')
    target += mono - sample_mono
  build = int(BUILD.read_text())
  if not valid_epoch(target, build):
    raise ValueError('Time sample is outside the image lifetime')
  runtime = read_json(RUNTIME)
  # Prefer authenticated network time, then device GPS, then an authorized app.
  if 0 <= mono - runtime.get('monotonic', -1000) < 600:
    if source in ('app', 'gps') and runtime.get('source') == 'nts':
      return {'accepted': False, 'correction': 'network-clock-current'}
    if source == 'app' and runtime.get('source') == 'gps':
      return {'accepted': False, 'correction': 'gps-clock-current'}
  offset = target - time.time()
  if offset > 0.25:
    slew(0)
    time.clock_settime(time.CLOCK_REALTIME, target)
    correction = 'forward'
  else:
    slew(offset)
    correction = 'slew'
  runtime.update(source=source, monotonic=mono, offset=offset, correction=correction)
  atomic_json(RUNTIME, runtime)
  checkpoint(source=source, authenticated_target=target if source == 'nts' else None)
  # Mark the clock synchronized even when a small negative correction is pending.
  SYNCED.touch()
  print(f'clock: {source} {correction} {offset:+.3f}s', file=sys.stderr, flush=True)
  return {'accepted': True, 'correction': correction}


def parse_chrony_tracking(text, now):
  # chronyc CSV: reference ID, address, stratum, reference UTC, correction, ...,
  # root delay, root dispersion, update interval, leap status.
  fields = text.strip().split(',')
  if len(fields) != 14 or fields[13] != 'Normal' or fields[0] == '00000000':
    raise ValueError('Authenticated time is not synchronized')
  stratum = int(fields[2])
  reference, correction = float(fields[3]), float(fields[4])
  delay, dispersion = float(fields[10]), float(fields[11])
  # Chrony's CSV correction is positive when CLOCK_REALTIME is slow.
  # Last offset uses the opposite convention; it is not this field.
  target = now + correction
  if not all(math.isfinite(value) for value in (reference, correction, delay, dispersion)):
    raise ValueError('Invalid authenticated time sample')
  if not 1 <= stratum <= 15 or not 0 <= target - reference <= 360 or not 0 <= delay / 2 + dispersion <= 2:
    raise ValueError('Stale or unreliable authenticated time sample')
  return target


def query_nts():
  # Chrony measures time without changing CLOCK_REALTIME. This helper retains
  # the forward-step/backward-slew policy for NTS, GPS and app samples.
  result = subprocess.run(['chronyc', '-h', '/run/chrony/chronyd.sock', '-c', 'tracking'], capture_output=True, text=True, timeout=3, check=True)
  return parse_chrony_tracking(result.stdout, time.time())


def serve():
  CHECKPOINTED.unlink(missing_ok=True)
  stop_event = threading.Event()
  def stop(*_):
    stop_event.set()
  signal.signal(signal.SIGTERM, stop)
  signal.signal(signal.SIGINT, stop)
  next_poll = next_save = 0.0
  failures = 0
  last_error = None
  while not stop_event.is_set():
    now = time.monotonic()
    if now >= next_poll:
      success = False
      try:
        target = query_nts()
        with locked():
          synchronize(target, 'nts')
        success = True
        failures = 0
        last_error = None
      except (OSError, ValueError, subprocess.SubprocessError) as error:
        error_name = type(error).__name__
        if error_name != last_error:
          print(f'clock: NTS not ready: {error_name}', flush=True)
          last_error = error_name
        failures += 1
      delay = 180 if success else NTS_RETRY_BACKOFF[min(failures - 1, len(NTS_RETRY_BACKOFF) - 1)]
      next_poll = time.monotonic() + delay
    if now >= next_save:
      try:
        with locked():
          checkpoint()
      except (OSError, ValueError) as error:
        print(f'clock: checkpoint: {error}', flush=True)
      next_save = time.monotonic() + 300
    wait = min(next_poll, next_save) - time.monotonic()
    if wait > 0:
      stop_event.wait(wait)
  with locked():
    checkpoint()
    CHECKPOINTED.touch()


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  commands = parser.add_subparsers(dest='command', required=True)
  commands.add_parser('restore')
  commands.add_parser('serve')
  commands.add_parser('checkpoint')
  commands.add_parser('status')
  sync = commands.add_parser('sync')
  sync.add_argument('--unix-ms', required=True, type=float)
  sync.add_argument('--source', choices=('app', 'gps'), required=True)
  sync.add_argument('--sample-mono', type=float)
  args = parser.parse_args(argv)
  if args.command == 'serve':
    serve()
  else:
    with locked():
      if args.command == 'restore':
        restore()
      elif args.command == 'checkpoint':
        checkpoint()
      elif args.command == 'status':
        print(json.dumps({'unixTime': time.time(), 'saved': read_json(STATE), 'sync': read_json(RUNTIME)}))
      else:
        print(json.dumps(synchronize(args.unix_ms / 1000, args.source, args.sample_mono)))
  return 0
