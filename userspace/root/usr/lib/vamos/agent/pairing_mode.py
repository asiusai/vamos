"""Bluetooth pairing mode: a deadline in the runtime settings. It ends on expiry or when a program sets the busy lock."""
import time

from vamos.agent.pairing_confirmation import announce
from vamos.agent.program import BusyError, program
from vamos.agent.settings import Params

PAIRING_MODE_SECONDS = 120
BLUETOOTH_PAIRING_UNTIL_PARAM = "BluetoothPairingUntil"


def enable_pairing_mode() -> None:
  try:
    program.require_idle()
  except BusyError:
    announce('busy')
    raise
  Params().put(BLUETOOTH_PAIRING_UNTIL_PARAM, int(time.monotonic()) + PAIRING_MODE_SECONDS, block=True)
  announce('started')


def disable_pairing_mode(completed: bool = False) -> None:
  if Params().get(BLUETOOTH_PAIRING_UNTIL_PARAM) is not None:
    announce('success' if completed else 'failed')
  Params().remove(BLUETOOTH_PAIRING_UNTIL_PARAM)


def pairing_mode_active() -> bool:
  if program.busy() is not None:
    disable_pairing_mode()
    return False
  pairing_until = Params().get(BLUETOOTH_PAIRING_UNTIL_PARAM)
  active = isinstance(pairing_until, int) and pairing_until > time.monotonic()
  if not active and pairing_until is not None:
    disable_pairing_mode()
  return active
