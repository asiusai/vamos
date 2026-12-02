import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.flash import uboot_recipe  # noqa: E402
from tools.flash.test_uboot_recipe import fixture  # noqa: E402

# The image holds the recipe module as vamos.uboot_recipe.
sys.path.insert(0, str(ROOT / "userspace/root/usr/lib"))
import vamos  # noqa: E402,F401
sys.modules["vamos.uboot_recipe"] = uboot_recipe
spec = importlib.util.spec_from_file_location("boot_firmware", ROOT / "userspace/root/usr/lib/vamos/boot_firmware.py")
firmware = importlib.util.module_from_spec(spec)
spec.loader.exec_module(firmware)


class BootFirmwareTests(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    root = Path(self.temporary.name)
    nor, manifest, template, _ = fixture()
    self.before = bytes(nor)
    self.manifest = manifest
    self.device = root / "flash.bin"
    self.device.write_bytes(self.before)
    self.recipe = root / "recipe"
    self.recipe.mkdir()
    (self.recipe / "uboot.json").write_text(json.dumps(manifest))
    (self.recipe / "uboot.bin").write_bytes(template)
    self.state = root / "state"
    self.offroad = root / "IsOffroad"
    # A file has no erase request. A write replaces the sector.
    patcher = mock.patch.object(firmware.fcntl, "ioctl")
    self.erase = patcher.start()
    self.addCleanup(patcher.stop)

  def install(self, **arguments):
    return firmware.install(self.device, self.recipe, self.state, offroad=self.offroad, **arguments)

  def saved(self):
    return json.loads((self.state / "state.json").read_text())

  def test_installs_checks_and_keeps_a_backup(self):
    self.assertEqual(firmware.status(self.device, self.recipe)["state"], "update")
    result = self.install()
    self.assertEqual(result["state"], "installed")
    self.assertEqual(firmware.sha(self.device.read_bytes()), result["result_sha256"])
    backup = self.state / result["backup"]
    self.assertEqual(backup.read_bytes(), self.before)
    self.assertEqual(self.saved()["state"], "installed")
    self.assertEqual(self.erase.call_count, result["sectors"])
    self.assertEqual(firmware.status(self.device, self.recipe), {
      "state": "current", "sectors": 0, "flash_sha256": result["result_sha256"],
      "result_sha256": result["result_sha256"], "core_sha256": self.manifest["core_sha256"]})

  def test_current_firmware_gets_no_write(self):
    self.install()
    self.erase.reset_mock()
    with mock.patch.object(firmware.os, "pwrite", side_effect=AssertionError("unexpected write")):
      self.assertEqual(self.install()["state"], "current")
    self.erase.assert_not_called()

  def test_writes_xbl_before_devcfg_and_only_differing_sectors(self):
    variant = self.manifest["variants"][0]
    offsets = []
    write = os.pwrite
    with mock.patch.object(firmware.os, "pwrite", side_effect=lambda fd, data, offset: offsets.append(offset) or write(fd, data, offset)):
      self.install()
    self.assertEqual(offsets, [variant["xbl"]["offset"], variant["devcfg"]["offset"]])

  def test_onroad_defers_the_installation(self):
    self.offroad.write_text("0")
    self.assertEqual(self.install()["state"], "deferred")
    self.assertEqual(self.device.read_bytes(), self.before)
    self.assertFalse(self.state.exists())
    self.offroad.write_text("1")
    self.assertEqual(self.install()["state"], "installed")

  def test_unknown_firmware_gets_no_write(self):
    changed = bytearray(self.before)
    tz = next(read for read in self.manifest["variants"][0]["reads"] if read["name"] == "TZ")
    changed[tz["offset"]] ^= 0xFF
    self.device.write_bytes(changed)
    with mock.patch.object(firmware.os, "pwrite", side_effect=AssertionError("unexpected write")):
      result = self.install()
    self.assertEqual(result["state"], "unsupported")
    self.assertEqual(self.device.read_bytes(), bytes(changed))
    self.assertEqual(self.saved()["state"], "unsupported")
    self.assertEqual(list(self.state.glob("nor-*.bin")), [])

  def test_failed_sector_stops_after_the_backup(self):
    with mock.patch.object(firmware.os, "pwrite", return_value=0), self.assertRaisesRegex(firmware.FirmwareError, "sector"):
      self.install()
    self.assertEqual(self.device.read_bytes(), self.before)
    self.assertEqual(self.saved()["state"], "writing")
    self.assertEqual([path.read_bytes() for path in self.state.glob("nor-*.bin")], [self.before])
    self.assertEqual(self.erase.call_count, firmware.ATTEMPTS)

  def test_two_different_reads_stop_the_installation(self):
    read = os.pread
    count = [0]

    def unstable(fd, size, offset):
      count[0] += 1
      data = read(fd, size, offset)
      return data if count[0] != 2 else bytes(len(data))

    with mock.patch.object(firmware.os, "pread", side_effect=unstable), self.assertRaisesRegex(firmware.FirmwareError, "differ"):
      self.install()
    self.assertEqual(self.device.read_bytes(), self.before)

  def test_installation_holds_one_copy_of_the_flash(self):
    # A background service gets 128 MiB. The 32 MiB image must not be held several times.
    import tracemalloc
    tracemalloc.start()
    self.install()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    self.assertLess(peak, 2.6 * firmware.NOR_SIZE)

  def test_command_reports_an_image_without_firmware(self):
    (self.recipe / "uboot.json").unlink()
    self.assertEqual(firmware.main(["status", "--recipe", str(self.recipe), "--device", str(self.device)]), 0)

  def test_keeps_the_first_backup_and_the_latest(self):
    self.state.mkdir()
    for index, name in enumerate(("nor-first.bin", "nor-second.bin")):
      path = self.state / name
      path.write_bytes(b"old")
      os.utime(path, (1000 + index, 1000 + index))
    result = self.install()
    self.assertEqual(sorted(path.name for path in self.state.glob("nor-*.bin")), sorted(["nor-first.bin", result["backup"]]))


if __name__ == "__main__":
  unittest.main()
