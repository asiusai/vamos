#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import lzma
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "userspace/root/usr/lib"))
from vamos.signatures import sign, verify

BUILD_DIR = ROOT / "build"
OUTPUT_DIR = BUILD_DIR / "ota"
PRODUCT = "asius-v0"
MANIFEST_VERSION = 1
UPDATER_VERSION = 3
CHUNK_SIZE = 4 * 1024 * 1024
PUBLIC_KEY = ROOT / "userspace/root/usr/share/vamos/update-public.pem"
HDIFFZ = BUILD_DIR / "hdiffpatch/hdiffz"
DELTA_CACHE = BUILD_DIR / "ota-previous"
# A delta must save real download: otherwise devices take the full image.
MAX_DELTA_RATIO = 0.7
IMAGE_SIZES = {
  "esp": 256 * 1024 * 1024,
  "system": 10 * 1024 * 1024 * 1024,
}


def sha256(path: Path) -> str:
  digest = hashlib.sha256()
  with path.open("rb", buffering=0) as source:
    while chunk := source.read(CHUNK_SIZE):
      digest.update(chunk)
  return digest.hexdigest()


def compress_image(source: Path, destination: Path, level: str = "-1") -> None:
  temporary = destination.with_suffix(destination.suffix + ".tmp")
  try:
    with temporary.open("wb") as compressed:
      subprocess.run(
        ["xz", "-T0", level, "--check=crc64", "--stdout", str(source)],
        check=True,
        stdout=compressed,
      )
    os.replace(temporary, destination)
  finally:
    temporary.unlink(missing_ok=True)


def package_image(name: str, source: Path, base_url: str) -> dict:
  if not source.is_file():
    raise FileNotFoundError(f"missing {source}; build it first")
  size = source.stat().st_size
  if (name == "esp" and size != IMAGE_SIZES[name]) or (name == "system" and not 0 < size <= IMAGE_SIZES[name]):
    raise ValueError(f"{source} is {source.stat().st_size} bytes, expected {IMAGE_SIZES[name]}")
  raw_hash = sha256(source)
  with source.open("rb") as image:
    image.seek(1024)
    erofs = name == "system" and image.read(4) == b"\xe2\xe1\xf5\xe0"
  filename = f"{name}-{raw_hash}.img" + ("" if erofs else ".xz")
  destination = OUTPUT_DIR / filename
  if destination.is_file():
    print(f"Reusing {destination.name}")
  elif erofs:
    shutil.copyfile(source, destination)
  else:
    print(f"Compressing {source.name} -> {destination.name}")
    compress_image(source, destination)
  return {
    "name": name,
    "url": f"{base_url.rstrip('/')}/{filename}",
    "size": source.stat().st_size,
    "sha256": raw_hash,
    "compression": "none" if erofs else "xz",
    "compressed_size": destination.stat().st_size,
    "compressed_sha256": sha256(destination),
  }


def read_source(source: str) -> bytes:
  parsed = urllib.parse.urlparse(source)
  if parsed.scheme == "https":
    request = urllib.request.Request(source, headers={"User-Agent": "vamos-package-ota/1"})
    with urllib.request.urlopen(request, timeout=120) as response:
      return response.read()
  if parsed.scheme:
    raise ValueError(f"unsupported source {source}")
  return Path(source).read_bytes()


def load_previous_manifest(source: str) -> tuple[dict, str]:
  """Load a published manifest. Remote manifests must carry a valid release signature."""
  payload = read_source(source)
  if urllib.parse.urlparse(source).scheme == "https":
    verify(payload, read_source(source + ".sig"), PUBLIC_KEY.read_bytes())
  return json.loads(payload), source


def fetch_previous_image(entry: dict, base: str) -> Path:
  """Return the exact bytes a device runs for this manifest entry (cached by SHA-256)."""
  DELTA_CACHE.mkdir(parents=True, exist_ok=True)
  path = DELTA_CACHE / f"{entry['sha256']}.img"
  if path.is_file() and sha256(path) == entry["sha256"]:
    return path
  url = entry["url"]
  if not urllib.parse.urlparse(url).scheme and urllib.parse.urlparse(base).scheme:
    url = urllib.parse.urljoin(base, url)
  elif not urllib.parse.urlparse(url).scheme:
    url = str(Path(base).parent / url)
  temporary = path.with_suffix(".tmp")
  payload = read_source(url)
  if entry.get("compression") == "xz":
    payload = lzma.decompress(payload)
  temporary.write_bytes(payload)
  if sha256(temporary) != entry["sha256"] or temporary.stat().st_size != int(entry["size"]):
    temporary.unlink()
    raise ValueError(f"previous {entry['name']} image does not match its manifest")
  os.replace(temporary, path)
  return path


def make_delta(name: str, old: Path, new: Path, new_entry: dict, base_url: str, hdiffz: Path = HDIFFZ) -> dict | None:
  """Create an xz-compressed HDiffPatch diff from old to new, or None if it saves too little."""
  old_hash = sha256(old)
  diff = OUTPUT_DIR / f".{name}-{old_hash[:16]}.hdiff"
  try:
    subprocess.run([str(hdiffz), "-s-64", "-f", str(old), str(new), str(diff)], check=True, stdout=subprocess.DEVNULL)
    diff_hash = sha256(diff)
    filename = f"{name}-delta-{diff_hash}.hdiff.xz"
    destination = OUTPUT_DIR / filename
    if not destination.is_file():
      compress_image(diff, destination, level="-9")
    entry = {
      "url": f"{base_url.rstrip('/')}/{filename}",
      "from_sha256": old_hash,
      "from_size": old.stat().st_size,
      "size": diff.stat().st_size,
      "sha256": diff_hash,
      "compression": "xz",
      "compressed_size": destination.stat().st_size,
      "compressed_sha256": sha256(destination),
    }
  finally:
    diff.unlink(missing_ok=True)
  if entry["compressed_size"] > MAX_DELTA_RATIO * new_entry["compressed_size"]:
    print(f"{name}: delta from {old_hash[:12]} saves too little, devices take the full image")
    (OUTPUT_DIR / filename).unlink(missing_ok=True)
    return None
  print(f"{name}: delta from {old_hash[:12]} is {entry['compressed_size']} bytes "
        f"(full {new_entry['compressed_size']})")
  return entry


def add_deltas(partitions: list[dict], sources: list[str], base_url: str, hdiffz: Path = HDIFFZ) -> None:
  if sources and not hdiffz.is_file():
    subprocess.run([str(ROOT / "tools/build/hdiffpatch.sh"), str(hdiffz.parent), "hdiffz"], check=True)
  images = {"esp": BUILD_DIR / "esp.img", "system": BUILD_DIR / "system.img"}
  for source in sources:
    previous, base = load_previous_manifest(source)
    previous_entries = {entry["name"]: entry for entry in previous["partitions"]}
    for partition in partitions:
      # The installer writes the slot label and boot control into the ESP, so an
      # installed ESP never equals its published image: only the system gets deltas.
      if partition["name"] != "system":
        continue
      old_entry = previous_entries.get(partition["name"])
      if old_entry is None or old_entry["sha256"] == partition["sha256"]:
        continue
      if any(delta["from_sha256"] == old_entry["sha256"] for delta in partition.get("deltas", [])):
        continue
      old = fetch_previous_image(old_entry, base)
      delta = make_delta(partition["name"], old, images[partition["name"]], partition, base_url, hdiffz)
      if delta is not None:
        partition.setdefault("deltas", []).append(delta)


def sign_manifest(manifest_path: Path, signing_key: Path) -> Path:
  if not signing_key.is_file():
    raise FileNotFoundError(f"missing OTA signing key: {signing_key}")
  signature_path = Path(f"{manifest_path}.sig")
  temporary = signature_path.with_suffix(signature_path.suffix + ".tmp")
  try:
    temporary.write_bytes(sign(manifest_path.read_bytes(), signing_key.read_bytes()))
    os.replace(temporary, signature_path)
  finally:
    temporary.unlink(missing_ok=True)
  return signature_path


def main() -> None:
  parser = argparse.ArgumentParser(description="Package a full vamOS A/B update")
  parser.add_argument(
    "--base-url",
    default=os.environ.get("VAMOS_OTA_BASE_URL", "https://dist.asius.ai/vamos/objects"),
    help="public URL prefix containing the content-addressed image objects",
  )
  parser.add_argument(
    "--version",
    default=(ROOT / "userspace/root/VERSION").read_text(encoding="utf-8").strip(),
  )
  parser.add_argument(
    "--signing-key",
    type=Path,
    default=Path(os.environ["VAMOS_OTA_SIGNING_KEY"]) if os.environ.get("VAMOS_OTA_SIGNING_KEY") else None,
    help="ML-DSA-65 private PEM key (or set VAMOS_OTA_SIGNING_KEY)",
  )
  parser.add_argument(
    "--delta-from",
    action="append",
    default=[],
    metavar="MANIFEST",
    help="published manifest (URL or path) of a release to build deltas from; repeatable",
  )
  args = parser.parse_args()

  OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
  partitions = [
    package_image("esp", BUILD_DIR / "esp.img", args.base_url),
    package_image("system", BUILD_DIR / "system.img", args.base_url),
  ]
  add_deltas(partitions, args.delta_from, args.base_url)
  manifest = {
    "manifest_version": MANIFEST_VERSION,
    "minimum_updater_version": UPDATER_VERSION,
    "product": PRODUCT,
    "version": args.version,
    "partitions": partitions,
  }
  manifest_path = OUTPUT_DIR / "vamos.json"
  manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  (OUTPUT_DIR / "VERSION").write_text(args.version + "\n", encoding="utf-8")
  print(f"Wrote {manifest_path}")
  if args.signing_key is not None:
    signature_path = sign_manifest(manifest_path, args.signing_key)
    print(f"Signed {manifest_path.name} -> {signature_path.name}")
  else:
    # Never leave an old signature beside a newly generated manifest.
    Path(f"{manifest_path}.sig").unlink(missing_ok=True)
    print("OTA manifest is unsigned (remote installs require --signing-key)")


if __name__ == "__main__":
  main()
