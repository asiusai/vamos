#!/usr/bin/env python3
"""Install the boot firmware that this OS image carries.

The image holds the signed U-Boot recipe and its public templates. The recipe
installs U-Boot in XBL and turns off the hypervisor's memory clear in DEVCFG.
It accepts only known firmware revisions, takes every device-specific byte
from this device, and checks the signed result hashes before the first write.

A power cut during the write leaves a device that starts in EDL. The device
firmware ranges are never rewritten, so `vamos uboot` can complete that state.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

sys.path.insert(0, "/usr/lib")
from vamos.uboot_recipe import NOR_SIZE, SECTOR, prepare  # noqa: E402

RECIPE_DIR = Path("/usr/share/vamos/boot-firmware")
STATE_DIR = Path("/data/vamos/boot-firmware")
UPDATE_PUBLIC_KEY = Path("/usr/share/vamos/update-public.pem")
SOC_SERIAL = Path("/sys/devices/soc0/serial_number")
MTD_ROOT = Path("/sys/class/mtd")
MTD_NAME = "qcom_scm_storage"
# A program holds the busy lock while it must not be interrupted. The file exists while it is set.
BUSY = Path("/run/vamos/vamosd/busy")
LOCK_FILE = Path("/run/lock/vamos-boot-firmware.lock")
HYPERVISOR_REBOOT_MARKER = Path("/run/vamos-hypervisor-reboot-required")
TRIAL_MARKER = Path("/run/vamos-trial-boot")
HEALTHY_MARKER = Path("/run/vamos-boot-healthy")
MEMERASE = 0x40084D02
ATTEMPTS = 4
# The first backup holds the firmware from before any installation by VamOS.
KEEP_BACKUPS = 2


class FirmwareError(Exception):
  pass


def sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _matching_mtd() -> Path | None:
  for name in sorted(MTD_ROOT.glob("mtd*/name")):
    device = name.parent
    if device.name.endswith("ro") or name.read_text().strip() != MTD_NAME:
      continue
    if int((device / "size").read_text()) != NOR_SIZE or int((device / "erasesize").read_text()) != SECTOR:
      raise FirmwareError("unexpected SPI flash geometry")
    return Path("/dev") / device.name
  return None


def find_mtd() -> Path:
  device = _matching_mtd()
  if device is None:
    subprocess.run(["modprobe", MTD_NAME], check=False)
    device = _matching_mtd()
  if device is not None:
    return device
  raise FirmwareError("SPI flash device is not available")


@contextlib.contextmanager
def firmware_lock(lock_file: Path | None = None) -> Iterator[bool]:
  path = LOCK_FILE if lock_file is None else lock_file
  path.parent.mkdir(parents=True, exist_ok=True)
  fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
  try:
    try:
      fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      yield False
      return
    try:
      yield True
    finally:
      fcntl.flock(fd, fcntl.LOCK_UN)
  finally:
    os.close(fd)


CHUNK = 1 << 20


def read_all(fd: int) -> bytes:
  """Read the complete flash twice. Both reads must agree. Only one copy stays in memory."""
  data = bytearray(NOR_SIZE)
  view = memoryview(data)
  for offset in range(0, NOR_SIZE, CHUNK):
    if os.preadv(fd, [view[offset:offset + CHUNK]], offset) != CHUNK:
      raise FirmwareError("incomplete SPI flash read")
  for offset in range(0, NOR_SIZE, CHUNK):
    if os.pread(fd, CHUNK, offset) != view[offset:offset + CHUNK]:
      raise FirmwareError("two SPI flash reads differ")
  return bytes(data)


def flash_sha(fd: int) -> str:
  """Return the SHA-256 of the complete flash without holding it in memory."""
  digest = hashlib.sha256()
  for offset in range(0, NOR_SIZE, CHUNK):
    chunk = os.pread(fd, CHUNK, offset)
    if len(chunk) != CHUNK:
      raise FirmwareError("incomplete SPI flash read")
    digest.update(chunk)
  return digest.hexdigest()


def file_sha(path: Path) -> str:
  digest = hashlib.sha256()
  with path.open("rb") as stream:
    while chunk := stream.read(CHUNK):
      digest.update(chunk)
  return digest.hexdigest()


def _soc_serial() -> str:
  try:
    return SOC_SERIAL.read_text().strip()
  except OSError:
    return ""


def load_manifest(recipe_dir: Path) -> tuple[dict, str]:
  manifest_path = recipe_dir / "uboot.json"
  sig_path = recipe_dir / "uboot.json.sig"
  payload = manifest_path.read_bytes()
  if not sig_path.is_file():
    raise FirmwareError("boot firmware manifest signature is missing")
  from vamos.signatures import verify
  try:
    verify(payload, sig_path.read_bytes(), UPDATE_PUBLIC_KEY.read_bytes())
  except Exception as error:
    raise FirmwareError("boot firmware manifest ML-DSA-65 signature verification failed") from error
  return json.loads(payload), sha(payload)


def plan(nor: bytes, recipe_dir: Path, loaded: tuple[dict, str] | None = None) -> tuple[list[tuple[int, bytes]], str, dict, str]:
  """Return the sectors to write, the SHA-256 of the complete flash after them, the manifest, and its SHA-256."""
  manifest, recipe_sha = load_manifest(recipe_dir) if loaded is None else loaded

  def template(spec: dict) -> bytes:
    return (recipe_dir / Path(spec["url"]).name).read_bytes()

  writes, expected = prepare(nor, manifest, template)
  sectors = []
  for offset, data in writes:
    for position in range(0, len(data), SECTOR):
      sector = data[position:position + SECTOR]
      if nor[offset + position:offset + position + SECTOR] != sector:
        sectors.append((offset + position, sector))
  return sectors, expected, manifest, recipe_sha


def save_state(state_dir: Path, **state) -> None:
  state_dir.mkdir(parents=True, exist_ok=True)
  state["time"] = int(time.time())
  temporary = state_dir / "state.json.new"
  with temporary.open("w") as output:
    json.dump(state, output, indent=2, sort_keys=True)
    output.write("\n")
    output.flush()
    os.fsync(output.fileno())
  temporary.replace(state_dir / "state.json")


def save_backup(state_dir: Path, nor: bytes) -> Path:
  state_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(state_dir, 0o700)
  expected = sha(nor)
  backup = state_dir / f"nor-{expected}.bin"
  if not backup.is_file() or file_sha(backup) != expected:
    temporary = state_dir / "nor.new"
    with temporary.open("wb") as output:
      output.write(nor)
      output.flush()
      os.fsync(output.fileno())
    temporary.replace(backup)
    directory = os.open(state_dir, os.O_RDONLY)
    try:
      os.fsync(directory)
    finally:
      os.close(directory)
  if file_sha(backup) != expected:
    raise FirmwareError("saved SPI flash backup does not match the flash")
  backups = sorted((path for path in state_dir.glob("nor-*.bin") if path != backup), key=lambda path: path.stat().st_mtime)
  for old in backups[1:] if len(backups) >= KEEP_BACKUPS else []:
    old.unlink()
  return backup


def write_sector(fd: int, offset: int, data: bytes) -> None:
  for _ in range(ATTEMPTS):
    fcntl.ioctl(fd, MEMERASE, struct.pack("II", offset, SECTOR))
    os.pwrite(fd, data, offset)
    if os.pread(fd, SECTOR, offset) == data:
      return
  raise FirmwareError(f"SPI flash sector {offset // SECTOR} does not hold its new content")


def status(device: Path, recipe_dir: Path) -> dict:
  fd = os.open(device, os.O_RDONLY)
  try:
    nor = read_all(fd)
  finally:
    os.close(fd)
  try:
    sectors, expected, manifest, _ = plan(nor, recipe_dir)
  except ValueError as error:
    return {"state": "unsupported", "flash_sha256": sha(nor), "reason": str(error)}
  return {"state": "update" if sectors else "current", "sectors": len(sectors), "flash_sha256": sha(nor),
          "result_sha256": expected, "core_sha256": manifest["core_sha256"]}


def _defer_reason(busy: Path, hypervisor_reboot: Path, trial: Path, healthy: Path, force: bool) -> str | None:
  if force:
    return None
  if hypervisor_reboot.exists():
    return "hypervisor reboot pending"
  if trial.exists():
    return "trial boot pending"
  if not healthy.exists():
    return "boot not healthy"
  if busy.exists():
    return "program busy"
  return None


@contextlib.contextmanager
def _mask_termination_signals() -> Iterator[None]:
  if threading.current_thread() is not threading.main_thread():
    yield
    return
  previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
  try:
    yield
  finally:
    for sig, handler in previous.items():
      signal.signal(sig, handler)


def _cached_current(state_dir: Path, recipe_sha: str, serial: str, manifest: dict) -> dict | None:
  if not serial:
    return None
  state_file = state_dir / "state.json"
  try:
    saved = json.loads(state_file.read_text())
  except (OSError, ValueError):
    return None
  if (isinstance(saved, dict) and saved.get("state") in ("current", "installed") and
      saved.get("recipe_sha256") == recipe_sha and saved.get("soc_serial") == serial and
      saved.get("core_sha256") == manifest.get("core_sha256")):
    return {
      "state": "current",
      "cached": True,
      "sectors": 0,
      "core_sha256": manifest["core_sha256"],
      "result_sha256": saved.get("result_sha256", ""),
      "recipe_sha256": recipe_sha,
      "soc_serial": serial,
    }
  return None


def install(device: Path | None, recipe_dir: Path, state_dir: Path, busy: Path = BUSY, force: bool = False,
            lock_file: Path | None = None, hypervisor_reboot: Path | None = None,
            trial_marker: Path | None = None, healthy_marker: Path | None = None) -> dict:
  reboot_marker = HYPERVISOR_REBOOT_MARKER if hypervisor_reboot is None else hypervisor_reboot
  trial = TRIAL_MARKER if trial_marker is None else trial_marker
  healthy = HEALTHY_MARKER if healthy_marker is None else healthy_marker
  reason = _defer_reason(busy, reboot_marker, trial, healthy, force)
  if reason is not None:
    return {"state": "deferred", "reason": reason}
  with firmware_lock(lock_file) as acquired:
    if not acquired:
      return {"state": "deferred", "reason": "busy"}
    reason = _defer_reason(busy, reboot_marker, trial, healthy, force)
    if reason is not None:
      return {"state": "deferred", "reason": reason}
    manifest, recipe_sha = load_manifest(recipe_dir)
    serial = _soc_serial()
    if not force:
      cached = _cached_current(state_dir, recipe_sha, serial, manifest)
      if cached is not None:
        return cached
    target = device or find_mtd()
    fd = os.open(target, os.O_RDWR | os.O_SYNC)
    try:
      nor = read_all(fd)
      try:
        sectors, expected, manifest, recipe_sha = plan(nor, recipe_dir, loaded=(manifest, recipe_sha))
      except ValueError as error:
        result = {"state": "unsupported", "flash_sha256": sha(nor), "reason": str(error)}
        save_state(state_dir, **result)
        return result
      result = {"flash_sha256": sha(nor), "result_sha256": expected, "core_sha256": manifest["core_sha256"],
                "recipe_sha256": recipe_sha, "sectors": len(sectors)}
      if serial:
        result["soc_serial"] = serial
      if not sectors:
        result["state"] = "current"
        save_state(state_dir, **result)
        return result
      backup = save_backup(state_dir, nor)
      reason = _defer_reason(busy, reboot_marker, trial, healthy, force)
      if reason is not None:
        return {"state": "deferred", "reason": reason}
      save_state(state_dir, state="writing", backup=backup.name, **result)
      # The write needs only its sectors. Release the image before the first write:
      # nothing in the write may wait for memory.
      del nor
      started = time.monotonic()
      # The plan lists XBL first. DEVCFG follows: a device with only one of them still starts.
      with _mask_termination_signals():
        for offset, data in sectors:
          write_sector(fd, offset, data)
        result["write_seconds"] = round(time.monotonic() - started, 2)
        after = flash_sha(fd)
        if after != expected:
          result.update(state="failed", after_sha256=after, backup=backup.name,
                        reason="complete SPI flash check failed after the write")
          save_state(state_dir, **result)
          raise FirmwareError(result["reason"])
        result.update(state="installed", backup=backup.name)
        save_state(state_dir, **result)
      return result
    finally:
      os.close(fd)


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("command", choices=("status", "install"))
  parser.add_argument("--force", action="store_true", help="install also while a program is busy or before an EL2 reboot")
  parser.add_argument("--recipe", type=Path, default=RECIPE_DIR)
  parser.add_argument("--state", type=Path, default=STATE_DIR)
  parser.add_argument("--device", type=Path, help="SPI flash device or image file (tests)")
  args = parser.parse_args(argv)
  try:
    if not (args.recipe / "uboot.json").is_file():
      print(json.dumps({"state": "none", "reason": "this image carries no boot firmware"}))
      return 0
    if args.command == "status":
      result = status(args.device or find_mtd(), args.recipe)
    else:
      result = install(args.device, args.recipe, args.state, force=args.force)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["state"] in ("current", "installed", "update") else 3
  except (FirmwareError, OSError, KeyError, json.JSONDecodeError) as error:
    print(f"vamos-boot-firmware: ERROR: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
