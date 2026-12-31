"""Device button and camera-board LEDs.

The agent reads the button (Linux input device, key PROG1) and owns the 8 RGB LEDs (/sys/class/leds/asius:cam{2,3}:*).
A program can take the LEDs and subscribe to button events over the program socket. Pairing overrides the program.
"""
from __future__ import annotations

import fcntl
import glob
import os
import select
import stat
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from vamos.vamosd import stack
from vamos.vamosd.log import log
from vamos.vamosd.pairing_confirmation import read_confirmation, send_button
from vamos.vamosd.pairing_mode import pairing_mode_active
from vamos.vamosd.program import program

RUNTIME_HZ = 20.
IDLE_POLL_SECONDS = 30.0
LED_REFRESH_SECONDS = 30.
CAM_LED_RETRY_INTERVAL = 5.
CAM_LED_SYSFS_ROOT = Path("/sys/class/leds")
CAM_LED_CHANNELS = tuple((color, package) for package in range(4) for color in ("red", "green", "blue"))
SYSTEM_BRIGHTNESS = 64
EV_KEY = 0x01
KEY_PROG1 = 148
KEY_RELEASED = 0
KEY_PRESSED = 1
PAIR_HOLD_SECONDS = 3.
BUTTON_RECONNECT_SECONDS = 5.
INPUT_EVENT = struct.Struct("@llHHI")

Color = tuple[float, float, float]
BLUE: Color = (0, 0, 180)
PAIR_CONFIRM: Color = (255, 115, 0)
SETUP_PENDING: Color = (180, 0, 180)
OFF: Color = (0, 0, 0)


def scaled(color: Color, brightness: int) -> list[float]:
  peak = max(color)
  scale = brightness / peak if peak > 0 else 0.
  return [round(channel * scale) for channel in color]


def camera_channels(colors: list[list[float]]) -> dict[int, list[float]]:
  """8 LED colors (LED 1 first) to the channels of the two camera boards."""
  channels = [channel for color in reversed(colors) for channel in color]
  return {2: channels[:12], 3: channels[12:]}


def uniform(color: Color, brightness: int = SYSTEM_BRIGHTNESS) -> dict[int, list[float]]:
  return camera_channels([scaled(color, brightness)] * 8)


def pairing_channels(now: float, confirmation: dict | None) -> dict[int, list[float]]:
  if confirmation and now < confirmation['expires']:
    phase = (now - confirmation['created']) % 2.
    # A slow double pulse distinguishes physical confirmation from discovery.
    return uniform(PAIR_CONFIRM if phase < .25 or .5 <= phase < .75 else OFF)
  return uniform(BLUE if int(now * 2) % 2 == 0 else OFF)


def boot_trigger(camera_num: int, color: str, package: int) -> str:
  led_num = (8 if camera_num == 2 else 4) - package
  return f"asius-boot-{led_num}-{color[0]}"


@dataclass
class CameraLedBoard:
  camera_num: int
  initialized: bool = False
  next_retry: float = 0.
  channel_maxima: tuple[int, ...] = ()
  last_scaled: list[int] | None = None
  _paths_root: Path | None = field(default=None, init=False, repr=False)
  _channel_paths: tuple[Path, ...] = field(default=(), init=False, repr=False)
  _brightness_paths: tuple[Path, ...] = field(default=(), init=False, repr=False)

  def _ensure_paths(self) -> None:
    if self._paths_root != CAM_LED_SYSFS_ROOT:
      self._paths_root = CAM_LED_SYSFS_ROOT
      self._channel_paths = tuple(CAM_LED_SYSFS_ROOT / f"asius:cam{self.camera_num}:{color}:{package}" for color, package in CAM_LED_CHANNELS)
      self._brightness_paths = tuple(path / "brightness" for path in self._channel_paths)

  @property
  def channel_paths(self) -> tuple[Path, ...]:
    self._ensure_paths()
    return self._channel_paths

  def available(self) -> bool:
    self._ensure_paths()
    return all(path.exists() for path in self._brightness_paths)

  def init(self) -> None:
    paths = self.channel_paths
    self.channel_maxima = tuple(int((path / "max_brightness").read_text()) for path in paths)
    for path in paths:
      trigger = path / "trigger"
      if trigger.exists():
        trigger.write_text("none")
    self.initialized = True
    self.last_scaled = None

  def restore_boot_comet(self) -> None:
    for (color, package), path in zip(CAM_LED_CHANNELS, self.channel_paths, strict=True):
      trigger = path / "trigger"
      if trigger.exists():
        trigger.write_text(boot_trigger(self.camera_num, color, package))
    self.initialized = False
    self.next_retry = 0.
    self.last_scaled = None

  def set_channels(self, channels: list[float], force: bool = False) -> None:
    if not self.initialized:
      self.init()
    self._ensure_paths()
    scaled_values = [max(1, round(value * maximum / 255)) if value else 0
                     for value, maximum in zip(channels, self.channel_maxima, strict=True)]
    prev = None if force else self.last_scaled
    for idx, (path, val) in enumerate(zip(self._brightness_paths, scaled_values, strict=True)):
      if prev is None or prev[idx] != val:
        path.write_text(str(val))
    self.last_scaled = scaled_values


class CameraLeds:
  def __init__(self) -> None:
    self.boards = [CameraLedBoard(camera_num=2), CameraLedBoard(camera_num=3)]
    self.last: dict[int, list[float]] | None = None
    self.last_sent = 0.

  def restore_boot_comet(self) -> None:
    for board in self.boards:
      if not board.available():
        continue
      try:
        board.restore_boot_comet()
      except OSError:
        board.initialized = False
        log.exception("agent.leds.comet_restore_failed camera=%d", board.camera_num)
    self.last = None
    self.last_sent = 0.

  def set_channels(self, channels: dict[int, list[float]], force: bool = False) -> None:
    now = time.monotonic()
    has_lit = any(any(values) for values in channels.values())
    if not force and channels == self.last:
      # Keep AW21024 in hardware auto power-save when all LEDs are off instead of waking it over I2C.
      if not has_lit or now - self.last_sent < LED_REFRESH_SECONDS:
        return
    refresh_all = force or (has_lit and channels == self.last)
    success = False
    for board in self.boards:
      values = channels.get(board.camera_num)
      if values is None or now < board.next_retry:
        continue
      if not board.initialized and not board.available():
        board.next_retry = now + CAM_LED_RETRY_INTERVAL
        continue
      try:
        board.set_channels(values, force=refresh_all)
        board.next_retry = 0.
        success = True
      except OSError:
        board.next_retry = now + CAM_LED_RETRY_INTERVAL
        board.initialized = False
        board.last_scaled = None
        log.exception("agent.leds.write_failed camera=%d", board.camera_num)
    if success:
      self.last, self.last_sent = channels, now


@dataclass(frozen=True)
class ButtonEvent:
  action: str  # 'press' or 'hold'
  started: float


def find_button_keys() -> list[str]:
  paths = []
  for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
    try:
      with open(name_path, encoding="utf-8") as f:
        if f.read().strip() == "pmic_pwrkey":
          paths.append(f"/dev/input/{name_path.split('/')[-3]}")
    except OSError:
      continue
  return paths


@dataclass
class InputButton:
  event_device: str
  fd: int | None = None
  pressed_at: float | None = None
  hold_sent: bool = False
  next_retry: float = 0.
  pending: bytes = b""

  def connect(self, now: float) -> bool:
    if self.fd is not None:
      return True
    if now < self.next_retry:
      return False
    try:
      self.fd = os.open(self.event_device, os.O_RDONLY | os.O_NONBLOCK)
      if stat.S_ISCHR(os.fstat(self.fd).st_mode):
        # EVIOCSCLOCKID: monotonic event timestamps, also for releases queued during a stall.
        fcntl.ioctl(self.fd, 0x400445a0, struct.pack('i', time.CLOCK_MONOTONIC))
      return True
    except OSError:
      self.close()
      self.next_retry = now + BUTTON_RECONNECT_SECONDS
      return False

  def close(self) -> None:
    if self.fd is not None:
      os.close(self.fd)
      self.fd = None
    self.pressed_at = None
    self.hold_sent = False
    self.pending = b""

  def _long_hold(self, now: float) -> list[ButtonEvent]:
    if self.pressed_at is not None and not self.hold_sent and now - self.pressed_at >= PAIR_HOLD_SECONDS:
      self.hold_sent = True
      return [ButtonEvent('hold', self.pressed_at)]
    return []

  def poll(self, now: float) -> list[ButtonEvent]:
    fd = self.fd if self.connect(now) else None
    if fd is None:
      return []
    try:
      while True:
        chunk = os.read(fd, INPUT_EVENT.size * 16)
        if not chunk:
          self.close()
          break
        self.pending += chunk
    except BlockingIOError:
      pass
    except OSError:
      self.close()
      return []

    actions: list[ButtonEvent] = []
    complete = len(self.pending) - (len(self.pending) % INPUT_EVENT.size)
    for offset in range(0, complete, INPUT_EVENT.size):
      seconds, micros, event_type, code, value = INPUT_EVENT.unpack_from(self.pending, offset)
      event_time = seconds + micros / 1e6 if seconds or micros else now
      if event_type != EV_KEY or code != KEY_PROG1:
        continue
      if value == KEY_PRESSED and self.pressed_at is None:
        self.pressed_at = event_time
        self.hold_sent = False
      elif value == KEY_RELEASED and self.pressed_at is not None:
        actions.extend(self._long_hold(event_time))
        if not self.hold_sent:
          actions.append(ButtonEvent('press', self.pressed_at))
        self.pressed_at = None
        self.hold_sent = False
    self.pending = self.pending[complete:]
    actions.extend(self._long_hold(now))
    return actions


@dataclass
class DeviceButtons:
  buttons: dict[str, InputButton] = field(default_factory=dict)
  next_scan: float = 0.

  def poll(self, now: float) -> list[ButtonEvent]:
    has_open = any(button.fd is not None for button in self.buttons.values())
    if not has_open and now >= self.next_scan:
      paths = find_button_keys()
      for path in self.buttons.keys() - set(paths):
        self.buttons.pop(path).close()
      for path in paths:
        if path not in self.buttons:
          self.buttons[path] = InputButton(path)
      self.next_scan = now + BUTTON_RECONNECT_SECONDS
    return sorted((event for button in self.buttons.values() for event in button.poll(now)), key=lambda event: event.started)

  def close(self) -> None:
    for button in self.buttons.values():
      button.close()


def system_channels(now: float, pairing: bool, confirmation: dict | None, program_leds: list[list[float]] | None,
                    installed: bool) -> dict[int, list[float]] | None:
  """The LED output, or None to run the OS boot comet."""
  if pairing:
    return pairing_channels(now, confirmation)
  if program_leds is not None:
    return camera_channels(program_leds)
  if not installed:
    return uniform(SETUP_PENDING)
  return None


_wake_fn = None


def notify() -> None:
  fn = _wake_fn
  if fn is not None:
    fn()


def run(stop: threading.Event) -> None:
  global _wake_fn
  leds = CameraLeds()
  buttons = DeviceButtons()
  pairing, confirmation, installed = False, None, False
  next_state_read = 0.
  taken_over = False
  wake_r, wake_w = os.pipe()
  os.set_blocking(wake_r, False)
  os.set_blocking(wake_w, False)

  def _wake() -> None:
    try:
      os.write(wake_w, b"\x01")
    except OSError:
      pass

  def _wake_on_stop() -> None:
    stop.wait()
    _wake()

  _wake_fn = _wake
  program.on_leds_change = _wake
  threading.Thread(target=_wake_on_stop, daemon=True, name="leds-stop").start()
  try:
    while not stop.is_set():
      now = time.monotonic()
      for event in buttons.poll(now):
        # The Bluetooth service handles the 3 s hold (pairing) and confirmations.
        if not send_button(event.action, event.started):
          log.warning("agent.button.bluetooth_unavailable")
        program.emit("button", {"action": event.action, "started": event.started})
      if now >= next_state_read:
        pairing = pairing_mode_active()
        confirmation = read_confirmation() if pairing else None
        installed = stack.LAUNCH.exists() or (stack.installed() is not None)
        next_state_read = now + (.2 if pairing else IDLE_POLL_SECONDS)
      channels = system_channels(now, pairing, confirmation, program.leds(), installed)
      if channels is not None:
        leds.set_channels(channels)
        taken_over = True
      elif taken_over:
        leds.restore_boot_comet()
        taken_over = False
      holding = any(button.pressed_at is not None for button in buttons.buttons.values())
      period = (1. / RUNTIME_HZ) if (pairing or holding) else IDLE_POLL_SECONDS
      wait_s = max(0., period - (time.monotonic() - now))
      if wait_s > 0 and not stop.is_set():
        fds = [wake_r, *(button.fd for button in buttons.buttons.values() if button.fd is not None)]
        try:
          ready, _, _ = select.select(fds, [], [], wait_s)
          if wake_r in ready:
            try:
              os.read(wake_r, 4096)
            except OSError:
              pass
            next_state_read = 0.
        except OSError:
          stop.wait(min(wait_s, .05))
  finally:
    if _wake_fn is _wake:
      _wake_fn = None
    if program.on_leds_change is _wake:
      program.on_leds_change = None
    for fd in (wake_r, wake_w):
      try:
        os.close(fd)
      except OSError:
        pass
    buttons.close()
