#!/usr/bin/env python3
from __future__ import annotations

from cryptography.hazmat.primitives.asymmetric import mldsa, ed25519
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import package_ota


class ImagePackagingTest(unittest.TestCase):
  def test_erofs_transfers_without_outer_compression_or_partition_padding(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      source = directory / "system.img"
      image = bytearray(4096)
      image[1024:1028] = b"\xe2\xe1\xf5\xe0"
      source.write_bytes(image)
      with mock.patch.object(package_ota, "OUTPUT_DIR", directory):
        result = package_ota.package_image("system", source, "https://images.example/objects")
      artifact = directory / result["url"].rsplit("/", 1)[1]
      self.assertEqual(artifact.read_bytes(), image)
      self.assertEqual(result["compression"], "none")
      self.assertEqual(result["size"], len(image))
      self.assertEqual(result["compressed_sha256"], result["sha256"])


HDIFFPATCH = package_ota.BUILD_DIR / "hdiffpatch"


@unittest.skipUnless((HDIFFPATCH / "hdiffz").is_file() and (HDIFFPATCH / "hpatchz").is_file(),
                     "run tools/build/hdiffpatch.sh build/hdiffpatch hdiffz hpatchz first")
class DeltaRoundTripTest(unittest.TestCase):
  def setUp(self) -> None:
    sys.path.insert(0, str(package_ota.ROOT / "userspace/root/usr/lib"))
    from vamos import update
    self.update = update
    self.temporary = tempfile.TemporaryDirectory()
    self.directory = Path(self.temporary.name)
    random = __import__("random").Random(7)
    self.old = bytes(random.getrandbits(8) for _ in range(256 * 1024))
    changed = bytearray(self.old)
    changed[1000:1004] = b"NEW!"
    self.new = bytes(changed[:100000]) + b"inserted" * 100 + bytes(changed[100000:])

  def tearDown(self) -> None:
    self.temporary.cleanup()

  def package(self) -> "update.Manifest":
    directory = self.directory
    (directory / "old.img").write_bytes(self.old)
    (directory / "system.img").write_bytes(self.new)
    entry = {"name": "system", "url": "system.img", "size": len(self.new), "compression": "none",
             "sha256": package_ota.sha256(directory / "system.img"), "compressed_size": len(self.new)}
    with mock.patch.object(package_ota, "OUTPUT_DIR", directory), mock.patch.object(package_ota, "MAX_DELTA_RATIO", 10):
      delta = package_ota.make_delta("system", directory / "old.img", directory / "system.img", entry, str(directory), HDIFFPATCH / "hdiffz")
    self.assertIsNotNone(delta)
    self.assertLess(delta["compressed_size"], len(self.new) // 10)
    delta["url"] = delta["url"].rsplit("/", 1)[1]
    entry["deltas"] = [delta]
    esp = {"name": "esp", "url": "esp.img", "size": 32, "sha256": "a" * 64, "compression": "none"}
    (directory / "vamos.json").write_text(json.dumps({
      "manifest_version": 1, "minimum_updater_version": 3, "product": "asius-v0", "version": "t",
      "partitions": [esp, entry]}))
    with mock.patch.object(self.update, "ESP_SIZE", 32):
      return self.update.load_manifest(str(directory / "vamos.json"), allow_unsigned=True)

  def install(self, manifest, active: bytes) -> tuple[str, bytes]:
    spec = next(image for image in manifest.images if image.name == "system")
    (self.directory / "active.img").write_bytes(active)
    target = self.directory / "target.img"
    target.write_bytes(b"\0" * (len(self.new) + 4096))
    with mock.patch.object(self.update, "HPATCHZ", HDIFFPATCH / "hpatchz"), \
         mock.patch.object(self.update, "STATE_DIR", self.directory / "state"), \
         mock.patch.object(self.update, "log"):
      method = self.update.install_image(spec, self.directory / "active.img", target)
    return method, target.read_bytes()[:len(self.new)]

  def test_delta_applies_on_the_exact_source(self) -> None:
    manifest = self.package()
    method, written = self.install(manifest, self.old)
    self.assertEqual(method, "delta")
    self.assertEqual(written, self.new)

  def test_other_source_takes_the_full_image(self) -> None:
    manifest = self.package()
    method, written = self.install(manifest, self.old[::-1])
    self.assertEqual(method, "full")
    self.assertEqual(written, self.new)

  def test_corrupt_delta_falls_back_to_the_full_image(self) -> None:
    manifest = self.package()
    spec = next(image for image in manifest.images if image.name == "system")
    path = Path(spec.deltas[0].source.removeprefix("file://"))
    payload = bytearray(path.read_bytes())
    payload[-20] ^= 1
    path.write_bytes(payload)
    method, written = self.install(manifest, self.old)
    self.assertEqual(method, "full")
    self.assertEqual(written, self.new)


class ManifestSigningTest(unittest.TestCase):
  def test_mldsa_signature_rejects_tampering_and_classical_keys(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      private_key = directory / "private.pem"
      public_key = directory / "public.pem"
      manifest = directory / "vamos.json"
      manifest.write_bytes(b'{"version":"test"}\n')
      key = mldsa.MLDSA65PrivateKey.generate()
      private_key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
      signature = package_ota.sign_manifest(manifest, private_key)
      self.assertEqual(signature.stat().st_size, 3309)
      key.public_key().verify(signature.read_bytes(), manifest.read_bytes())
      with self.assertRaises(InvalidSignature):
        key.public_key().verify(signature.read_bytes(), manifest.read_bytes() + b" ")
      old = ed25519.Ed25519PrivateKey.generate()
      private_key.write_bytes(old.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
      with self.assertRaises(ValueError):
        package_ota.sign_manifest(manifest, private_key)


if __name__ == "__main__":
  unittest.main()
