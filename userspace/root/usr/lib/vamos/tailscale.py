"""Install the pinned Tailscale binaries on /data when the user enables Tailscale.

The image carries only the pin (/usr/share/vamos/tailscale.json). The binaries are
downloaded once, verified by SHA-256, and checked again before each start.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

PIN = Path("/usr/share/vamos/tailscale.json")
STATE_DIR = Path("/data/tailscale")
BIN_DIR = STATE_DIR / "bin"
BINARIES = ("tailscale", "tailscaled")


class TailscaleError(RuntimeError):
  pass


def load_pin(path: Path = PIN) -> dict:
  pin = json.loads(path.read_text(encoding="utf-8"))
  if not pin["url"].startswith("https://"):
    raise TailscaleError("Tailscale download must use https://")
  if set(pin["binaries"]) != set(BINARIES):
    raise TailscaleError("Tailscale pin must name tailscale and tailscaled")
  return pin


def _sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  with path.open("rb") as source:
    while chunk := source.read(1 << 20):
      digest.update(chunk)
  return digest.hexdigest()


def installed(pin: dict, bin_dir: Path = BIN_DIR) -> bool:
  for name, expected in pin["binaries"].items():
    path = bin_dir / name
    if not path.is_file() or path.is_symlink() or _sha256_file(path) != expected:
      return False
  return True


def _download(url: str, size: int, expected: str) -> bytes:
  request = urllib.request.Request(url, headers={"User-Agent": "vamos-tailscale/1"})
  with urllib.request.urlopen(request, timeout=60) as response:
    payload = response.read(size + 1)
  if len(payload) != size:
    raise TailscaleError(f"Tailscale download is {len(payload)} bytes, expected {size}")
  if hashlib.sha256(payload).hexdigest() != expected:
    raise TailscaleError("Tailscale download SHA-256 mismatch")
  return payload


def ensure(pin: dict | None = None, bin_dir: Path = BIN_DIR, fetch=_download) -> Path:
  """Return the directory with verified binaries, downloading them when needed."""
  pin = pin or load_pin()
  if installed(pin, bin_dir):
    return bin_dir
  payload = fetch(pin["url"], int(pin["size"]), pin["sha256"])
  bin_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  staging = Path(tempfile.mkdtemp(prefix=".bin-", dir=bin_dir.parent))
  try:
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
      for member in archive.getmembers():
        name = Path(member.name).name
        if name not in BINARIES or not member.isfile():
          continue
        source = archive.extractfile(member)
        if source is None:
          raise TailscaleError(f"Tailscale archive entry {member.name} is unreadable")
        target = staging / name
        with target.open("wb") as output:
          shutil.copyfileobj(source, output)
        target.chmod(0o755)
    for name, expected in pin["binaries"].items():
      path = staging / name
      if not path.is_file() or _sha256_file(path) != expected:
        raise TailscaleError(f"Tailscale {name} SHA-256 mismatch")
    staging.chmod(0o755)
    if bin_dir.exists():
      shutil.rmtree(bin_dir)
    os.replace(staging, bin_dir)
  finally:
    if staging.exists():
      shutil.rmtree(staging)
  return bin_dir


def main(argv: list[str] | None = None) -> int:
  args = sys.argv[1:] if argv is None else argv
  if args != ["ensure"]:
    print("usage: vamos-tailscale ensure", file=sys.stderr)
    return 2
  if os.geteuid() != 0:
    print("vamos-tailscale must run as root", file=sys.stderr)
    return 1
  try:
    print(ensure())
  except Exception as exc:
    print(f"vamos-tailscale: {exc}", file=sys.stderr)
    return 1
  return 0
