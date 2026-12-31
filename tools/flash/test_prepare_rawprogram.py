from __future__ import annotations

import hashlib
import json
import lzma
import tempfile
import unittest
from pathlib import Path

from prepare_rawprogram import factory_operations, prepare


class PrepareRawprogramTest(unittest.TestCase):
  def test_rejects_destructive_legacy_manifests(self) -> None:
    for version in (1, 2):
      with self.assertRaisesRegex(ValueError, "rebuild with persist"):
        factory_operations({"manifest_version": version, "sector_size": 4096})

  def test_accepts_ufs_sector_size(self) -> None:
    operations = [{"operation": "erase", "offset": 0, "size": 4096}]
    manifest = {
      "manifest_version": 3,
      "persist": {"offset": 1024 * 1024, "size": 4096},
      "sector_size": 4096,
      "base": {"operations": operations},
    }
    self.assertIs(factory_operations(manifest), operations)

  def test_rejects_overlapping_operations_and_accepts_adjacent_ranges(self) -> None:
    manifest = {
      "manifest_version": 3,
      "persist": {"offset": 1024 * 1024, "size": 4096},
      "sector_size": 4096,
      "base": {"operations": [
        {"operation": "erase", "offset": 0, "size": 8192},
        {"operation": "program", "offset": 4096, "size": 4096},
      ]},
    }
    with self.assertRaisesRegex(ValueError, "overlap"):
      factory_operations(manifest)

    manifest["base"]["operations"][1]["offset"] = 8192
    self.assertEqual(len(factory_operations(manifest)), 2)

  def test_operation_ranges_are_checked_per_lun(self) -> None:
    manifest = {
      "manifest_version": 3,
      "persist": {"offset": 1024 * 1024, "size": 4096},
      "sector_size": 4096,
      "base": {"operations": [
        {"operation": "erase", "offset": 0, "size": 4096, "lun": 0},
        {"operation": "program", "offset": 0, "size": 4096, "lun": 1},
      ]},
    }
    self.assertEqual(len(factory_operations(manifest)), 2)

  def test_rejects_unaligned_ufs_operation(self) -> None:
    manifest = {
      "manifest_version": 3,
      "persist": {"offset": 1024 * 1024, "size": 4096},
      "sector_size": 4096,
      "base": {"operations": [{"operation": "program", "offset": 512, "size": 4096}]},
    }
    with self.assertRaisesRegex(ValueError, "aligned"):
      factory_operations(manifest)

  def test_reuses_verified_prepared_image_and_rebuilds_changed_output(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      root = Path(temporary)
      raw = b"asius-v0" + bytes(4096 - len("asius-v0"))
      compressed = lzma.compress(raw)
      source = root / "object.img.xz"
      source.write_bytes(compressed)
      manifest_path = root / "flash.json"
      manifest_path.write_text(json.dumps({
        "manifest_version": 3,
      "persist": {"offset": 1024 * 1024, "size": 4096},
        "sector_size": 4096,
        "base": {"operations": [{
          "compressed_sha256": hashlib.sha256(compressed).hexdigest(),
          "compressed_size": len(compressed),
          "offset": 4096,
          "operation": "program",
          "sha256": hashlib.sha256(raw).hexdigest(),
          "size": len(raw),
          "url": f"https://updates.example/{source.name}",
        }]},
      }))
      output = root / "prepared"

      self.assertFalse(prepare(manifest_path, output))
      self.assertTrue(prepare(manifest_path, output))
      manifest = json.loads(manifest_path.read_text())
      manifest["unrelated_release_metadata"] = "changed"
      manifest_path.write_text(json.dumps(manifest))
      self.assertTrue(prepare(manifest_path, output))
      chunk = output / "chunk-00000.img"
      chunk.write_bytes(bytes(len(raw)))
      self.assertFalse(prepare(manifest_path, output))
      self.assertEqual(chunk.read_bytes(), raw)


if __name__ == "__main__":
  unittest.main()
