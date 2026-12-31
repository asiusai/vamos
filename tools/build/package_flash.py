#!/usr/bin/env python3
"""Package the VamOS factory disk for the browser and CLI flashers."""

from __future__ import annotations

import argparse
import hashlib
import json
import lzma
import os
from pathlib import Path
from typing import BinaryIO


ROOT = Path(__file__).resolve().parents[2]
BUILD_DIR = ROOT / "build"
OUTPUT_DIR = BUILD_DIR / "flash-ufs"
OBJECT_CACHE: dict[str, dict] = {}
PRODUCT = "asius-v0"
MANIFEST_VERSION = 3
# Keep each browser allocation modest while avoiding thousands of individual
# HTTP requests and Firehose program commands for a full factory disk.
CHUNK_SIZE = 16 * 1024 * 1024
DEFAULT_SECTOR_SIZE = 4096
SUPPORTED_SECTOR_SIZES = (4096,)
PROGRAMMER = ROOT / "firmware-dragon/flat_build/spinor/dragon-q6a/prog_firehose_ddr.elf"

def sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
  temporary = path.with_suffix(path.suffix + ".tmp")
  try:
    temporary.write_bytes(data)
    os.replace(temporary, path)
  finally:
    temporary.unlink(missing_ok=True)


def load_object_cache(manifest_path: Path) -> dict[str, dict]:
  """Load verified-object metadata from the previous local manifest."""
  try:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("manifest_version") != MANIFEST_VERSION:
      return {}
    operations = manifest["base"]["operations"]
  except (KeyError, OSError, TypeError, json.JSONDecodeError):
    return {}
  if not isinstance(operations, list):
    return {}

  cache = {}
  conflicts = set()
  for operation in operations:
    if not isinstance(operation, dict):
      continue
    if operation.get("operation") != "program":
      continue
    try:
      url = operation["url"]
      if not isinstance(url, str):
        continue
      filename = url.rsplit("/", 1)[-1]
      raw_hash = operation["sha256"]
      metadata = {
        "compressed_sha256": operation["compressed_sha256"],
        "compressed_size": operation["compressed_size"],
        "sha256": raw_hash,
        "size": operation["size"],
      }
    except (KeyError, TypeError):
      continue
    if filename != f"chunk-{raw_hash}.img.xz":
      continue
    if filename in cache and cache[filename] != metadata:
      cache.pop(filename)
      conflicts.add(filename)
    elif filename not in conflicts:
      cache[filename] = metadata
  return cache


def package_programmer(source: Path, base_url: str) -> dict:
  if not source.is_file():
    raise FileNotFoundError(f"missing Firehose programmer: {source}")
  data = source.read_bytes()
  if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
    raise ValueError(f"{source} is a Git LFS pointer; fetch LFS objects first")
  digest = sha256_bytes(data)
  filename = f"programmer-{digest}.bin"
  atomic_write(OUTPUT_DIR / filename, data)
  return {
    "sha256": digest,
    "size": len(data),
    "url": f"{base_url.rstrip('/')}/{filename}",
  }


def program_operation(raw: bytes, offset: int, base_url: str) -> dict:
  raw_hash = sha256_bytes(raw)
  # Name by the raw content so an interrupted or repeated release can reuse a
  # previously compressed object without spending minutes recompressing it.
  filename = f"chunk-{raw_hash}.img.xz"
  destination = OUTPUT_DIR / filename
  if destination.exists():
    compressed = destination.read_bytes()
    cached = OBJECT_CACHE.get(filename)
    cache_matches = cached == {
      "compressed_sha256": sha256_bytes(compressed),
      "compressed_size": len(compressed),
      "sha256": raw_hash,
      "size": len(raw),
    }
    if not cache_matches:
      try:
        if lzma.decompress(compressed) != raw:
          raise ValueError(f"cached flash object does not match its name: {destination}")
      except lzma.LZMAError as error:
        raise ValueError(f"cached flash object is invalid: {destination}") from error
  else:
    compressed = lzma.compress(raw, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=1)
    atomic_write(destination, compressed)
  compressed_hash = sha256_bytes(compressed)
  return {
    "compressed_sha256": compressed_hash,
    "compressed_size": len(compressed),
    "compression": "xz",
    "offset": offset,
    "operation": "program",
    "sha256": raw_hash,
    "size": len(raw),
    "url": f"{base_url.rstrip('/')}/{filename}",
  }


def read_chunk(source: BinaryIO) -> bytes:
  return source.read(CHUNK_SIZE)


def package_base_image(
  source: Path,
  base_url: str,
  sector_size: int = DEFAULT_SECTOR_SIZE,
  persist: dict | None = None,
) -> tuple[list[dict], int]:
  """Package only ranges outside the reserved device identity partition."""
  if not source.is_file():
    raise FileNotFoundError(f"missing {source}; run ./vamos build disk first")
  image_size = source.stat().st_size
  if sector_size not in SUPPORTED_SECTOR_SIZES:
    raise ValueError(f"unsupported factory sector size: {sector_size}")
  if image_size == 0 or image_size % sector_size:
    raise ValueError(f"factory image size must be a non-zero multiple of {sector_size}")

  if persist is None:
    raise ValueError("factory layout must reserve persist")
  begin, length = persist["offset"], persist["size"]
  if begin <= 0 or length <= 0 or begin % sector_size or length % sector_size or begin + length >= image_size:
    raise ValueError("invalid persist range")
  ranges = [(0, begin), (begin + length, image_size)]
  operations = []
  with source.open("rb", buffering=0) as image:
    for start, end in ranges:
      offset = start
      image.seek(start)
      while offset < end:
        raw = image.read(min(CHUNK_SIZE, end - offset))
        if not raw:
          raise ValueError("factory image ended early")
        if raw.count(0) == len(raw):
          operations.append({"offset": offset, "operation": "erase", "size": len(raw)})
        else:
          operations.append(program_operation(raw, offset, base_url))
        offset += len(raw)

  return operations, image_size


def load_layout(path: Path) -> dict:
  try:
    layout = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError) as error:
    raise ValueError(f"invalid factory layout {path}: {error}") from error
  if layout.get("sector_size") not in SUPPORTED_SECTOR_SIZES:
    raise ValueError("factory layout has an unsupported sector size")
  userdata = layout.get("partitions", {}).get("userdata", {})
  if not isinstance(userdata.get("start_sector"), int) or userdata["start_sector"] <= 0:
    raise ValueError("factory layout has no userdata start sector")
  return layout


def prune_unreferenced_objects(manifest: dict) -> None:
  """Keep rerun output upload-safe without discarding reusable objects early."""
  referenced = {manifest["programmer"]["url"].rsplit("/", 1)[-1]}
  for operation in manifest["base"]["operations"]:
    if operation["operation"] == "program":
      referenced.add(operation["url"].rsplit("/", 1)[-1])
  for pattern in ("chunk-*.img.xz", "programmer-*.bin"):
    for path in OUTPUT_DIR.glob(pattern):
      if path.name not in referenced:
        path.unlink()


def main() -> None:
  global OBJECT_CACHE, OUTPUT_DIR
  parser = argparse.ArgumentParser(description="Package a signed-manifest-ready Asius v0 browser flash image")
  parser.add_argument(
    "--base-url",
    default=os.environ.get("VAMOS_FLASH_BASE_URL", "https://dist.asius.ai/vamos/flash/objects"),
  )
  parser.add_argument("--image", type=Path, default=BUILD_DIR / "dragon-ufs.img")
  parser.add_argument("--layout", type=Path, default=BUILD_DIR / "factory-layout-ufs.json")
  parser.add_argument("--programmer", type=Path, default=PROGRAMMER)
  parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
  parser.add_argument(
    "--version",
    default=(ROOT / "userspace/root/VERSION").read_text(encoding="utf-8").strip(),
  )
  args = parser.parse_args()

  OUTPUT_DIR = args.output_dir
  OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
  OBJECT_CACHE = load_object_cache(OUTPUT_DIR / "flash.json")
  layout = load_layout(args.layout)
  sector_size = layout["sector_size"]
  persist_layout = layout["partitions"]["persist"]
  persist = {"offset": persist_layout["start_sector"] * sector_size, "size": persist_layout["sectors"] * sector_size}
  operations, image_size = package_base_image(args.image, args.base_url, sector_size, persist)
  manifest = {
    "base": {
      "image": {"size": image_size},
      "operations": operations,
    },
    "persist": persist,
    "chunk_size": CHUNK_SIZE,
    "manifest_version": MANIFEST_VERSION,
    "product": PRODUCT,
    "programmer": package_programmer(args.programmer, args.base_url),
    "sector_size": sector_size,
    "version": args.version,
  }
  manifest_path = OUTPUT_DIR / "flash.json"
  atomic_write(manifest_path, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
  prune_unreferenced_objects(manifest)
  print(
    f"Wrote {manifest_path}: {len(operations)} base operations, {image_size} bytes"
  )


if __name__ == "__main__":
  main()
