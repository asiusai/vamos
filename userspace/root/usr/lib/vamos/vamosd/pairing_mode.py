"""Bluetooth pairing mode: a deadline in the runtime settings. It ends on expiry or when a program sets the busy lock."""
import time

from vamos.vamosd.log import log
from vamos.vamosd.pairing_confirmation import announce
from vamos.vamosd.program import BusyError, program
from vamos.vamosd.settings import Settings

PAIRING_MODE_SECONDS = 120
BLUETOOTH_PAIRING_UNTIL_PARAM = "BluetoothPairingUntil"


def enable_pairing_mode() -> None:
  try:
    program.require_idle()
  except BusyError:
    announce('busy')
    raise
  Settings().put(BLUETOOTH_PAIRING_UNTIL_PARAM, int(time.monotonic()) + PAIRING_MODE_SECONDS)
  log.event('asius.pairing.opened')
  announce('started')


def disable_pairing_mode(completed: bool = False) -> None:
  if Settings().get(BLUETOOTH_PAIRING_UNTIL_PARAM) is not None:
    Settings().remove(BLUETOOTH_PAIRING_UNTIL_PARAM)
    announce('success' if completed else 'failed')
  else:
    Settings().remove(BLUETOOTH_PAIRING_UNTIL_PARAM)


def pairing_mode_active() -> bool:
  if program.busy() is not None:
    disable_pairing_mode()
    return False
  pairing_until = Settings().get(BLUETOOTH_PAIRING_UNTIL_PARAM)
  active = isinstance(pairing_until, int) and pairing_until > time.monotonic()
  if not active and pairing_until is not None:
    disable_pairing_mode()
  return active
