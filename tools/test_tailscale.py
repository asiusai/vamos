#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "userspace/root/usr/lib"))

from vamos import tailscale  # noqa: E402


def archive(files: dict[str, bytes]) -> bytes:
  output = io.BytesIO()
  with tarfile.open(fileobj=output, mode="w:gz") as tar:
    for name, payload in files.items():
      info = tarfile.TarInfo(f"tailscale_1.0_arm64/{name}")
      info.size = len(payload)
      tar.addfile(info, io.BytesIO(payload))
  return output.getvalue()


class TailscaleInstallTest(unittest.TestCase):
  def setUp(self) -> None:
    self.temporary = tempfile.TemporaryDirectory()
    self.bin_dir = Path(self.temporary.name) / "tailscale/bin"
    self.files = {"tailscale": b"client", "tailscaled": b"daemon", "systemd/tailscaled.service": b"unit"}
    self.payload = archive(self.files)
    self.pin = {
      "url": "https://example.invalid/tailscale.tgz",
      "size": len(self.payload),
      "sha256": hashlib.sha256(self.payload).hexdigest(),
      "binaries": {name: hashlib.sha256(self.files[name]).hexdigest() for name in tailscale.BINARIES},
    }
    self.downloads = 0

  def tearDown(self) -> None:
    self.temporary.cleanup()

  def fetch(self, url: str, size: int, expected: str) -> bytes:
    self.downloads += 1
    self.assertEqual((size, expected), (len(self.payload), self.pin["sha256"]))
    return self.payload

  def test_downloads_once_and_installs_only_the_binaries(self) -> None:
    tailscale.ensure(self.pin, self.bin_dir, self.fetch)
    tailscale.ensure(self.pin, self.bin_dir, self.fetch)
    self.assertEqual(self.downloads, 1)
    self.assertEqual(sorted(path.name for path in self.bin_dir.iterdir()), ["tailscale", "tailscaled"])
    self.assertEqual((self.bin_dir / "tailscaled").read_bytes(), b"daemon")

  def test_changed_binary_is_replaced(self) -> None:
    tailscale.ensure(self.pin, self.bin_dir, self.fetch)
    (self.bin_dir / "tailscaled").write_bytes(b"tampered")
    tailscale.ensure(self.pin, self.bin_dir, self.fetch)
    self.assertEqual(self.downloads, 2)
    self.assertEqual((self.bin_dir / "tailscaled").read_bytes(), b"daemon")

  def test_wrong_binary_in_archive_is_rejected(self) -> None:
    self.pin["binaries"]["tailscaled"] = "0" * 64
    with self.assertRaises(tailscale.TailscaleError):
      tailscale.ensure(self.pin, self.bin_dir, self.fetch)
    self.assertFalse(self.bin_dir.exists())


if __name__ == "__main__":
  unittest.main()
