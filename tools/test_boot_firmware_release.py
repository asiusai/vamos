"""Check the committed public U-Boot recipe that the OS image installs."""
import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "userspace/root/usr/lib"))
from tools.flash.uboot_recipe import validate  # noqa: E402

RELEASE = ROOT / "bootloader/release"


class BootFirmwareReleaseTests(unittest.TestCase):
  def test_manifest_has_the_release_signature(self):
    from vamos.signatures import verify
    verify((RELEASE / "uboot.json").read_bytes(), (RELEASE / "uboot.json.sig").read_bytes(),
           (ROOT / "userspace/root/usr/share/vamos/update-public.pem").read_bytes())

  def test_manifest_is_valid_and_every_template_is_present(self):
    manifest = json.loads((RELEASE / "uboot.json").read_text())
    validate(manifest)
    names = set()
    for variant in manifest["variants"]:
      template = variant["template"]
      name = template["url"].rsplit("/", 1)[1]
      data = (RELEASE / name).read_bytes()
      self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (template["size"], template["sha256"]))
      self.assertEqual(name, f"uboot-{template['sha256']}.bin")
      # A template never holds device firmware: each copy target is zero.
      for copy in variant["copies"]:
        self.assertFalse(any(data[copy["target"]:copy["target"] + copy["size"]]))
      names.add(name)
    self.assertEqual(names, {path.name for path in RELEASE.glob("*.bin")})


if __name__ == "__main__":
  unittest.main()
