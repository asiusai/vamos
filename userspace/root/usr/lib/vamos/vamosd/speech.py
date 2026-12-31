"""Pairing speech: the device speaks pairing outcomes and the six-digit comparison code.

The clips are in /usr/share/vamos/sounds/pairing. A program that subscribes to the `pairing-speech` event speaks them
itself (it owns the speaker while it runs); then the agent stays quiet. The speaker has one playback stream.
"""
from __future__ import annotations

from array import array
import math
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from vamos.vamosd.log import log
from vamos.vamosd.pairing_confirmation import RUNTIME, read_announcement, read_confirmation
from vamos.vamosd.program import program

SOUNDS = Path("/usr/share/vamos/sounds/pairing")
OUTPUT = RUNTIME / "speech.wav"
HPF_HZ = 800.0
SPEECH_PEAK = 0.85
IDLE_POLL_SECONDS = 60.0
ACTIVE_POLL_SECONDS = 0.25

_wake = threading.Event()


def notify() -> None:
  """Wake the pairing speech loop immediately after a pairing or subscriber change."""
  _wake.set()


def _highpass_pcm16(frames: bytes, sample_rate: int) -> bytes:
  if not frames or sample_rate <= 0:
    return frames
  samples = array("h")
  samples.frombytes(frames)
  if sys.byteorder != "little":
    samples.byteswap()
  n = len(samples)
  if not n:
    return frames
  w0 = 2.0 * math.pi * HPF_HZ / sample_rate
  cw, sw = math.cos(w0), math.sin(w0)
  alpha = sw / math.sqrt(2.0)
  a0 = 1.0 + alpha
  b0 = (1.0 + cw) / (2.0 * a0)
  b1 = -(1.0 + cw) / a0
  b2 = b0
  a1 = -2.0 * cw / a0
  a2 = (1.0 - alpha) / a0
  z1 = z2 = 0.0
  peak = 0.0
  inv = 1.0 / 32768.0
  filtered = [0.0] * n
  for i, s in enumerate(samples):
    x = s * inv
    y = b0 * x + z1
    z1 = b1 * x - a1 * y + z2
    z2 = b2 * x - a2 * y
    filtered[i] = y
    ay = -y if y < 0.0 else y
    if ay > peak:
      peak = ay
  scale = (SPEECH_PEAK / peak) * 32768.0 if peak > SPEECH_PEAK else 32768.0
  out = array("h", (max(-32768, min(32767, round(y * scale))) for y in filtered))
  if sys.byteorder != "little":
    out.byteswap()
  return out.tobytes()


def clip_frames(name: str, root: Path = SOUNDS) -> tuple[bytes, tuple]:
  with wave.open(str(root / f"pairing_{name}.wav")) as audio:
    return audio.readframes(audio.getnframes()), audio.getparams()


def write_clip(names: list[str], path: Path = OUTPUT, root: Path = SOUNDS) -> None:
  frames, params = [], None
  for name in names:
    data, clip_params = clip_frames(name, root)
    frames.append(data)
    params = params or clip_params
  combined = b"".join(frames)
  if params and params.nchannels == 1 and params.sampwidth == 2:
    combined = _highpass_pcm16(combined, params.framerate)
  temporary = path.with_suffix(".tmp")
  with wave.open(str(temporary), "wb") as output:
    output.setparams(params)
    output.writeframes(combined)
  temporary.replace(path)


def comparison(digits: str) -> list[str] | None:
  if len(digits) != 6 or not digits.isdigit():
    return None
  return ["compare", *digits, "confirm_button"]


class Speech:
  def __init__(self, root: Path = SOUNDS):
    self.root = root
    self.player: subprocess.Popen | None = None
    self.request_id: str | None = None
    self.announcement_id: str | None = None
    self.panda_ready = False

  def _ensure_panda(self) -> None:
    if self.panda_ready or program.speaks_pairing():
      return
    try:
      result = subprocess.run(
        ["sudo", "-n", "/usr/bin/vamos-hardware", "panda-wake"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=20,
        check=False,
      )
      if result.returncode == 0:
        self.panda_ready = True
      else:
        log.event("agent.speech.panda_wake_failed", code=result.returncode, stderr=result.stderr.strip()[:200])
    except (OSError, subprocess.SubprocessError):
      log.exception("agent.speech.panda_wake_failed")

  def stop(self) -> None:
    if self.player is not None and self.player.poll() is None:
      self.player.terminate()
      try:
        self.player.wait(1)
      except subprocess.TimeoutExpired:
        try:
          self.player.kill()
        except OSError as error:
          log.event("agent.speech.aplay_kill_failed", error=str(error))
        try:
          self.player.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError) as error:
          log.event("agent.speech.aplay_reap_failed", error=str(error))
    if self.player is not None and self.player.stderr is not None:
      try:
        self.player.stderr.close()
      except OSError:
        pass
    self.player = None

  def play(self, names: list[str]) -> None:
    self.stop()
    self._ensure_panda()
    try:
      write_clip(names, OUTPUT, self.root)
      self.player = subprocess.Popen(["aplay", "-q", str(OUTPUT)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except (OSError, wave.Error, EOFError):
      log.exception("agent.speech.play_failed")

  def update(self, now: float) -> None:
    if self.player is not None and self.player.poll() is not None:
      rc = self.player.returncode
      err = ""
      if self.player.stderr is not None:
        try:
          err = self.player.stderr.read().strip()[:200]
          self.player.stderr.close()
        except OSError:
          pass
      if rc not in (0, -15):
        log.event("agent.speech.aplay_failed", code=rc, stderr=err)
      self.player = None
    if program.speaks_pairing():
      self.panda_ready = False
      self.stop()
      return
    status = read_confirmation(now=now)
    announcement = read_announcement(now=now)
    if status is not None:
      if announcement:
        self.announcement_id = announcement["id"]  # Never play an older start message after the comparison.
      if status["id"] != self.request_id:
        self.request_id = status["id"]
        names = comparison(str(status.get("digits", "")))
        if names:
          self.play(names)
      return
    if self.request_id is not None:
      self.request_id = None
      self.stop()
    if announcement and announcement["id"] != self.announcement_id:
      self.announcement_id = announcement["id"]
      self.play([announcement["outcome"]])


def run(stop: threading.Event) -> None:
  speech = Speech()

  def _wake_on_stop() -> None:
    stop.wait()
    _wake.set()

  threading.Thread(target=_wake_on_stop, daemon=True, name="speech-stop").start()
  try:
    while not stop.is_set():
      _wake.clear()
      try:
        speech.update(time.monotonic())
      except Exception:
        log.exception("agent.speech.failed")
      if stop.is_set():
        break
      active = speech.player is not None or speech.request_id is not None
      _wake.wait(ACTIVE_POLL_SECONDS if active else IDLE_POLL_SECONDS)
  finally:
    speech.stop()
