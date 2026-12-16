"""Device button and camera-board LEDs.

The agent reads the button (Linux input device, key PROG1) and owns the 8 RGB LEDs (/sys/class/leds/asius:cam{2,3}:*).
A program can take the LEDs and subscribe to button events over the program socket. Pairing overrides the program.
"""
from __future__ import annotations

import fcntl
import glob
import os
import stat
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from vamos.agent import software
from vamos.agent.log import log
from vamos.agent.pairing_confirmation import read_confirmation, send_button
from vamos.agent.pairing_mode import pairing_mode_active
from vamos.agent.program import program

RUNTIME_HZ = 20.
STARTUP_GRACE = 30.
CAM_LED_RETRY_INTERVAL = 5.
CAM_LED_SYSFS_ROOT = Path("/sys/class/leds")
CAM_LED_CHANNELS = tuple((color, package) for package in range(4) for color in ("red", "green", "blue"))
ROBOTICS_ENCLOSURE_MARKER = Path("/persist/asius/robotics-enclosure")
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


def front_channels(channels: dict[int, list[float]]) -> list[float] | None:
  """CAM1 front packages on the robotics enclosure: each shows the mean of two adjacent rear packages.
  The physical order starts at CAM3 package 3, then runs back through CAM2."""
  if 2 not in channels or 3 not in channels:
    return None
  rear = channels[2] + channels[3]
  return [(rear[3 * p + c] + rear[3 * (p - 1) + c]) / 2 for p in (7, 5, 3, 1) for c in range(3)]


def uniform(color: Color, brightness: int = SYSTEM_BRIGHTNESS) -> dict[int, list[float]]:
  return camera_channels([scaled(color, brightness)] * 8)


def pairing_channels(now: float, confirmation: dict | None) -> dict[int, list[float]]:
  if confirmation and now < confirmation['expires']:
    phase = (now - confirmation['created']) % 2.
    # A slow double pulse distinguishes physical confirmation from discovery.
    return uniform(PAIR_CONFIRM if phase < .25 or .5 <= phase < .75 else OFF)
  return uniform(BLUE if int(now * 2) % 2 == 0 else OFF)


@dataclass
class CameraLedBoard:
  camera_num: int
  initialized: bool = False
  next_retry: float = 0.
  channel_maxima: tuple[int, ...] = ()

  @property
  def channel_paths(self) -> list[Path]:
    return [CAM_LED_SYSFS_ROOT / f"asius:cam{self.camera_num}:{color}:{package}" for color, package in CAM_LED_CHANNELS]

  def available(self) -> bool:
    return all((path / "brightness").exists() for path in self.channel_paths)

  def init(self) -> None:
    self.channel_maxima = tuple(int((path / "max_brightness").read_text()) for path in self.channel_paths)
    for path in self.channel_paths:
      trigger = path / "trigger"
      if trigger.exists():
        trigger.write_text("none")
    self.initialized = True

  def set_channels(self, channels: list[float]) -> None:
    if not self.initialized:
      self.init()
    for path, value, maximum in zip(self.channel_paths, channels, self.channel_maxima, strict=True):
      (path / "brightness").write_text(str(max(1, round(value * maximum / 255)) if value else 0))


class CameraLeds:
  def __init__(self) -> None:
    self.boards = [CameraLedBoard(camera_num=2), CameraLedBoard(camera_num=3)]
    # The robotics enclosure has four front RGB packages on CAM1. The marker is read at agent start.
    if ROBOTICS_ENCLOSURE_MARKER.is_file():
      self.boards.append(CameraLedBoard(camera_num=1))
    self.last: dict[int, list[float]] | None = None
    self.last_sent = 0.

  def set_channels(self, channels: dict[int, list[float]], force: bool = False) -> None:
    now = time.monotonic()
    if not force and channels == self.last and now - self.last_sent < 1.0:
      return
    success = False
    for board in self.boards:
      values = front_channels(channels) if board.camera_num == 1 else channels.get(board.camera_num)
      if values is None or now < board.next_retry:
        continue
      if not board.initialized and not board.available():
        board.next_retry = now + CAM_LED_RETRY_INTERVAL
        continue
      try:
        board.set_channels(values)
        board.next_retry = 0.
        success = True
      except OSError:
        board.next_retry = now + CAM_LED_RETRY_INTERVAL
        board.initialized = False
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
        if f.read().strip() in ("gpio-keys", "pmic_pwrkey"):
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
    if now >= self.next_scan:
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


def system_channels(now: float, started: float, pairing: bool, confirmation: dict | None, program_leds: list[list[float]] | None,
                    installed: bool) -> dict[int, list[float]] | None:
  """The LED output, or None to leave the kernel boot animation running."""
  if pairing:
    return pairing_channels(now, confirmation)
  if program_leds is not None:
    return camera_channels(program_leds)
  if not installed:
    return uniform(SETUP_PENDING)
  if now - started >= STARTUP_GRACE:
    return uniform(OFF, 0)
  return None


def run(stop: threading.Event) -> None:
  leds = CameraLeds()
  buttons = DeviceButtons()
  started = time.monotonic()
  pairing, confirmation, installed = False, None, False
  next_state_read = 0.
  taken_over = False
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
        installed = software.installed() is not None
        next_state_read = now + .2
      channels = system_channels(now, started, pairing, confirmation, program.leds(), installed)
      if channels is not None:
        taken_over = True
      if taken_over:
        leds.set_channels(channels if channels is not None else uniform(OFF, 0))
      stop.wait(max(0., 1. / RUNTIME_HZ - (time.monotonic() - now)))
  finally:
    buttons.close()
