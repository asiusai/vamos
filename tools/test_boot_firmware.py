import fcntl
import importlib.util
import json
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
    manifest_bytes = json.dumps(manifest).encode()
    (self.recipe / "uboot.json").write_bytes(manifest_bytes)
    key = mldsa.MLDSA65PrivateKey.generate()
    self.public_key = root / "update-public.pem"
    self.public_key.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    (self.recipe / "uboot.json.sig").write_bytes(key.sign(manifest_bytes))
    (self.recipe / "uboot.bin").write_bytes(template)
    self.state = root / "state"
    self.busy = root / "busy"
    self.soc_serial = root / "soc_serial"
    self.lock = root / "lock/vamos-boot-firmware.lock"
    self.reboot = root / "vamos-hypervisor-reboot-required"
    self.trial = root / "vamos-trial-boot"
    self.healthy = root / "vamos-boot-healthy"
    self.healthy.touch()
    for name, value in (
      ("LOCK_FILE", self.lock),
      ("HYPERVISOR_REBOOT_MARKER", self.reboot),
      ("TRIAL_MARKER", self.trial),
      ("HEALTHY_MARKER", self.healthy),
      ("UPDATE_PUBLIC_KEY", self.public_key),
      ("SOC_SERIAL", self.soc_serial),
    ):
      patcher = mock.patch.object(firmware, name, value)
      patcher.start()
      self.addCleanup(patcher.stop)
    # A file has no erase request. A write replaces the sector.
    patcher = mock.patch.object(firmware.fcntl, "ioctl")
    self.erase = patcher.start()
    self.addCleanup(patcher.stop)

  def install(self, **arguments):
    return firmware.install(self.device, self.recipe, self.state, busy=self.busy, **arguments)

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

  def test_busy_program_defers_the_installation(self):
    self.busy.write_text("engaged")
    self.assertEqual(self.install(), {"state": "deferred", "reason": "program busy"})
    self.assertEqual(self.device.read_bytes(), self.before)
    self.assertFalse(self.state.exists())
    self.busy.unlink()
    self.assertEqual(self.install()["state"], "installed")

  def test_missing_or_tampered_signature_is_rejected(self):
    sig = self.recipe / "uboot.json.sig"
    original = sig.read_bytes()
    sig.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])
    with self.assertRaisesRegex(firmware.FirmwareError, "signature"):
      self.install()
    sig.unlink()
    with self.assertRaisesRegex(firmware.FirmwareError, "signature"):
      self.install()
    self.assertEqual(self.device.read_bytes(), self.before)

  def test_cached_current_state_skips_nor_reads_until_forced(self):
    self.soc_serial.write_text("3615161049\n")
    self.assertEqual(self.install()["state"], "installed")
    with mock.patch.object(firmware, "read_all", side_effect=AssertionError("unexpected NOR read")):
      cached = self.install()
    self.assertEqual(cached["state"], "current")
    self.assertTrue(cached["cached"])
    forced = self.install(force=True)
    self.assertEqual(forced["state"], "current")
    self.assertNotIn("cached", forced)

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

  def test_hypervisor_reboot_marker_defers_without_probing_or_writing(self):
    self.reboot.touch()
    with mock.patch.object(firmware, "find_mtd", side_effect=AssertionError("unexpected MTD probe")):
      result = firmware.install(None, self.recipe, self.state, busy=self.busy)
    self.assertEqual(result, {"state": "deferred", "reason": "hypervisor reboot pending"})
    self.assertEqual(self.device.read_bytes(), self.before)
    self.assertFalse(self.state.exists())
    self.reboot.unlink()
    self.assertEqual(self.install()["state"], "installed")

  def test_trial_or_unhealthy_boot_defers_without_probing_or_writing(self):
    self.trial.touch()
    with mock.patch.object(firmware, "find_mtd", side_effect=AssertionError("unexpected MTD probe")):
      result = firmware.install(None, self.recipe, self.state, busy=self.busy)
    self.assertEqual(result, {"state": "deferred", "reason": "trial boot pending"})
    self.assertEqual(self.device.read_bytes(), self.before)
    self.trial.unlink()

    self.healthy.unlink()
    with mock.patch.object(firmware, "find_mtd", side_effect=AssertionError("unexpected MTD probe")):
      result = firmware.install(None, self.recipe, self.state, busy=self.busy)
    self.assertEqual(result, {"state": "deferred", "reason": "boot not healthy"})
    self.assertEqual(self.device.read_bytes(), self.before)
    self.healthy.touch()
    self.assertEqual(self.install()["state"], "installed")

  def test_write_loop_masks_termination_signals_and_restores_handlers(self):
    import signal
    observed: list[dict[int, object]] = []
    write = os.pwrite
    original_term = signal.getsignal(signal.SIGTERM)
    original_int = signal.getsignal(signal.SIGINT)
    original_hup = signal.getsignal(signal.SIGHUP)

    def pwrite_check_signals(fd, data, offset):
      observed.append({
        signal.SIGTERM: signal.getsignal(signal.SIGTERM),
        signal.SIGINT: signal.getsignal(signal.SIGINT),
        signal.SIGHUP: signal.getsignal(signal.SIGHUP),
      })
      # Delivering SIGTERM mid-write must not terminate or interrupt the SPI NOR write loop.
      os.kill(os.getpid(), signal.SIGTERM)
      return write(fd, data, offset)

    with mock.patch.object(firmware.os, "pwrite", side_effect=pwrite_check_signals):
      result = self.install()
    self.assertEqual(result["state"], "installed")
    self.assertEqual(len(observed), result["sectors"])
    for snapshot in observed:
      self.assertEqual(snapshot, {signal.SIGTERM: signal.SIG_IGN, signal.SIGINT: signal.SIG_IGN, signal.SIGHUP: signal.SIG_IGN})
    self.assertEqual(signal.getsignal(signal.SIGTERM), original_term)
    self.assertEqual(signal.getsignal(signal.SIGINT), original_int)
    self.assertEqual(signal.getsignal(signal.SIGHUP), original_hup)

    # Handlers are also restored if write_sector fails mid-loop.
    self.device.write_bytes(self.before)
    with mock.patch.object(firmware.os, "pwrite", return_value=0), self.assertRaises(firmware.FirmwareError):
      self.install()
    self.assertEqual(signal.getsignal(signal.SIGTERM), original_term)
    self.assertEqual(signal.getsignal(signal.SIGINT), original_int)
    self.assertEqual(signal.getsignal(signal.SIGHUP), original_hup)

  def test_boot_firmware_service_waits_for_trial_marker_to_clear(self):
    root = Path(self.temporary.name)
    bin_dir = root / "bin_trial"
    run_dir = root / "run_trial"
    recipe_dir = root / "share_trial"
    data_dir = root / "data_trial"
    for directory in (bin_dir, run_dir, recipe_dir, data_dir):
      directory.mkdir(parents=True)
    (recipe_dir / "uboot.json").write_text("{}\n")
    (run_dir / "vamos-boot-healthy").touch()
    trial_file = run_dir / "vamos-trial-boot"
    trial_file.touch()
    calls = root / "trial.calls"
    installer = bin_dir / "vamos-boot-firmware"
    installer.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 0\n')
    sv_bin = bin_dir / "sv"
    sv_bin.write_text('#!/bin/sh\nexit 0\n')
    for tool in (installer, sv_bin):
      tool.chmod(0o755)
    script = self._prepare_service("userspace/root/etc/sv/vamos-boot-firmware/run", {
      "/usr/share/vamos/boot-firmware/": f"{recipe_dir}/",
      "/run/": f"{run_dir}/",
      "/data/": f"{data_dir}/",
      "/usr/bin/vamos-boot-firmware": str(installer),
    })
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    proc = subprocess.Popen(["sh", str(script)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
      time.sleep(0.3)
      self.assertFalse(calls.exists(), "service ran while vamos-trial-boot was present")
      trial_file.unlink()
      out, _ = proc.communicate(timeout=5)
      self.assertEqual(proc.returncode, 0, out)
      self.assertTrue(calls.exists(), "service did not proceed after vamos-trial-boot cleared")
    finally:
      if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=5)

  def test_busy_lock_defers_without_probing_or_writing(self):
    self.lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(self.lock, os.O_CREAT | os.O_RDWR, 0o600)
    self.addCleanup(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
      with mock.patch.object(firmware, "find_mtd", side_effect=AssertionError("unexpected MTD probe")):
        result = firmware.install(None, self.recipe, self.state, busy=self.busy)
      self.assertEqual(result, {"state": "deferred", "reason": "busy"})
      self.assertEqual(self.device.read_bytes(), self.before)
    finally:
      fcntl.flock(fd, fcntl.LOCK_UN)
    self.assertEqual(self.install()["state"], "installed")

  def test_install_holds_exclusive_lock_during_writes_and_releases_it(self):
    checked = 0
    write = os.pwrite

    def pwrite_while_locked(fd, data, offset):
      nonlocal checked
      probe = os.open(self.lock, os.O_RDWR)
      try:
        with self.assertRaises(BlockingIOError):
          fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked += 1
      finally:
        os.close(probe)
      return write(fd, data, offset)

    with mock.patch.object(firmware.os, "pwrite", side_effect=pwrite_while_locked):
      result = self.install()
    self.assertEqual(result["state"], "installed")
    self.assertEqual(checked, result["sectors"])
    probe = os.open(self.lock, os.O_RDWR)
    try:
      fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
      fcntl.flock(probe, fcntl.LOCK_UN)
    finally:
      os.close(probe)

  def test_find_mtd_modprobes_when_other_mtd_exists(self):
    mtd_root = Path(self.temporary.name) / "mtd"
    (mtd_root / "mtd0").mkdir(parents=True)
    (mtd_root / "mtd0/name").write_text("other\n")

    def fake_modprobe(command, check=False):
      self.assertEqual(command, ["modprobe", firmware.MTD_NAME])
      (mtd_root / "mtd1").mkdir(parents=True)
      (mtd_root / "mtd1/name").write_text(f"{firmware.MTD_NAME}\n")
      (mtd_root / "mtd1/size").write_text(f"{firmware.NOR_SIZE}\n")
      (mtd_root / "mtd1/erasesize").write_text(f"{firmware.SECTOR}\n")

    with mock.patch.object(firmware, "MTD_ROOT", mtd_root), mock.patch.object(firmware.subprocess, "run", side_effect=fake_modprobe) as run:
      self.assertEqual(firmware.find_mtd(), Path("/dev/mtd1"))
    run.assert_called_once()

  def _prepare_service(self, relative_path: str, replacements: dict[str, str]) -> Path:
    service_dir = Path(self.temporary.name) / "sv" / Path(relative_path).parent.name
    service_dir.mkdir(parents=True, exist_ok=True)
    script = service_dir / "run"
    text = (ROOT / relative_path).read_text()
    for old, new in replacements.items():
      text = text.replace(old, new)
    script.write_text(text)
    script.chmod(0o755)
    return script

  def test_boot_firmware_service_skips_when_hypervisor_reboot_pending(self):
    root = Path(self.temporary.name)
    bin_dir = root / "bin"
    run_dir = root / "run"
    recipe_dir = root / "share"
    for directory in (bin_dir, run_dir, recipe_dir):
      directory.mkdir(parents=True)
    (recipe_dir / "uboot.json").write_text("{}\n")
    (run_dir / "vamos-hypervisor-reboot-required").touch()
    (run_dir / "vamos-boot-healthy").touch()
    calls = root / "install.calls"
    installer = bin_dir / "vamos-boot-firmware"
    installer.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    sv_bin = bin_dir / "sv"
    sv_bin.write_text('#!/bin/sh\nexit 0\n')
    for tool in (installer, sv_bin):
      tool.chmod(0o755)
    script = self._prepare_service("userspace/root/etc/sv/vamos-boot-firmware/run", {
      "/usr/share/vamos/boot-firmware/": f"{recipe_dir}/",
      "/run/": f"{run_dir}/",
      "/usr/bin/vamos-boot-firmware": str(installer),
    })
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertFalse(calls.exists())
    self.assertTrue((script.parent / "down").exists())

  def test_boot_firmware_service_uses_current_output_not_stale_state_json(self):
    root = Path(self.temporary.name)
    bin_dir = root / "bin2"
    run_dir = root / "run2"
    recipe_dir = root / "share2"
    data_dir = root / "data2"
    for directory in (bin_dir, run_dir, recipe_dir, data_dir / "vamos/boot-firmware"):
      directory.mkdir(parents=True)
    (recipe_dir / "uboot.json").write_text("{}\n")
    (run_dir / "vamos-boot-healthy").touch()
    # Stale state.json from an older OS must not stop retries when current run returns deferred.
    (data_dir / "vamos/boot-firmware/state.json").write_text('{"state": "unsupported"}\n')
    counter = root / "counter"
    installer = bin_dir / "vamos-boot-firmware"
    installer.write_text(
      "#!/bin/sh\n"
      f'n="$(cat "{counter}" 2>/dev/null || echo 0)"\n'
      'n=$((n + 1))\n'
      f'echo "$n" > "{counter}"\n'
      'if [ "$n" -eq 1 ]; then\n'
      '  echo \'{"reason": "program busy", "state": "deferred"}\'\n'
      '  exit 3\n'
      'fi\n'
      'echo \'{"state": "installed"}\'\n'
      'exit 0\n'
    )
    sv_bin = bin_dir / "sv"
    sv_bin.write_text('#!/bin/sh\nexit 0\n')
    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text('#!/bin/sh\nexit 0\n')
    for tool in (installer, sv_bin, sleep_bin):
      tool.chmod(0o755)
    script = self._prepare_service("userspace/root/etc/sv/vamos-boot-firmware/run", {
      "/usr/share/vamos/boot-firmware/": f"{recipe_dir}/",
      "/run/": f"{run_dir}/",
      "/data/": f"{data_dir}/",
      "/usr/bin/vamos-boot-firmware": str(installer),
    })
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertEqual(counter.read_text().strip(), "2")

    # Current run reporting unsupported still stops immediately after one call.
    (script.parent / "down").unlink()
    counter.write_text("0\n")
    installer.write_text(
      "#!/bin/sh\n"
      f'n="$(cat "{counter}" 2>/dev/null || echo 0)"\n'
      f'echo $((n + 1)) > "{counter}"\n'
      'echo \'{"reason": "unknown", "state": "unsupported"}\'\n'
      'exit 3\n'
    )
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertEqual(counter.read_text().strip(), "1")
    self.assertTrue((script.parent / "down").exists())

  def test_boot_firmware_service_fast_path_skips_python_when_state_matches(self):
    root = Path(self.temporary.name)
    bin_dir = root / "bin_fast"
    run_dir = root / "run_fast"
    recipe_dir = root / "share_fast"
    data_dir = root / "data_fast"
    soc_serial = root / "soc_serial_fast"
    for directory in (bin_dir, run_dir, recipe_dir, data_dir / "vamos/boot-firmware"):
      directory.mkdir(parents=True)
    recipe_bytes = b'{"core_sha256":"abc"}\n'
    (recipe_dir / "uboot.json").write_bytes(recipe_bytes)
    (run_dir / "vamos-boot-healthy").touch()
    soc_serial.write_text("3615161049\n")
    (data_dir / "vamos/boot-firmware/state.json").write_text(json.dumps({
      "recipe_sha256": firmware.sha(recipe_bytes),
      "soc_serial": "3615161049",
      "state": "installed",
    }, indent=2, sort_keys=True) + "\n")
    calls = root / "fast.calls"
    installer = bin_dir / "vamos-boot-firmware"
    installer.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 0\n')
    sv_bin = bin_dir / "sv"
    sv_bin.write_text('#!/bin/sh\nexit 0\n')
    for tool in (installer, sv_bin):
      tool.chmod(0o755)
    script = self._prepare_service("userspace/root/etc/sv/vamos-boot-firmware/run", {
      "/usr/share/vamos/boot-firmware/": f"{recipe_dir}/",
      "/run/": f"{run_dir}/",
      "/data/": f"{data_dir}/",
      "/sys/devices/soc0/serial_number": str(soc_serial),
      "/usr/bin/vamos-boot-firmware": str(installer),
    })
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertFalse(calls.exists(), "fast path must skip vamos-boot-firmware when recipe and serial match")
    self.assertTrue((script.parent / "down").exists())

    # Changing the recipe invalidates the fast path and invokes the installer.
    (script.parent / "down").unlink()
    (recipe_dir / "uboot.json").write_bytes(b'{"core_sha256":"def"}\n')
    completed = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
    self.assertTrue(calls.exists(), "changed recipe must invoke vamos-boot-firmware")

  def test_hypervisor_reboot_waits_for_firmware_lock_and_blocks_new_writes(self):
    root = Path(self.temporary.name)
    bin_dir = root / "bin3"
    run_dir = root / "run3"
    for directory in (bin_dir, run_dir / "lock"):
      directory.mkdir(parents=True)
    (run_dir / "vamos-hypervisor-reboot-required").touch()
    (run_dir / "vamos-stage1-ready").touch()
    reboot_called = root / "reboot.called"
    reboot_bin = bin_dir / "reboot"
    reboot_bin.write_text(f'#!/bin/sh\ntouch "{reboot_called}"\n')
    sync_bin = bin_dir / "sync"
    sync_bin.write_text('#!/bin/sh\nexit 0\n')
    for tool in (reboot_bin, sync_bin):
      tool.chmod(0o755)
    lock_path = run_dir / "lock/vamos-boot-firmware.lock"
    script = self._prepare_service("userspace/root/etc/sv/vamos-hypervisor-reboot/run", {
      "/run/": f"{run_dir}/",
    })
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

    # Hold the firmware lock as boot_firmware.py does during an SPI NOR write.
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    process = subprocess.Popen(["sh", str(script)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
      time.sleep(0.3)
      self.assertFalse(reboot_called.exists(), "reboot ran while SPI NOR firmware lock was held")
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
      os.close(lock_fd)
      lock_fd = -1
      deadline = time.monotonic() + 5
      while not reboot_called.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
      self.assertTrue(reboot_called.exists(), "reboot did not run after firmware lock was released")
      # While vamos-hypervisor-reboot holds fd 9 through shutdown, new installs must defer as busy.
      result = firmware.install(
        self.device, self.recipe, self.state, busy=self.busy, force=True,
        lock_file=lock_path, hypervisor_reboot=root / "absent",
      )
      self.assertEqual(result, {"state": "deferred", "reason": "busy"})
      self.assertEqual(self.device.read_bytes(), self.before)
    finally:
      if lock_fd >= 0:
        os.close(lock_fd)
      process.terminate()
      process.wait(timeout=5)
      process.stdout.close()


if __name__ == "__main__":
  unittest.main()
