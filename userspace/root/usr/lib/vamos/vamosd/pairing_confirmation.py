"""Physical Bluetooth comparison approval. All state lives in tmpfs, never in settings files."""
from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import secrets
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from vamos.vamosd.log import log
from vamos.vamosd.settings import RUN_ROOT, atomic_write

RUNTIME = RUN_ROOT / 'pairing'
CONFIRM_SECONDS = 60.
PAIR_REQUEST_SECONDS = 30.
ANNOUNCEMENTS = ('started', 'success', 'failed', 'busy')


def _notify_pairing_listeners() -> None:
  for mod_name, fn_name in (
    ("vamos.vamosd.speech", "notify"),
    ("vamos.vamosd.leds", "notify"),
    ("vamos.vamosd.bluetoothd", "wake_advertisement"),
  ):
    mod = sys.modules.get(mod_name)
    fn = getattr(mod, fn_name, None) if mod is not None else None
    if fn is not None:
      fn()


def announce(outcome: str, root: Path = RUNTIME, now: float | None = None) -> None:
  if outcome not in ANNOUNCEMENTS:
    raise ValueError('Invalid pairing announcement')
  now = time.monotonic() if now is None else now
  root.mkdir(mode=0o750, parents=True, exist_ok=True)
  atomic_write(root / 'speech.json', json.dumps({'id': secrets.token_hex(16), 'outcome': outcome, 'created': now, 'expires': now + 8.}).encode(), 0o644)
  _notify_pairing_listeners()


def read_announcement(root: Path = RUNTIME, now: float | None = None) -> dict | None:
  try:
    value = json.loads((root / 'speech.json').read_text())
    now = time.monotonic() if now is None else now
    if value['outcome'] in ANNOUNCEMENTS and value['created'] <= now < value['expires'] <= value['created'] + 8.:
      return value
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return None


def read_confirmation(root: Path = RUNTIME, now: float | None = None) -> dict | None:
  try:
    value = json.loads((root / 'status.json').read_text())
    now = time.monotonic() if now is None else now
    if (value['phase'] == 'confirm' and math.isfinite(value['expires']) and
        value['created'] <= now < value['expires'] <= value['created'] + CONFIRM_SECONDS):
      return value
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return None


def send_button(action: str, started: float, root: Path = RUNTIME) -> bool:
  """Return false when bluetoothd is unavailable. Never approve through a fallback."""
  try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
      sock.settimeout(.1)
      sock.sendto(json.dumps({'action': action, 'started': started}).encode(), str(root / 'button.sock'))
    return True
  except OSError:
    return False


@dataclass
class Pending:
  device: str
  request_id: str
  created: float
  expires: float
  result: asyncio.Future


class Confirmation:
  def __init__(self, enabled: Callable[[], bool], root: Path = RUNTIME, clock: Callable[[], float] = time.monotonic,
               on_reject: Callable[[str], object] | None = None):
    self.enabled, self.root, self.clock = enabled, root, clock
    self.on_reject = on_reject
    self.pending: Pending | None = None
    self.approved: tuple[str, float] | None = None
    self._wake: asyncio.Event | None = None
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    # Group vamos (soundd) reads status.json and speech.json; button.sock stays 0o600.
    os.chmod(root, 0o750)
    self.publish(None)

  def _signal_wake(self) -> None:
    if self._wake is not None:
      self._wake.set()

  def publish(self, value: dict | None) -> None:
    path = self.root / 'status.json'
    if value is None:
      path.unlink(missing_ok=True)
    else:
      atomic_write(path, json.dumps(value, separators=(',', ':')).encode(), 0o644)
    _notify_pairing_listeners()

  async def request(self, device: str, passkey: int) -> None:
    self.expire()
    if not self.enabled() or self.pending or self.approved or not 0 <= passkey <= 999999:
      raise PermissionError('Pairing confirmation is unavailable')
    now = self.clock()
    pending = Pending(device, secrets.token_hex(16), now, now + CONFIRM_SECONDS, asyncio.get_running_loop().create_future())
    self.pending = pending
    self._signal_wake()
    log.event('asius.pairing.confirmation_requested', device=device)
    # The code stays on the device. Only speech reads it.
    self.publish({'phase': 'confirm', 'id': pending.request_id, 'digits': f'{passkey:06d}', 'created': now, 'expires': pending.expires})
    try:
      accepted = await asyncio.wait_for(asyncio.shield(pending.result), CONFIRM_SECONDS)
      if not accepted or self.pending is not pending or not self.enabled() or self.clock() >= pending.expires:
        raise PermissionError('Pairing confirmation was canceled or expired')
      self.approved = (device, self.clock() + PAIR_REQUEST_SECONDS)
      log.event('asius.pairing.confirmation_accepted', device=device)
    except BaseException:
      if self.pending is pending:
        self.cancel(device)
      raise
    finally:
      if self.pending is pending:
        self.pending = None
        self.publish(None)
      if not pending.result.done():
        pending.result.cancel()

  def button(self, action: str, started: float) -> bool:
    """Consume physical input only for this request, never the hold that opened pairing."""
    self.expire()
    pending = self.pending
    if pending is None:
      return False
    now = self.clock()
    log.event('asius.pairing.button', action=action, elapsed=now - started)
    if not math.isfinite(started) or not pending.created <= started <= now:
      return True
    if action in ('press', 'hold') and not pending.result.done():
      pending.result.set_result(True)
    return True

  def cancel_pending(self, device: str | None = None) -> None:
    """Cancel an unconfirmed prompt on disconnect while keeping an already-confirmed approval for its short window."""
    if self.pending and (device is None or self.pending.device == device):
      self.cancel(self.pending.device)

  def cancel(self, device: str | None = None) -> None:
    rejected = None
    if self.pending and (device is None or self.pending.device == device):
      rejected = self.pending.device
      if not self.pending.result.done():
        self.pending.result.set_result(False)
      self.pending = None
      self.publish(None)
    if self.approved and (device is None or self.approved[0] == device):
      rejected = self.approved[0]
      self.approved = None
    if rejected:
      log.event('asius.pairing.cancelled', device=rejected)
      self.failed(rejected)

  def failed(self, device: str) -> None:
    announce('failed', self.root, self.clock())
    if self.on_reject:
      self.on_reject(device)

  def expire(self) -> None:
    if not self.enabled():
      self.cancel()
    if self.pending and self.clock() >= self.pending.expires:
      self.cancel(self.pending.device)
    if self.approved and self.clock() >= self.approved[1]:
      self.cancel(self.approved[0])

  def consume(self, device: str) -> bool:
    self.expire()
    if not self.approved or self.approved[0] != device:
      return False
    self.approved = None
    log.event('asius.pairing.approved', device=device)
    return True

  async def buttons(self, open_window: Callable[[], object]) -> None:
    path = self.root / 'button.sock'
    path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    sock.bind(str(path))
    os.chmod(path, 0o600)
    self._wake = asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
      while True:
        self.expire()
        self._wake.clear()
        try:
          if self.pending or self.approved:
            payload = await asyncio.wait_for(loop.sock_recv(sock, 512), 0.25)
          else:
            recv_task = asyncio.create_task(loop.sock_recv(sock, 512))
            wake_task = asyncio.create_task(self._wake.wait())
            try:
              done, pending_tasks = await asyncio.wait((recv_task, wake_task), return_when=asyncio.FIRST_COMPLETED)
              for task in pending_tasks:
                task.cancel()
              if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
              if recv_task not in done:
                continue
              payload = recv_task.result()
            except BaseException:
              for task in (recv_task, wake_task):
                if not task.done():
                  task.cancel()
              await asyncio.gather(recv_task, wake_task, return_exceptions=True)
              raise
          value = json.loads(payload)
          action, started = value['action'], float(value['started'])
          if action not in ('press', 'hold') or not math.isfinite(started):
            continue
          handled = self.button(action, started)
          if not handled and action == 'hold' and 3. <= self.clock() - started <= 5. and not self.approved:
            open_window()
        except (TimeoutError, ValueError, KeyError, TypeError, PermissionError):
          pass
    finally:
      self._wake = None
      self.cancel()
      sock.close()
      path.unlink(missing_ok=True)
