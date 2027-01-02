#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import contextlib
import io
import json
import lzma
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import mldsa


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "userspace/root/usr/lib"))

from vamos import update
from vamos import boot
from vamos import bootdiag


class ManifestTest(unittest.TestCase):
  def test_relative_manifest_sources(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      manifest_path = directory / "vamos.json"
      manifest_path.write_text(json.dumps({
        "manifest_version": 1,
        "minimum_updater_version": 1,
        "product": update.PRODUCT,
        "version": "test-1",
        "partitions": [
          {"name": "esp", "url": "esp.img.xz", "size": 32, "sha256": "a" * 64, "compression": "xz"},
          {"name": "system", "url": "system.img.xz", "size": 64, "sha256": "b" * 64, "compression": "xz"},
        ],
      }))
      with mock.patch.object(update, "ESP_SIZE", 32), mock.patch.object(update, "SYSTEM_SIZE", 64):
        with self.assertRaises(update.UpdateError):
          update.load_manifest(str(manifest_path))
        manifest = update.load_manifest(str(manifest_path), allow_unsigned=True)

      self.assertEqual(manifest.version, "test-1")
      self.assertEqual(manifest.images[0].source, (directory / "esp.img.xz").as_uri())
      self.assertEqual(manifest.images[1].source, (directory / "system.img.xz").as_uri())

  def test_rejects_wrong_product_and_duplicate_partition(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      path = Path(temporary) / "bad.json"
      path.write_text(json.dumps({
        "manifest_version": 1,
        "product": "wrong-board",
        "partitions": [],
      }))
      with self.assertRaises(update.UpdateError):
        update.load_manifest(str(path), allow_unsigned=True)

  def test_rejects_legacy_dragon_product(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      path = Path(temporary) / "legacy.json"
      path.write_text(json.dumps({
        "manifest_version": 1,
        "minimum_updater_version": 1,
        "product": "radxa-dragon-q6a",
        "version": "legacy-test",
        "partitions": [
          {"name": "esp", "url": "esp.img.xz", "size": 32, "sha256": "a" * 64, "compression": "xz"},
          {"name": "system", "url": "system.img.xz", "size": 64, "sha256": "b" * 64, "compression": "xz"},
        ],
      }))
      with mock.patch.object(update, "ESP_SIZE", 32), mock.patch.object(update, "SYSTEM_SIZE", 64):
        with self.assertRaises(update.UpdateError):
          update.load_manifest(str(path), allow_unsigned=True)

  def test_local_directory_with_raw_and_xz_images(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      esp = b"E" * 32
      system = b"S" * 64
      (directory / "esp.img").write_bytes(esp)
      with lzma.open(directory / "system.img.xz", "wb") as output:
        output.write(system)
      (directory / "VERSION").write_text("local-test\n")

      with mock.patch.object(update, "ESP_SIZE", len(esp)), mock.patch.object(update, "SYSTEM_SIZE", len(system)):
        manifest = update.manifest_from_directory(directory)

      self.assertEqual(manifest.version, "local-test")
      self.assertEqual(manifest.images[0].sha256, hashlib.sha256(esp).hexdigest())
      self.assertEqual(manifest.images[1].sha256, hashlib.sha256(system).hexdigest())

  def test_local_system_can_be_smaller_than_its_partition(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      path = Path(temporary) / "system.img"
      path.write_bytes(b"compressed filesystem")
      with mock.patch.object(update, "SYSTEM_SIZE", 64):
        image = update.inspect_local_image(path, "system")
        self.assertEqual(image.size, path.stat().st_size)
        path.write_bytes(b"x" * 65)
        with self.assertRaises(update.UpdateError):
          update.inspect_local_image(path, "system")
        path.write_bytes(b"")
        with self.assertRaises(update.UpdateError):
          update.inspect_local_image(path, "system")

  def test_system_mount_is_read_only_erofs(self) -> None:
    commands = []

    def run(command, **kwargs):
      commands.append(command)
      return subprocess.CompletedProcess(command, 0, stdout="erofs\n")

    with mock.patch.object(update, "run", side_effect=run):
      with update.mounted_read_only(Path("/dev/test")):
        pass
    mount = next(command for command in commands if command[0] == "mount")
    self.assertEqual(mount[1:6], ["-t", "erofs", "-o", "ro", "/dev/test"])

  def test_local_manifest_reuses_host_hashes(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      (directory / "vamos.json").write_text(json.dumps({
        "manifest_version": 1,
        "minimum_updater_version": 2,
        "product": update.PRODUCT,
        "version": "erofs-test",
        "partitions": [
          {"name": "esp", "url": "esp.img.xz", "size": update.ESP_SIZE,
           "sha256": "a" * 64, "compression": "xz"},
          {"name": "system", "url": "system.img", "size": 4096,
           "sha256": "b" * 64, "compression": "none"},
        ],
      }))
      with mock.patch.object(update, "inspect_local_image", side_effect=AssertionError("redundant image read")):
        manifest = update.manifest_from_directory(directory)
      self.assertEqual(manifest.images[1].size, 4096)
      self.assertEqual(manifest.images[1].source, (directory / "system.img").as_uri())

  def test_remote_manifest_requires_valid_signature(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      private_key = directory / "private.pem"
      public_key = directory / "public.pem"
      manifest_path = directory / "vamos.json"
      signature_path = directory / "vamos.json.sig"
      payload = json.dumps({
        "manifest_version": 1,
        "minimum_updater_version": 1,
        "product": update.PRODUCT,
        "version": "signed-test",
        "partitions": [
          {"name": "esp", "url": "esp.img.xz", "size": 32, "sha256": "a" * 64, "compression": "xz"},
          {"name": "system", "url": "system.img.xz", "size": 64, "sha256": "b" * 64, "compression": "xz"},
        ],
      }).encode()
      manifest_path.write_bytes(payload)
      key = mldsa.MLDSA65PrivateKey.generate()
      public_key.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
      signature = key.sign(payload)


      with (
        mock.patch.object(update, "UPDATE_PUBLIC_KEY", public_key),
        mock.patch.object(update, "ESP_SIZE", 32),
        mock.patch.object(update, "SYSTEM_SIZE", 64),
        mock.patch.object(update, "_read_url_bytes", side_effect=[payload, signature]),
      ):
        manifest = update.load_manifest("https://updates.example/vamos.json")
      self.assertEqual(manifest.version, "signed-test")

      with (
        mock.patch.object(update, "UPDATE_PUBLIC_KEY", public_key),
        mock.patch.object(update, "_read_url_bytes", side_effect=[payload + b" ", signature]),
      ):
        with self.assertRaises(update.UpdateError):
          update.load_manifest("https://updates.example/vamos.json")

      with self.assertRaises(update.UpdateError):
        update.load_manifest("http://updates.example/vamos.json")
      with self.assertRaises(update.UpdateError):
        with update.open_image(update.ImageSpec("system", "http://updates.example/system.img", 64, "b" * 64, "none")):
          pass


class StateFileTest(unittest.TestCase):
  def test_atomic_state_is_readable_by_device_services(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      state_file = Path(temporary) / "state.json"
      update.atomic_write_json(state_file, {"state": "writing"})
      self.assertEqual(state_file.stat().st_mode & 0o777, 0o644)


class DiskPathTest(unittest.TestCase):
  def test_partition_names_cover_ufs_scsi_disks(self) -> None:
    self.assertEqual(update.disk_partition(5, Path("/dev/sda")), Path("/dev/sda5"))

  def test_rejects_nvme_disks(self) -> None:
    with self.assertRaises(update.UpdateError):
      update.disk_partition(5, Path("/dev/nvme0n1"))

  def test_rejects_emmc_disks(self) -> None:
    with self.assertRaises(update.UpdateError):
      update.disk_partition(5, Path("/dev/mmcblk0"))

  def test_slot_partitions_are_selected_from_system_disk(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      disk = Path(temporary) / "sda"
      for number in range(1, 6):
        Path(f"{disk}{number}").touch()
      with mock.patch.object(update, "DISK", disk), \
           mock.patch.object(update, "_supported_system_disk", return_value=True):
        self.assertEqual(update.partition_path("a", "esp"), Path(f"{disk}1"))
        self.assertEqual(update.partition_path("a", "system"), Path(f"{disk}2"))
        self.assertEqual(update.partition_path("b", "esp"), Path(f"{disk}3"))
        self.assertEqual(update.partition_path("b", "system"), Path(f"{disk}4"))

  def test_slot_fallback_does_not_require_the_other_root_partition(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      disk = Path(temporary) / "sda"
      root_b = Path(f"{disk}4")
      root_b.touch()
      with (
        mock.patch.object(update, "DISK", disk),
        mock.patch.object(update, "_supported_system_disk", return_value=True),
        mock.patch.object(update, "cmdline", return_value="rootwait"),
        mock.patch.object(update, "run", return_value=subprocess.CompletedProcess([], 0, f"{root_b}\n", "")),
      ):
        self.assertEqual(update.current_slot(), "b")

  def test_layout_rejects_userdata_mounted_from_another_disk(self) -> None:
    def fake_run(command, **kwargs):
      if command[0] == "blockdev":
        return subprocess.CompletedProcess(command, 0, "1\n", "")
      if command[0] == "findmnt":
        return subprocess.CompletedProcess(command, 0, "/dev/sdb5\n", "")
      raise AssertionError(command)

    with tempfile.TemporaryDirectory() as temporary:
      disk = Path(temporary) / "sda"
      for number in range(1, 6):
        Path(f"{disk}{number}").touch()
      with (
        mock.patch.object(update, "DISK", disk),
        mock.patch.object(update, "_supported_system_disk", return_value=True),
        mock.patch.object(update, "ESP_SIZE", 1),
        mock.patch.object(update, "SYSTEM_SIZE", 1),
        mock.patch.object(update, "partition_label", side_effect=["esp_a", "rootfs_a", "esp_b", "rootfs_b", "userdata"]),
        mock.patch.object(update, "run", side_effect=fake_run),
        mock.patch.object(update.os.path, "ismount", return_value=True),
      ):
        with self.assertRaisesRegex(update.UpdateError, "expected"):
          update.verify_layout()

  def test_layout_rejects_wrong_partition_numbering(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      disk = Path(temporary) / "sda"
      for number in range(1, 6):
        Path(f"{disk}{number}").touch()
      with (
        mock.patch.object(update, "DISK", disk),
        mock.patch.object(update, "_supported_system_disk", return_value=True),
        mock.patch.object(update, "partition_label", return_value="rootfs_a"),
      ):
        with self.assertRaisesRegex(update.UpdateError, "PARTLABEL"):
          update.verify_layout()


class LayoutInitializationTest(unittest.TestCase):
  def test_layout_is_marked_ready_only_after_boot_control_finishes(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      selector = directory / "BOOTAA64.EFI"
      ready_marker = directory / "vamos" / ".ab-ready"
      selector.write_bytes(b"selector")
      with (
        mock.patch.object(update, "BOOT_SELECTOR_SOURCE", selector),
        mock.patch.object(update, "LAYOUT_READY_MARKER", ready_marker),
        mock.patch.object(update, "current_slot", return_value="a"),
        mock.patch.object(update, "root_reference", side_effect=lambda slot: f"PARTLABEL=rootfs_{slot}"),
        mock.patch.object(update, "_install_selector_on_slot"),
        mock.patch.object(update, "set_boot_control", return_value=4) as set_control,
        mock.patch.object(update.os.path, "ismount", return_value=True),
        mock.patch.object(update.os, "sync"),
      ):
        update._finish_layout_initialization()

      set_control.assert_called_once_with("a")
      self.assertTrue(ready_marker.is_file())

  def test_compact_image_gpt_is_relocated_to_physical_disk_end(self) -> None:
    table = {"firstlba": 34, "lastlba": 100}
    relocated = {"firstlba": 34, "lastlba": 966}

    def fake_run(command, **kwargs):
      if command[:2] == ["blockdev", "--getsize64"]:
        return subprocess.CompletedProcess(command, 0, "512000\n", "")
      if command[:2] == ["blockdev", "--getss"]:
        return subprocess.CompletedProcess(command, 0, "512\n", "")
      return subprocess.CompletedProcess(command, 0, "", "")

    with (
      mock.patch.object(update, "run", side_effect=fake_run) as run,
      mock.patch.object(update, "_layout_json", return_value=relocated) as layout_json,
    ):
      self.assertIs(update._relocate_backup_gpt(table), relocated)

    run.assert_any_call([
      "sfdisk", "--no-reread", "--relocate", "gpt-bak-std", str(update.DISK),
    ], capture=False)
    run.assert_any_call(["blockdev", "--rereadpt", str(update.DISK)], check=False, capture=False)
    layout_json.assert_called_once_with()

  def test_ufs_gpt_uses_4k_entry_array_geometry(self) -> None:
    table = {"firstlba": 6, "lastlba": 500}
    relocated = {"firstlba": 6, "lastlba": 994}

    def fake_run(command, **kwargs):
      if command[:2] == ["blockdev", "--getsize64"]:
        return subprocess.CompletedProcess(command, 0, str(1000 * 4096) + "\n", "")
      if command[:2] == ["blockdev", "--getss"]:
        return subprocess.CompletedProcess(command, 0, "4096\n", "")
      return subprocess.CompletedProcess(command, 0, "", "")

    with (
      mock.patch.object(update, "run", side_effect=fake_run),
      mock.patch.object(update, "_layout_json", return_value=relocated),
    ):
      self.assertIs(update._relocate_backup_gpt(table), relocated)

  def test_factory_userdata_expands_to_relocated_disk_end(self) -> None:
    table = {
      "lastlba": 900,
      "partitions": [
        {"name": "esp_a", "start": 1, "size": 10},
        {"name": "rootfs_a", "start": 11, "size": 100},
        {"name": "esp_b", "start": 111, "size": 10},
        {"name": "rootfs_b", "start": 121, "size": 100},
        {
          "name": "userdata", "start": 221, "size": 280,
          "type": "linux", "uuid": "userdata-uuid",
        },
        {"name": "persist", "start": 217, "size": 4},
      ],
    }

    def fake_run(command, **kwargs):
      if command[:2] == ["sfdisk", "--dump"]:
        return subprocess.CompletedProcess(command, 0, "old table\n", "")
      if command[:2] == ["blockdev", "--getsize64"]:
        return subprocess.CompletedProcess(command, 0, str(680 * 4096) + "\n", "")
      if command[:2] == ["blockdev", "--getss"]:
        return subprocess.CompletedProcess(command, 0, "4096\n", "")
      return subprocess.CompletedProcess(command, 0, "", "")

    with tempfile.TemporaryDirectory() as temporary:
      partition = Path(temporary) / "disk5"
      backup = Path(temporary) / "partition-table-before-expand.sfdisk"
      partition.touch()
      with (
        mock.patch.object(update.os, "geteuid", return_value=0),
        mock.patch.object(update, "EXPAND_BACKUP", backup),
        mock.patch.object(update, "_layout_json", return_value=table),
        mock.patch.object(update, "_relocate_backup_gpt", return_value=table),
        mock.patch.object(update, "disk_partition", return_value=partition),
        mock.patch.object(update, "run", side_effect=fake_run) as run,
        mock.patch.object(update.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as subprocess_run,
      ):
        self.assertTrue(update.expand_userdata())
      self.assertFalse(backup.exists())

    partition_update = subprocess_run.call_args
    self.assertEqual(partition_update.args[0][3:5], ["-N", "5"])
    self.assertIn("start=221", partition_update.kwargs["input"])
    self.assertIn("size=680", partition_update.kwargs["input"])
    run.assert_any_call(["resize2fs", str(partition)], capture=False)

  def test_logical_sector_count_uses_device_sector_size(self) -> None:
    for sector_size in (512, 4096):
      with self.subTest(sector_size=sector_size):
        size_bytes = 31221760 * sector_size

        def fake_run(command, **kwargs):
          value = size_bytes if command[1] == "--getsize64" else sector_size
          return subprocess.CompletedProcess(command, 0, f"{value}\n", "")

        with mock.patch.object(update, "run", side_effect=fake_run):
          self.assertEqual(update._logical_sector_count(Path("/dev/test")), 31221760)

  def test_factory_userdata_expansion_is_noop_at_image_size(self) -> None:
    table = {
      "lastlba": 500,
      "partitions": [
        {"name": "esp_a"}, {"name": "rootfs_a"}, {"name": "esp_b"}, {"name": "rootfs_b"},
        {"name": "userdata", "start": 221, "size": 280},
      ],
    }
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "_layout_json", return_value=table),
      mock.patch.object(update, "_relocate_backup_gpt", return_value=table),
      mock.patch.object(update.subprocess, "run") as subprocess_run,
    ):
      self.assertFalse(update.expand_userdata())
    subprocess_run.assert_not_called()

  def test_interrupted_userdata_filesystem_expansion_resumes(self) -> None:
    table = {
      "lastlba": 500,
      "partitions": [
        {"name": "esp_a"}, {"name": "rootfs_a"}, {"name": "esp_b"}, {"name": "rootfs_b"},
        {"name": "userdata", "start": 221, "size": 280},
      ],
    }
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      partition = directory / "disk5"
      backup = directory / "partition-table-before-expand.sfdisk"
      partition.touch()
      backup.write_text("old table\n")
      with (
        mock.patch.object(update.os, "geteuid", return_value=0),
        mock.patch.object(update, "EXPAND_BACKUP", backup),
        mock.patch.object(update, "_layout_json", return_value=table),
        mock.patch.object(update, "_relocate_backup_gpt", return_value=table),
        mock.patch.object(update, "disk_partition", return_value=partition),
        mock.patch.object(update, "run") as run,
      ):
        self.assertTrue(update.expand_userdata())

      run.assert_called_once_with(["resize2fs", str(partition)], capture=False)
      self.assertFalse(backup.exists())

  def test_userdata_rsync_tolerates_files_vanishing(self) -> None:
    result = subprocess.CompletedProcess(["rsync"], 24)
    with mock.patch.object(update, "run", return_value=result) as run:
      update._rsync_userdata(Path("/source"), Path("/destination"))

    command = run.call_args.args[0]
    self.assertIn("--exclude=.tmp_value_*", command)

  def test_userdata_rsync_rejects_other_errors(self) -> None:
    result = subprocess.CompletedProcess(["rsync"], 23)
    with mock.patch.object(update, "run", return_value=result):
      with self.assertRaises(update.UpdateError):
        update._rsync_userdata(Path("/source"), Path("/destination"))

  def test_incomplete_ab_layout_resumes_userdata_migration(self) -> None:
    table = {
      "partitions": [
        {"name": "esp_a"},
        {"name": "rootfs_a"},
        {"name": "esp_b"},
        {"name": "rootfs_b"},
        {"name": "userdata"},
      ],
    }
    with tempfile.TemporaryDirectory() as temporary:
      marker = Path(temporary) / "vamos" / ".userdata"
      with (
        mock.patch.object(update.os, "geteuid", return_value=0),
        mock.patch.object(update, "USERDATA_MARKER", marker),
        mock.patch.object(update, "_layout_json", return_value=table),
        mock.patch.object(update, "_ensure_incomplete_layout_filesystems") as ensure_filesystems,
        mock.patch.object(update, "_migrate_userdata") as migrate,
        mock.patch.object(update, "_finish_layout_initialization") as finish,
      ):
        update.initialize_layout(confirm=True)

    ensure_filesystems.assert_called_once_with()
    migrate.assert_called_once_with(update.disk_partition(5))
    finish.assert_called_once_with()

  def test_incomplete_layout_only_formats_missing_filesystems(self) -> None:
    results = {
      str(update.disk_partition(3)): "vfat\n",
      str(update.disk_partition(4)): "ext4\n",
      str(update.disk_partition(5)): "",
    }

    def fake_run(command, **kwargs):
      if command[0] == "blkid":
        return subprocess.CompletedProcess(command, 0, results[command[-1]], "")
      return subprocess.CompletedProcess(command, 0, "", "")

    with mock.patch.object(update, "run", side_effect=fake_run) as run:
      update._ensure_incomplete_layout_filesystems()

    commands = [call.args[0] for call in run.call_args_list]
    self.assertIn(["mkfs.ext4", "-F", "-L", "VAMOS-DATA", str(update.disk_partition(5))], commands)
    self.assertNotIn(["mkfs.vfat", "-F", "32", "-n", "VAMOS-B", str(update.disk_partition(3))], commands)


class ImageWriteTest(unittest.TestCase):
  def test_write_all_retries_short_writes(self) -> None:
    class ShortWriter:
      def __init__(self) -> None:
        self.data = bytearray()
        self.calls = 0

      def write(self, data: memoryview) -> int:
        self.calls += 1
        count = min(3, len(data))
        self.data.extend(data[:count])
        return count

    writer = ShortWriter()
    update.write_all(writer, b"partial block write")
    self.assertEqual(writer.data, b"partial block write")
    self.assertGreater(writer.calls, 1)

  def test_write_all_rejects_zero_progress(self) -> None:
    class StalledWriter:
      def write(self, data: memoryview) -> int:
        return 0

    with self.assertRaisesRegex(OSError, "no progress"):
      update.write_all(StalledWriter(), b"payload")

  def test_customized_esp_payload_hash_check_rejects_modified_efi_file(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      esp = Path(temporary)
      payload = esp / "EFI/vamos/Image"
      payload.parent.mkdir(parents=True)
      payload.write_bytes(b"verified source EFI payload")
      (esp / "EFI/vamos/grubenv").write_bytes(b"before customization")
      expected = update.esp_payload_hashes(esp)

      payload.write_bytes(b"corrupted on-disk EFI payload")
      (esp / "EFI/vamos/grubenv").write_bytes(b"customized boot control")
      with self.assertRaisesRegex(update.UpdateError, "SHA-256 mismatch.*EFI/vamos/Image"):
        update.verify_esp_payload_hashes(esp, expected)

  def test_write_and_verify_xz_image(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      raw = bytes(range(256)) * 64
      source = directory / "system.img.xz"
      destination = directory / "target"
      destination.write_bytes(b"\xff" * len(raw))
      with lzma.open(source, "wb") as output:
        output.write(raw)
      spec = update.ImageSpec("system", source.as_uri(), len(raw), hashlib.sha256(raw).hexdigest(), "xz")

      progress: list[tuple[str, int]] = []
      with mock.patch.object(update, "block_size", return_value=len(raw)):
        update.write_image(spec, destination, progress_callback=lambda phase, percent: progress.append((phase, percent)))

      self.assertEqual(destination.read_bytes(), raw)
      self.assertIn(("writing", 100), progress)
      self.assertIn(("verifying", 100), progress)

  def test_hash_mismatch_is_rejected(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      source = directory / "esp.img"
      destination = directory / "target"
      source.write_bytes(b"source")
      destination.write_bytes(b"target")
      spec = update.ImageSpec("esp", source.as_uri(), 6, "0" * 64, "none")

      with mock.patch.object(update, "block_size", return_value=6):
        with self.assertRaises(update.UpdateError):
          update.write_image(spec, destination)

  def test_rejects_non_arm64_efi_image(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      image = Path(temporary) / "kernel"
      header = bytearray(4096)
      header[:2] = b"MZ"
      header[0x3c:0x40] = (128).to_bytes(4, "little")
      header[128:132] = b"PE\0\0"
      header[132:134] = (0x8664).to_bytes(2, "little")
      image.write_bytes(header)
      with self.assertRaises(update.UpdateError):
        update.verify_arm64_efi(image)

      header[132:134] = (0xaa64).to_bytes(2, "little")
      image.write_bytes(header)
      update.verify_arm64_efi(image)


class ActivationSafetyTest(unittest.TestCase):
  def setUp(self) -> None:
    self.temporary = tempfile.TemporaryDirectory()
    self.directory = Path(self.temporary.name)
    self.state_file = self.directory / "state.json"
    self.history_file = self.directory / "history.jsonl"
    self.trial_marker = self.directory / "vamos-trial-boot"
    self.healthy_marker = self.directory / "vamos-boot-healthy"
    self.healthy_marker.touch()
    self.cmdline_file = self.directory / "cmdline"
    self.cmdline_file.write_text("root=PARTLABEL=rootfs_a vamos.slot=a\n")
    self.stable_control = {"generation": 1, "active": "a", "pending": "", "phase": "stable"}
    self.manifest = update.Manifest(
      "test-2",
      (
        update.ImageSpec("esp", "file:///esp", 32, "a" * 64, "none"),
        update.ImageSpec("system", "file:///system", 64, "b" * 64, "none"),
      ),
      "file:///vamos.json",
    )
    self.state_patches = (
      mock.patch.object(update, "STATE_DIR", self.directory),
      mock.patch.object(update, "STATE_FILE", self.state_file),
      mock.patch.object(update, "HISTORY_FILE", self.history_file),
      mock.patch.object(update, "TRIAL_MARKER", self.trial_marker),
      mock.patch.object(update, "HEALTHY_MARKER", self.healthy_marker),
      mock.patch.object(update, "CMDLINE_FILE", self.cmdline_file),
    )
    for patcher in self.state_patches:
      patcher.start()

  def tearDown(self) -> None:
    for patcher in reversed(self.state_patches):
      patcher.stop()
    self.temporary.cleanup()

  def test_activation_only_occurs_after_both_images_verify(self) -> None:
    writes: list[str] = []
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "rollback_boot", return_value=2) as rollback,
      mock.patch.object(update, "write_image", side_effect=lambda spec, destination, progress_callback=None: writes.append(spec.name)),
      mock.patch.object(update, "read_esp_payload_hashes", return_value={"EFI/vamos/Image": "a" * 64}),
      mock.patch.object(update, "prepare_disk_selector", return_value=3) as prepare_selector,
      mock.patch.object(update, "verify_system_contents"),
      mock.patch.object(update, "verify_esp_contents"),
      mock.patch.object(update, "activate_staged", return_value={"state": "ready"}) as activate,
    ):
      state = update.install(self.manifest)

    self.assertEqual(writes, ["system", "esp"])
    rollback.assert_called_once_with("a", "b")
    prepare_selector.assert_called_once_with("a", "b")
    activate.assert_called_once_with(reboot=False)
    self.assertEqual(state["state"], "ready")

  def test_deferred_install_never_arms_trial(self) -> None:
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "rollback_boot", return_value=2),
      mock.patch.object(update, "write_image"),
      mock.patch.object(update, "read_esp_payload_hashes", return_value={"EFI/vamos/Image": "a" * 64}),
      mock.patch.object(update, "prepare_disk_selector", return_value=3),
      mock.patch.object(update, "verify_system_contents"),
      mock.patch.object(update, "verify_esp_contents"),
      mock.patch.object(update, "activate_staged") as activate,
    ):
      state = update.install(self.manifest, activate=False)

    activate.assert_not_called()
    self.assertEqual(state["state"], "verified")

  def test_local_install_without_version_records_image_version(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      directory = Path(temporary)
      (directory / "esp.img").write_bytes(b"E" * 32)
      (directory / "system.img").write_bytes(b"S" * 64)
      with mock.patch.object(update, "ESP_SIZE", 32), mock.patch.object(update, "SYSTEM_SIZE", 64):
        manifest = update.manifest_from_directory(directory)
    self.assertEqual(manifest.version, "unspecified")
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "rollback_boot", return_value=2),
      mock.patch.object(update, "write_image"),
      mock.patch.object(update, "read_esp_payload_hashes", return_value={"EFI/vamos/Image": "a" * 64}),
      mock.patch.object(update, "prepare_disk_selector", return_value=3),
      mock.patch.object(update, "verify_system_contents", return_value="18.14") as verify_system,
      mock.patch.object(update, "verify_esp_contents"),
    ):
      state = update.install(manifest, activate=False)

    verify_system.assert_called_once_with(Path("/b/system"), "unspecified")
    self.assertEqual(state["version"], "18.14")
    self.assertEqual(json.loads(self.state_file.read_text())["version"], "18.14")

  def test_activate_rechecks_images_before_arming_trial(self) -> None:
    self.state_file.write_text(json.dumps({
      "state": "verified",
      "version": "test-2",
      "active_slot": "a",
      "target_slot": "b",
      "images": {
        "esp": {"size": 32, "sha256": "a" * 64},
        "system": {"size": 64, "sha256": "b" * 64},
      },
      "esp_payload_sha256": {"EFI/vamos/Image": "c" * 64},
    }))
    calls: list[str] = []
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "verify_installed", side_effect=lambda: calls.append("hash") or True),
      mock.patch.object(update, "verify_system_contents", side_effect=lambda *args: calls.append("system")),
      mock.patch.object(update, "verify_esp_contents", side_effect=lambda *args: calls.append("esp")),
      mock.patch.object(update, "prepare_trial_boot", side_effect=lambda *args: calls.append("arm") or 4),
    ):
      state = update.activate_staged()

    self.assertEqual(calls, ["hash", "system", "esp", "arm"])
    self.assertEqual(state["state"], "ready")

  def test_failed_image_never_arms_trial(self) -> None:
    def fail_esp(spec: update.ImageSpec, destination: Path, progress_callback=None) -> None:
      if spec.name == "esp":
        raise update.UpdateError("injected image failure")

    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "rollback_boot", return_value=2) as rollback,
      mock.patch.object(update, "write_image", side_effect=fail_esp),
      mock.patch.object(update, "activate_staged") as activate,
    ):
      with self.assertRaises(update.UpdateError):
        update.install(self.manifest)

    activate.assert_not_called()
    self.assertEqual(rollback.call_count, 2)
    self.assertEqual(json.loads(self.state_file.read_text())["state"], "failed")

  def test_install_and_activate_refuse_trial_unhealthy_or_unstable_boot_control(self) -> None:
    self.state_file.write_text(json.dumps({
      "state": "verified",
      "version": "test-2",
      "active_slot": "a",
      "target_slot": "b",
      "images": {
        "esp": {"size": 32, "sha256": "a" * 64},
        "system": {"size": 64, "sha256": "b" * 64},
      },
      "esp_payload_sha256": {"EFI/vamos/Image": "c" * 64},
    }))
    cases = (
      ("trial_marker", True, True, "vamos.slot=a", self.stable_control),
      ("trial_cmdline", False, True, "vamos.slot=a vamos.trial=1", self.stable_control),
      ("not_healthy", False, False, "vamos.slot=a", self.stable_control),
      ("no_boot_control", False, True, "vamos.slot=a", None),
      ("armed_phase", False, True, "vamos.slot=a", {"generation": 2, "active": "a", "pending": "b", "phase": "armed"}),
      ("attempted_phase", False, True, "vamos.slot=a", {"generation": 2, "active": "a", "pending": "b", "phase": "attempted"}),
      ("wrong_active_slot", False, True, "vamos.slot=a", {"generation": 2, "active": "b", "pending": "", "phase": "stable"}),
    )
    for label, has_trial, has_healthy, cmdline_text, control in cases:
      with self.subTest(case=label):
        self.trial_marker.unlink(missing_ok=True)
        self.healthy_marker.unlink(missing_ok=True)
        if has_trial:
          self.trial_marker.touch()
        if has_healthy:
          self.healthy_marker.touch()
        self.cmdline_file.write_text(cmdline_text + "\n")
        with (
          mock.patch.object(update.os, "geteuid", return_value=0),
          mock.patch.object(update, "verify_layout"),
          mock.patch.object(update, "current_slot", return_value="a"),
          mock.patch.object(update, "selected_boot_control", return_value=control),
          mock.patch.object(update, "rollback_boot") as rollback,
          mock.patch.object(update, "write_image") as write_img,
          mock.patch.object(update, "prepare_trial_boot") as arm,
        ):
          with self.assertRaises(update.UpdateError):
            update.install(self.manifest)
          with self.assertRaises(update.UpdateError):
            update.activate_staged()
        rollback.assert_not_called()
        write_img.assert_not_called()
        arm.assert_not_called()

  def test_install_verifies_target_before_mutating_active_selector(self) -> None:
    order: list[str] = []
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "rollback_boot", return_value=2),
      mock.patch.object(update, "write_image"),
      mock.patch.object(update, "read_esp_payload_hashes", return_value={"EFI/vamos/Image": "a" * 64}),
      mock.patch.object(update, "verify_system_contents", side_effect=lambda *args: order.append("verify_system") or "test-2"),
      mock.patch.object(update, "verify_esp_contents", side_effect=lambda *args: order.append("verify_esp")),
      mock.patch.object(update, "prepare_disk_selector", side_effect=lambda *args: order.append("prepare_selector") or 3),
    ):
      update.install(self.manifest, activate=False)
    self.assertEqual(order, ["verify_system", "verify_esp", "prepare_selector", "verify_esp"])

    # If target verification fails, active selector must never be modified.
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "verify_layout"),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(update, "partition_path", side_effect=lambda slot, name: Path(f"/{slot}/{name}")),
      mock.patch.object(update, "selected_boot_control", return_value=self.stable_control),
      mock.patch.object(update, "rollback_boot", return_value=2),
      mock.patch.object(update, "write_image"),
      mock.patch.object(update, "read_esp_payload_hashes", return_value={"EFI/vamos/Image": "a" * 64}),
      mock.patch.object(update, "verify_system_contents", side_effect=update.UpdateError("corrupt erofs")),
      mock.patch.object(update, "prepare_disk_selector") as prepare_selector,
    ):
      with self.assertRaisesRegex(update.UpdateError, "corrupt erofs"):
        update.install(self.manifest, activate=False)
    prepare_selector.assert_not_called()

  def test_mount_point_never_deletes_mounted_files_on_umount_failure(self) -> None:
    created: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def track_mkdtemp(prefix=""):
      path = Path(real_mkdtemp(prefix=prefix, dir=self.directory))
      created.append(path)
      return str(path)

    def fail_umount(command, **kwargs):
      if command[0] == "umount":
        raise subprocess.CalledProcessError(1, command)
      return subprocess.CompletedProcess(command, 0, "", "")

    with (
      mock.patch.object(update.tempfile, "mkdtemp", side_effect=track_mkdtemp),
      mock.patch.object(update, "run", side_effect=fail_umount),
      mock.patch.object(update.os.path, "ismount", return_value=True),
    ):
      with self.assertRaises(subprocess.CalledProcessError):
        with update.mounted_esp(Path("/dev/sda1"), read_only=False) as mount_path:
          (mount_path / "precious").write_text("keep")

    self.assertEqual(len(created), 1)
    self.assertEqual((created[0] / "precious").read_text(), "keep")

    # When umount succeeds (ismount False), the empty temporary mount dir is removed.
    created.clear()
    with (
      mock.patch.object(update.tempfile, "mkdtemp", side_effect=track_mkdtemp),
      mock.patch.object(update, "run", return_value=subprocess.CompletedProcess([], 0, "", "")),
      mock.patch.object(update.os.path, "ismount", return_value=False),
    ):
      with update.mounted_esp(Path("/dev/sda1"), read_only=True):
        pass
    self.assertFalse(created[0].exists())

  def test_download_delta_bounds_oversized_expansion_and_lzma_memory(self) -> None:
    # A highly-compressible bomb expanding past delta.size is rejected before hashing/writing past size.
    bomb_raw = b"\x00" * (2 * 1024 * 1024)
    bomb_xz = lzma.compress(bomb_raw, format=lzma.FORMAT_XZ)
    source = self.directory / "bomb.hdiff.xz"
    source.write_bytes(bomb_xz)
    destination = self.directory / "bomb.hdiff"
    declared_size = 4096
    spec = update.DeltaSpec(
      source=source.as_uri(),
      from_sha256="a" * 64,
      from_size=64,
      size=declared_size,
      sha256="b" * 64,
      compressed_size=len(bomb_xz),
      compressed_sha256=hashlib.sha256(bomb_xz).hexdigest(),
    )
    with self.assertRaisesRegex(update.UpdateError, "expands beyond"):
      update.download_delta(spec, destination)
    self.assertLessEqual(destination.stat().st_size, declared_size)

    # Valid xz -9 delta succeeds within DELTA_LZMA_MEMLIMIT and trailing bytes fail.
    valid_raw = bytes(range(256)) * 64
    valid_xz = subprocess.check_output(["xz", "-9", "--check=crc64", "--stdout"], input=valid_raw)
    valid_src = self.directory / "valid.hdiff.xz"
    valid_src.write_bytes(valid_xz)
    valid_dst = self.directory / "valid.hdiff"
    valid_spec = update.DeltaSpec(
      source=valid_src.as_uri(),
      from_sha256="a" * 64,
      from_size=64,
      size=len(valid_raw),
      sha256=hashlib.sha256(valid_raw).hexdigest(),
      compressed_size=len(valid_xz),
      compressed_sha256=hashlib.sha256(valid_xz).hexdigest(),
    )
    update.download_delta(valid_spec, valid_dst)
    self.assertEqual(valid_dst.read_bytes(), valid_raw)

    trailing_xz = valid_xz + b"trailing"
    trailing_src = self.directory / "trailing.hdiff.xz"
    trailing_src.write_bytes(trailing_xz)
    trailing_spec = update.DeltaSpec(
      source=trailing_src.as_uri(),
      from_sha256="a" * 64,
      from_size=64,
      size=len(valid_raw),
      sha256=hashlib.sha256(valid_raw).hexdigest(),
      compressed_size=len(trailing_xz),
      compressed_sha256=hashlib.sha256(trailing_xz).hexdigest(),
    )
    with self.assertRaises(update.UpdateError):
      update.download_delta(trailing_spec, self.directory / "trailing.hdiff")

  def test_reboot_waits_for_boot_firmware_lock_and_respects_timeout(self) -> None:
    import fcntl
    import threading
    lock_path = self.directory / "lock/vamos-boot-firmware.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    self.addCleanup(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX)

    released = threading.Event()
    def release_soon() -> None:
      time.sleep(0.15)
      fcntl.flock(fd, fcntl.LOCK_UN)
      released.set()

    with mock.patch.object(update, "BOOT_FIRMWARE_LOCK", lock_path):
      t = threading.Thread(target=release_soon)
      t.start()
      with update._hold_boot_firmware_lock(timeout=2.0):
        self.assertTrue(released.is_set())
      t.join(2.0)

      # Timeout returns cleanly instead of hanging indefinitely.
      fcntl.flock(fd, fcntl.LOCK_EX)
      try:
        started = time.monotonic()
        with update._hold_boot_firmware_lock(timeout=0.15):
          pass
        self.assertLess(time.monotonic() - started, 1.5)
      finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


class BootControlSafetyTest(unittest.TestCase):
  def control(self, **overrides) -> dict[str, str | int]:
    values: dict[str, str | int] = {
      **update.BOOT_DIAGNOSTIC_DEFAULTS,
      "generation": 7,
      "active": "a",
      "pending": "b",
      "phase": "armed",
      "root_a": "PARTUUID=1111-aaaa",
      "root_b": "PARTUUID=2222-bbbb",
      "edl_request": 0,
      "normal_request": 0,
      "usb_mode": "ncm",
    }
    values.update(overrides)
    return values

  def test_environment_round_trip_and_validation(self) -> None:
    payload = update.encode_boot_control(self.control())
    self.assertEqual(len(payload), 1024)
    self.assertEqual(update.decode_boot_control(payload), self.control())

    with self.assertRaises(update.UpdateError):
      update.encode_boot_control(self.control(root_a="/dev/sda2"))
    with self.assertRaises(update.UpdateError):
      update.decode_boot_control(payload[:-1])
    with self.assertRaises(update.UpdateError):
      update.encode_boot_control(self.control(normal_request=2))
    self.assertEqual(update.decode_boot_control(update.encode_boot_control(
      self.control(normal_request=1)))["normal_request"], 1)

  def test_accepts_single_legacy_uboot_nul_before_padding(self) -> None:
    payload = update.encode_boot_control(self.control())
    content_length = len(payload.rstrip(b"#"))
    legacy = payload[:content_length] + b"\0" + payload[content_length + 1:]
    self.assertEqual(update.decode_boot_control(legacy), self.control())

    malformed = payload[:content_length] + b"\0\0" + payload[content_length + 2:]
    with self.assertRaises(update.UpdateError):
      update.decode_boot_control(malformed)

  def test_redundant_state_selection_prefers_conservative_tie(self) -> None:
    controls = [
      self.control(phase="armed"),
      self.control(phase="attempted"),
      self.control(generation=6, phase="stable", pending=""),
    ]
    with mock.patch.object(update, "read_boot_controls", return_value=controls):
      selected = update.selected_boot_control()
    self.assertEqual(selected, controls[1])

  def test_set_boot_control_writes_both_esps(self) -> None:
    with (
      mock.patch.object(update, "selected_boot_control", return_value=self.control()),
      mock.patch.object(update, "root_reference", side_effect=lambda slot: f"PARTLABEL=rootfs_{slot}"),
      mock.patch.object(update, "_write_control_to_slot", return_value=True) as write,
    ):
      generation = update.set_boot_control("a", "b", "armed")
    self.assertEqual(generation, 8)
    self.assertEqual([call.args[0] for call in write.call_args_list], ["a", "b"])
    for call in write.call_args_list:
      control = update.decode_boot_control(call.args[1])
      self.assertEqual(control["phase"], "armed")

  def test_edl_request_is_redundant_and_preserves_ota_state(self) -> None:
    with (
      mock.patch.object(update.os, "geteuid", return_value=0),
      mock.patch.object(update, "selected_boot_control", return_value=self.control(phase="attempted")),
      mock.patch.object(update, "_write_control_to_slot", return_value=True) as write,
      mock.patch.object(update.os, "sync") as sync,
      mock.patch.object(update, "run") as run,
    ):
      generation = update.request_edl(reboot=False)

    self.assertEqual(generation, 8)
    self.assertEqual([call.args[0] for call in write.call_args_list], ["a", "b"])
    for call in write.call_args_list:
      control = update.decode_boot_control(call.args[1])
      self.assertEqual(control["phase"], "attempted")
      self.assertEqual(control["pending"], "b")
      self.assertEqual(control["edl_request"], 1)
    sync.assert_called_once()
    run.assert_not_called()

  def test_selector_migration_preserves_running_kernel(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      esp = Path(temporary)
      kernel = bytearray(4096)
      kernel[:2] = b"MZ"
      kernel[0x3c:0x40] = (128).to_bytes(4, "little")
      kernel[128:132] = b"PE\0\0"
      kernel[132:134] = (0xaa64).to_bytes(2, "little")
      selector = bytes(kernel) + b"selector"
      edl_application = esp / "EDLAA64.EFI"
      edl_application.write_bytes(kernel)
      (esp / "Image").write_bytes(kernel)
      control = update.encode_boot_control(self.control(phase="stable", pending=""))

      with (
        mock.patch.object(update, "mounted_esp", return_value=contextlib.nullcontext(esp)),
        mock.patch.object(update, "EDL_APPLICATION_SOURCE", edl_application),
        mock.patch.object(update, "run"),
        mock.patch.object(update.os, "sync"),
      ):
        update._install_selector_on_slot("a", selector, control, device=Path("/esp_a"))

      self.assertEqual((esp / update.ESP_KERNEL).read_bytes(), bytes(kernel))
      self.assertEqual((esp / update.ESP_PRIMARY_LOADER).read_bytes(), selector)
      self.assertEqual((esp / update.ESP_RECOVERY_LOADER).read_bytes(), selector)
      self.assertEqual((esp / update.ESP_EDL_APPLICATION).read_bytes(), bytes(kernel))
      self.assertEqual(update.decode_boot_control((esp / update.BOOT_CONTROL).read_bytes())["phase"], "stable")

  def test_selector_migration_sources_edl_application_from_new_esp(self) -> None:
    with tempfile.TemporaryDirectory() as temporary:
      esp = Path(temporary)
      application = bytearray(512)
      application[:2] = b"MZ"
      application[0x3c:0x40] = (128).to_bytes(4, "little")
      application[128:132] = b"PE\0\0"
      application[132:134] = (0xaa64).to_bytes(2, "little")
      selector = bytes(application) + b"selector"
      (esp / update.ESP_PRIMARY_LOADER).parent.mkdir(parents=True, exist_ok=True)
      (esp / update.ESP_KERNEL).parent.mkdir(parents=True, exist_ok=True)
      (esp / update.ESP_PRIMARY_LOADER).write_bytes(selector)
      (esp / update.ESP_KERNEL).write_bytes(bytes(application))
      (esp / update.ESP_EDL_APPLICATION).write_bytes(bytes(application))

      with (
        mock.patch.object(update, "partition_path", return_value=Path("/esp_b")),
        mock.patch.object(update, "mounted_esp", return_value=contextlib.nullcontext(esp)),
        mock.patch.object(update, "selected_boot_control", return_value=self.control()),
        mock.patch.object(update, "root_reference", side_effect=lambda slot: f"PARTLABEL=rootfs_{slot}"),
        mock.patch.object(update, "_install_selector_on_slot") as install,
        mock.patch.object(update, "_write_control_to_slot", return_value=True),
        mock.patch.object(update, "run"),
      ):
        generation = update.prepare_disk_selector("a", "b")

      self.assertEqual(generation, 8)
      install.assert_called_once()
      self.assertEqual(install.call_args.args[:2], ("a", selector))
      self.assertEqual(install.call_args.kwargs["edl_application"], bytes(application))


class BootSafetyTest(unittest.TestCase):
  def setUp(self) -> None:
    self.temporary = tempfile.TemporaryDirectory()
    self.directory = Path(self.temporary.name)
    self.paths = {
      "TRIAL_MARKER": self.directory / "trial",
      "WATCHDOG_READY_MARKER": self.directory / "ready",
      "WATCHDOG_DISARMED_MARKER": self.directory / "disarmed",
      "HEALTHY_MARKER": self.directory / "healthy",
      "STAGE1_MARKER": self.directory / "stage1",
      "WATCHDOG_PID_FILE": self.directory / "watchdog.pid",
      "WATCHDOG_LOG": self.directory / "watchdog.log",
      "WATCHDOG_DEVICE": self.directory / "watchdog0",
      "VERSION_FILE": self.directory / "VERSION",
    }
    self.patchers = [mock.patch.object(boot, name, path) for name, path in self.paths.items()]
    self.patchers += [mock.patch.object(bootdiag, "BOOTSTATUS", self.directory / "bootstatus"),
                      mock.patch.object(bootdiag, "diagnose"), mock.patch.object(boot, "check_resources_healthy")]
    for patcher in self.patchers:
      patcher.start()
    self.paths["TRIAL_MARKER"].touch()
    self.paths["STAGE1_MARKER"].touch()
    self.paths["VERSION_FILE"].write_text("test-3\n")

  def tearDown(self) -> None:
    for patcher in reversed(self.patchers):
      patcher.stop()
    self.temporary.cleanup()

  def test_commit_rejects_missing_watchdog(self) -> None:
    with mock.patch.object(boot, "commit_boot") as commit_boot:
      with self.assertRaises(update.UpdateError):
        boot.commit()
    commit_boot.assert_not_called()

  def test_resource_failure_keeps_trial_uncommitted_and_watchdog_armed(self) -> None:
    self.paths["WATCHDOG_READY_MARKER"].touch()
    with (
      mock.patch.object(boot.os.path, "ismount", return_value=True),
      mock.patch.object(boot, "check_resources_healthy", side_effect=RuntimeError("missing CPU controller")),
      mock.patch.object(boot, "commit_boot") as commit_boot,
    ):
      with self.assertRaisesRegex(update.UpdateError, "resource policy"):
        boot.commit()
    commit_boot.assert_not_called()
    bootdiag.diagnose.assert_not_called()
    self.assertFalse(self.paths["HEALTHY_MARKER"].exists())
    self.assertFalse(self.paths["WATCHDOG_DISARMED_MARKER"].exists())
    self.assertTrue(self.paths["TRIAL_MARKER"].exists())

  def test_watchdog_launcher_waits_for_the_ready_marker(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()

    def mark_ready(_seconds: float) -> None:
      self.paths["WATCHDOG_READY_MARKER"].touch()

    with (
      mock.patch.object(boot, "is_trial_boot", return_value=True),
      mock.patch.object(boot, "spawn_watchdog", return_value=123) as spawn,
      mock.patch.object(boot, "watchdog_exited", return_value=False),
      mock.patch.object(boot.time, "sleep", side_effect=mark_ready) as sleep,
    ):
      boot.start_watchdog()

    spawn.assert_called_once_with()
    sleep.assert_called_once()
    self.assertTrue(self.paths["TRIAL_MARKER"].exists())

  def test_watchdog_launcher_reports_a_child_that_exits(self) -> None:
    with (
      mock.patch.object(boot, "is_trial_boot", return_value=True),
      mock.patch.object(boot, "spawn_watchdog", return_value=123),
      mock.patch.object(boot, "watchdog_exited", return_value=True),
      self.assertRaisesRegex(update.UpdateError, "exited during startup"),
    ):
      boot.start_watchdog()

  def test_forked_watchdog_runs_detached_and_reports_its_exit(self) -> None:
    marker = self.paths["WATCHDOG_READY_MARKER"]

    def fake_watchdog() -> None:
      marker.write_text(f"{os.getpid()} {os.getsid(0)} {os.readlink('/proc/self/fd/0')}\n")

    with mock.patch.object(boot, "watchdog", side_effect=fake_watchdog):
      pid = boot.spawn_watchdog()
    self.assertNotEqual(pid, os.getpid())
    deadline = time.monotonic() + 5
    while not boot.watchdog_exited(pid):
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.01)
    child, session, stdin = marker.read_text().split()
    self.assertEqual((int(child), int(session), stdin), (pid, pid, "/dev/null"))

  def test_watchdog_retries_until_device_appears(self) -> None:
    self.paths["HEALTHY_MARKER"].touch()
    self.paths["WATCHDOG_DEVICE"].touch()
    real_open = os.open
    attempts = 0

    def delayed_open(path, flags, mode=0o777):
      nonlocal attempts
      if Path(path) == self.paths["WATCHDOG_DEVICE"]:
        attempts += 1
        if attempts == 1:
          raise FileNotFoundError
      return real_open(path, flags, mode)

    with (
      mock.patch.object(boot.os, "open", side_effect=delayed_open),
      mock.patch.object(boot.fcntl, "ioctl"),
      mock.patch.object(boot.time, "monotonic", side_effect=[0.0, 0.0, 1.0]),
      mock.patch.object(boot.time, "sleep"),
    ):
      boot.watchdog()

    self.assertEqual(attempts, 2)
    self.assertTrue(self.paths["WATCHDOG_DISARMED_MARKER"].exists())

  def test_watchdog_disarms_before_boot_control_commit(self) -> None:
    self.paths["WATCHDOG_READY_MARKER"].touch()
    self.paths["WATCHDOG_PID_FILE"].write_text(f"{__import__('os').getpid()}\n")

    def disarm(_seconds: float) -> None:
      self.paths["WATCHDOG_DISARMED_MARKER"].touch()

    def check_order(active: str, previous: str) -> int:
      self.assertTrue(self.paths["HEALTHY_MARKER"].exists())
      self.assertTrue(self.paths["WATCHDOG_DISARMED_MARKER"].exists())
      return 9

    state = {
      "state": "booting",
      "version": "test-3",
      "target_slot": "b",
      "active_slot": "a",
    }
    with (
      mock.patch.object(boot.os.path, "ismount", return_value=True),
      mock.patch.object(boot, "current_slot", return_value="b"),
      mock.patch.object(boot, "load_state", return_value=state),
      mock.patch.object(boot.time, "sleep", side_effect=disarm),
      mock.patch.object(boot, "commit_boot", side_effect=check_order) as commit_boot,
      mock.patch.object(boot, "save_state") as save_state,
      mock.patch.object(boot.os, "sync"),
    ):
      boot.commit()

    commit_boot.assert_called_once_with("b", "a")
    self.assertEqual(state["state"], "committed")
    self.assertEqual(state["active_slot"], "b")
    self.assertEqual(state["previous_slot"], "a")
    self.assertEqual(state["boot_generation"], 9)
    self.assertFalse(self.paths["TRIAL_MARKER"].exists())
    save_state.assert_called_once_with(state, "committed")

  def test_stable_boot_also_takes_over_watchdog(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()
    with (
      mock.patch.object(boot, "cmdline", return_value="vamos.watchdog=1 vamos.slot=a"),
      mock.patch.object(boot, "spawn_watchdog", return_value=123),
      mock.patch.object(boot, "watchdog_exited", return_value=False),
      mock.patch.object(boot.time, "sleep", side_effect=lambda _: self.paths["WATCHDOG_READY_MARKER"].touch()),
    ):
      boot.start_watchdog()
    self.assertFalse(self.paths["TRIAL_MARKER"].exists())
    self.assertTrue(self.paths["WATCHDOG_READY_MARKER"].exists())

  def test_stable_boot_disarms_without_committing_an_ota(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()
    self.paths["WATCHDOG_READY_MARKER"].touch()
    self.paths["WATCHDOG_PID_FILE"].write_text(f"{os.getpid()}\n")
    with (
      mock.patch.object(boot, "cmdline", return_value="vamos.watchdog=1"),
      mock.patch.object(boot.os.path, "ismount", return_value=True),
      mock.patch.object(boot.time, "sleep", side_effect=lambda _: self.paths["WATCHDOG_DISARMED_MARKER"].touch()),
      mock.patch.object(boot, "commit_boot") as commit,
    ):
      boot.commit()
    commit.assert_not_called()
    bootdiag.diagnose.assert_called_once_with("healthy")

  def test_health_record_failure_keeps_watchdog_armed(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()
    self.paths["WATCHDOG_READY_MARKER"].touch()
    self.paths["WATCHDOG_PID_FILE"].write_text(f"{os.getpid()}\n")
    bootdiag.diagnose.side_effect = update.UpdateError("ESP write failed")
    with (
      mock.patch.object(boot, "cmdline", return_value="vamos.watchdog=1"),
      mock.patch.object(boot.os.path, "ismount", return_value=True),
    ):
      with self.assertRaises(update.UpdateError):
        boot.commit()
    self.assertFalse(self.paths["HEALTHY_MARKER"].exists())
    self.assertFalse(self.paths["WATCHDOG_DISARMED_MARKER"].exists())

  def test_non_watchdog_stock_uefi_boot_marks_healthy_after_checks(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()
    stock_cmdline = (
      "console=ttyMSM0,115200n8 earlycon root=PARTUUID=1111 rootwait rw "
      "fw_devlink=permissive quiet loglevel=3 msm.separate_gpu_kms=1 vamos.slot=a vamos.usb_mode=ncm"
    )
    with (
      mock.patch.object(boot, "cmdline", return_value=stock_cmdline),
      mock.patch.object(boot.os.path, "ismount", return_value=True),
      mock.patch.object(boot, "commit_boot") as commit_boot,
    ):
      boot.commit()
    commit_boot.assert_not_called()
    boot.check_resources_healthy.assert_called_once_with()
    bootdiag.diagnose.assert_called_once_with("healthy")
    self.assertTrue(self.paths["HEALTHY_MARKER"].exists())
    self.assertFalse(self.paths["WATCHDOG_DISARMED_MARKER"].exists())

  def test_non_watchdog_stock_uefi_boot_rejects_unhealthy_state(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()
    stock_cmdline = "root=PARTUUID=1111 vamos.slot=a vamos.usb_mode=ncm"
    for failure in ("stage1", "data", "resources"):
      with self.subTest(failure=failure):
        bootdiag.diagnose.reset_mock()
        self.paths["HEALTHY_MARKER"].unlink(missing_ok=True)
        if failure == "stage1":
          self.paths["STAGE1_MARKER"].unlink(missing_ok=True)
        else:
          self.paths["STAGE1_MARKER"].touch()
        ismount = failure != "data"
        res_side_effect = RuntimeError("cgroup broken") if failure == "resources" else None
        with (
          mock.patch.object(boot, "cmdline", return_value=stock_cmdline),
          mock.patch.object(boot.os.path, "ismount", return_value=ismount),
          mock.patch.object(boot, "check_resources_healthy", side_effect=res_side_effect),
        ):
          with self.assertRaises(update.UpdateError):
            boot.commit()
        bootdiag.diagnose.assert_not_called()
        self.assertFalse(self.paths["HEALTHY_MARKER"].exists())

  def test_trial_or_watchdog_cmdline_without_markers_still_requires_watchdog(self) -> None:
    self.paths["TRIAL_MARKER"].unlink()
    for cmdline in ("vamos.slot=b vamos.trial=1", "vamos.slot=a vamos.watchdog=1"):
      with self.subTest(cmdline=cmdline):
        with (
          mock.patch.object(boot, "cmdline", return_value=cmdline),
          mock.patch.object(boot.os.path, "ismount", return_value=True),
          mock.patch.object(boot, "commit_boot") as commit_boot,
        ):
          with self.assertRaisesRegex(update.UpdateError, "watchdog is not ready"):
            boot.commit()
        commit_boot.assert_not_called()
        self.assertFalse(self.paths["HEALTHY_MARKER"].exists())

  def test_boot_commit_service_runs_on_non_watchdog_stock_uefi_boot(self) -> None:
    source = (ROOT / "userspace/root/etc/sv/vamos-boot-commit/run").read_text()
    service_dir = self.directory / "sv/vamos-boot-commit"
    bin_dir = self.directory / "bin"
    run_dir = self.directory / "run"
    data_dir = self.directory / "data"
    for directory in (service_dir, bin_dir, run_dir, data_dir):
      directory.mkdir(parents=True)

    commits = self.directory / "commits.log"
    sv_log = self.directory / "sv.log"
    vamos_boot = bin_dir / "vamos-boot"
    vamos_boot.write_text(f'#!/bin/sh\necho "$@" >> "{commits}"\n')
    sv_bin = bin_dir / "sv"
    sv_bin.write_text(f'#!/bin/sh\necho "$@" >> "{sv_log}"\n')
    for tool in (vamos_boot, sv_bin):
      tool.chmod(0o755)

    script = service_dir / "run"
    rewritten = (
      source
      .replace("/run/", f"{run_dir}/")
      .replace("/data/", f"{data_dir}/")
      .replace("/usr/bin/vamos-boot", str(vamos_boot))
    )
    script.write_text(rewritten)
    script.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

    # No installed program and no /run/vamos-watchdog-ready.
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertEqual(commits.read_text().splitlines(), ["commit"])
    self.assertTrue((service_dir / "down").exists())
    self.assertIn(f"down {service_dir}", sv_log.read_text())

    # An installed program does not change the commit.
    (service_dir / "down").unlink()
    launch = data_dir / "launch.sh"
    launch.write_text("#!/bin/sh\n")
    launch.chmod(0o644)
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertEqual(commits.read_text().splitlines(), ["commit", "commit"])


class BootDiagnosticsTest(unittest.TestCase):
  def control(self):
    return BootControlSafetyTest().control(boot_count=12, boot_stage="kernel", boot_slot="b",
                                         prev_count=11, prev_stage="healthy", prev_slot="a")

  def test_progress_preserves_trial_and_recovery_requests_with_one_failed_esp(self) -> None:
    control = self.control()
    control.update(normal_request=1, edl_request=1)
    with (
      mock.patch.object(bootdiag, "arguments", return_value={"vamos.boot_count": "12"}),
      mock.patch.object(update, "current_slot", return_value="b"),
      mock.patch.object(update, "update_lock", side_effect=contextlib.nullcontext),
      mock.patch.object(update, "selected_boot_control", return_value=control.copy()),
      mock.patch.object(update, "_write_control_to_slot", side_effect=[True, False]) as write,
    ):
      bootdiag.record_stage("userspace")
    self.assertEqual([call.args[0] for call in write.call_args_list], ["b", "a"])
    saved = update.decode_boot_control(write.call_args.args[1])
    self.assertEqual(saved, {**control, "generation": 8, "boot_stage": "userspace"})

  def test_wrong_boot_cannot_overwrite_diagnostics(self) -> None:
    with (
      mock.patch.object(bootdiag, "arguments", return_value={"vamos.boot_count": "11"}),
      mock.patch.object(update, "update_lock", side_effect=contextlib.nullcontext),
      mock.patch.object(update, "selected_boot_control", return_value=self.control()),
      mock.patch.object(update, "_write_control_to_slot") as write,
    ):
      with self.assertRaises(update.UpdateError):
        bootdiag.record_stage("healthy")
    write.assert_not_called()

  def test_both_esp_failures_are_reported(self) -> None:
    with (
      mock.patch.object(bootdiag, "arguments", return_value={"vamos.boot_count": "12"}),
      mock.patch.object(update, "current_slot", return_value="b"),
      mock.patch.object(update, "update_lock", side_effect=contextlib.nullcontext),
      mock.patch.object(update, "selected_boot_control", return_value=self.control()),
      mock.patch.object(update, "_write_control_to_slot", return_value=False),
    ):
      with self.assertRaises(update.UpdateError):
        bootdiag.record_stage("userspace")

  def test_ota_transition_preserves_previous_boot_diagnostics(self) -> None:
    control = self.control()
    with (
      mock.patch.object(update, "selected_boot_control", return_value=control),
      mock.patch.object(update, "root_reference", side_effect=lambda slot: control[f"root_{slot}"]),
      mock.patch.object(update, "_write_control_to_slot", return_value=True) as write,
    ):
      update.commit_boot("b", "a")
    saved = update.decode_boot_control(write.call_args.args[1])
    for key in update.BOOT_DIAGNOSTIC_DEFAULTS:
      self.assertEqual(saved[key], control[key])
    self.assertEqual(saved["active"], "b")
    self.assertEqual(saved["phase"], "stable")

  def test_invalid_diagnostics_rejected(self) -> None:
    for overrides in ({"boot_count": -1}, {"prev_count": 2**64}, {"boot_stage": "oops"},
                      {"boot_slot": "aa"}, {"boot_stage": "healthy\nextra=1"}):
      with self.subTest(overrides=overrides), self.assertRaises(update.UpdateError):
        update.encode_boot_control({**self.control(), **overrides})

  def test_history_is_bounded_and_keeps_incomplete_boot(self) -> None:
    with (
      tempfile.TemporaryDirectory() as tmp,
      mock.patch.object(bootdiag, "REPORT", Path(tmp) / "run.json"),
      mock.patch.object(bootdiag, "HISTORY_DIR", Path(tmp) / "history"),
      mock.patch.object(bootdiag, "BOOTSTATUS", Path(tmp) / "absent"),
      mock.patch.object(update.os.path, "ismount", return_value=True),
      mock.patch.object(update, "current_slot", return_value="a"),
      mock.patch.object(bootdiag, "arguments", return_value={"vamos.prev_stage": "kernel", "vamos.prev_slot": "b", "vamos.pon": "0001"}),
    ):
      bootdiag.HISTORY_DIR.mkdir()
      (bootdiag.HISTORY_DIR / "history.json").write_text(json.dumps([{"boot_id": str(n)} for n in range(40)]))
      bootdiag.report("userspace")
      result = bootdiag.report("healthy")
      history = json.loads((bootdiag.HISTORY_DIR / "history.json").read_text())
      self.assertEqual(len(history), 32)
      self.assertEqual(history[-1], result)
      self.assertEqual(result["previous"]["stage"], "kernel")
      self.assertIsNone(result["reset"]["watchdog_cardreset"])
      self.assertTrue((bootdiag.HISTORY_DIR / "last-incomplete.json").exists())

  def test_stock_uefi_diagnose_healthy_without_pon_or_boot_count(self) -> None:
    with (
      tempfile.TemporaryDirectory() as tmp,
      mock.patch.object(bootdiag, "REPORT", Path(tmp) / "run.json"),
      mock.patch.object(bootdiag, "HISTORY_DIR", Path(tmp) / "history"),
      mock.patch.object(bootdiag, "BOOTSTATUS", Path(tmp) / "absent"),
      mock.patch.object(update, "cmdline", return_value="root=PARTUUID=1111 vamos.slot=a vamos.usb_mode=ncm"),
      mock.patch.object(update.os.path, "ismount", return_value=True),
      mock.patch.object(update, "_write_control_to_slot") as write_esp,
    ):
      bootdiag.diagnose("healthy")
      write_esp.assert_not_called()
      saved = json.loads((bootdiag.HISTORY_DIR / "latest.json").read_text())
      self.assertEqual(saved["stage"], "healthy")
      self.assertEqual(saved["slot"], "a")
      self.assertEqual(saved["boot_count"], 0)
      self.assertFalse(saved["trial"])
      self.assertIsNone(saved["reset"]["xbl_pon_status_hex"])
      self.assertIsNone(saved["reset"]["watchdog_bootstatus"])
      self.assertFalse((bootdiag.HISTORY_DIR / "last-incomplete.json").exists())


class BootCommandTest(unittest.TestCase):
  def test_runs_each_command_and_reports_a_failed_one(self) -> None:
    with (
      mock.patch.object(bootdiag, "diagnose", side_effect=RuntimeError("no history")) as diagnose,
      mock.patch.object(boot, "reconcile") as reconcile,
      contextlib.redirect_stderr(io.StringIO()) as stderr,
    ):
      self.assertEqual(boot.main(["diagnose", "reconcile"]), 1)
    diagnose.assert_called_once_with("userspace")
    reconcile.assert_called_once_with()
    self.assertIn("diagnose: no history", stderr.getvalue())

  def test_boot_commands_do_not_load_the_http_client(self) -> None:
    code = "import sys, vamos.boot; raise SystemExit('http.client' in sys.modules or 'ssl' in sys.modules)"
    environment = dict(os.environ, PYTHONPATH=str(ROOT / "userspace/root/usr/lib"))
    self.assertEqual(subprocess.run([sys.executable, "-c", code], env=environment, check=False).returncode, 0)


if __name__ == "__main__":
  unittest.main()
