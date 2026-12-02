import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "userspace/usb-role/usb-role.c"
CONTROLLER = "a600000.usb"


class UsbRoleTests(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.build = tempfile.TemporaryDirectory()
    cls.binary = Path(cls.build.name) / "vamos-usb-role"
    subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-O2", "-o", str(cls.binary), str(SOURCE)], check=True)

  @classmethod
  def tearDownClass(cls):
    cls.build.cleanup()

  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name)
    self.role = self.root / f"sys/class/usb_role/{CONTROLLER}-role-switch/role"
    self.state = self.root / f"sys/class/udc/{CONTROLLER}/state"
    self.bus = self.root / f"sys/bus/platform/devices/{CONTROLLER}/xhci-hcd.0.auto/usb3"
    for path in (self.role.parent, self.state.parent, self.bus / "3-0:1.0"):
      path.mkdir(parents=True)
    self.role.write_text("host\n")
    self.state.write_text("not attached\n")
    self.process = None

  def start(self):
    # Times in ms: first probe 150, later probes 60, device gone 80, intervals 100, 200, 400, 800, 1200.
    self.process = subprocess.Popen([str(self.binary), "--root", str(self.root), "--tick-ms", "25", "--probe-tick-ms", "2", "--boot-probe-ms", "150",
                                     "--probe-ms", "60", "--gone-ms", "80", "--reset-grace-ms", "300", "--retry-ms", "50",
                                     "--backoff-unit-ms", "20"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    self.addCleanup(self.stop)

  def stop(self):
    if self.process and self.process.poll() is None:
      self.process.terminate()
      self.process.wait(timeout=5)
    if self.process and self.process.stdout:
      self.process.stdout.close()

  def set_state(self, state):
    # The kernel never shows an empty state, so replace the file in one step.
    temporary = self.state.with_name("state.new")
    temporary.write_text(state + "\n")
    os.replace(temporary, self.state)

  def current(self):
    return self.role.read_text().strip()

  def wait_role(self, role, timeout):
    """Return the seconds until the role file holds `role`."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
      if self.current() == role:
        return time.monotonic() - start
      time.sleep(0.002)
    self.fail(f"role did not become {role} within {timeout} s; it is {self.current()}")

  def stays(self, role, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
      self.assertEqual(self.current(), role)
      time.sleep(0.002)

  def test_nothing_attached_probes_with_longer_intervals(self):
    self.start()
    self.stays("host", 0.1)
    self.wait_role("device", 0.3)
    first = self.wait_role("host", 0.3)
    self.assertGreater(first, 0.06)
    self.wait_role("device", 0.3)
    second = self.wait_role("host", 0.5)
    self.assertGreater(second, first + 0.05)

  def test_device_keeps_host_role_until_it_is_gone(self):
    (self.bus / "3-1").mkdir()
    self.start()
    self.stays("host", 0.5)
    # A bridge restart removes the device for a short time.
    (self.bus / "3-1").rmdir()
    time.sleep(0.04)
    (self.bus / "3-1").mkdir()
    self.stays("host", 0.3)
    (self.bus / "3-1").rmdir()
    self.wait_role("device", 0.4)

  def test_device_found_by_a_later_probe(self):
    self.start()
    self.wait_role("device", 0.4)
    self.wait_role("host", 0.4)
    (self.bus / "3-1").mkdir()
    self.stays("host", 0.5)

  def test_probe_sees_a_device_that_is_present_for_a_short_time(self):
    self.start()
    self.wait_role("device", 0.4)
    self.wait_role("host", 0.4)
    # A bridge at USB 2 leaves after 70 ms and returns at SuperSpeed.
    (self.bus / "3-1").mkdir()
    time.sleep(0.015)
    (self.bus / "3-1").rmdir()
    self.stays("host", 0.07)
    (self.bus / "3-1").mkdir()
    self.stays("host", 0.4)

  def test_interfaces_and_root_hubs_are_not_devices(self):
    (self.bus / "3-0:1.1").mkdir()
    (self.bus / "usb3-port1").mkdir()
    self.start()
    self.wait_role("device", 0.4)

  def test_active_host_stops_probes(self):
    self.start()
    self.wait_role("device", 0.4)
    self.set_state("configured")
    self.stays("device", 0.8)
    self.set_state("not attached")
    self.wait_role("host", 0.4)

  def test_suspended_host_gets_only_slow_probes(self):
    self.start()
    self.wait_role("device", 0.4)
    self.set_state("configured")
    time.sleep(0.2)
    self.set_state("suspended")
    self.stays("device", 0.9)
    self.wait_role("host", 0.6)

  def test_bus_reset_delays_a_probe_for_a_limited_time(self):
    self.start()
    self.wait_role("device", 0.4)
    self.set_state("default")
    self.stays("device", 0.25)
    # The state stays at "default": the grace time ends and probes continue.
    self.wait_role("host", 0.4)

  def test_restart_keeps_an_active_host(self):
    self.role.write_text("device\n")
    self.set_state("configured")
    self.start()
    self.stays("device", 0.5)

  def test_restart_in_device_role_probes_at_once(self):
    self.role.write_text("device\n")
    self.start()
    self.assertLess(self.wait_role("host", 0.2), 0.1)
    self.stays("host", 0.1)
    self.wait_role("device", 0.3)

  def test_signal_starts_a_probe(self):
    self.start()
    self.wait_role("device", 0.4)
    self.set_state("configured")
    self.stays("device", 0.2)
    self.process.send_signal(signal.SIGUSR1)
    self.assertLess(self.wait_role("host", 0.2), 0.1)

  def test_missing_role_switch_is_an_error(self):
    self.role.unlink()
    self.start()
    self.assertEqual(self.process.wait(timeout=2), 1)

  def test_failed_role_write_does_not_flood_the_log(self):
    self.start()
    os.chmod(self.role, 0o444)
    if os.geteuid() == 0:
      self.skipTest("root ignores file modes")
    time.sleep(0.5)
    self.process.terminate()
    output = self.process.communicate(timeout=5)[0]
    self.assertLess(output.count("cannot"), 20)


if __name__ == "__main__":
  unittest.main()
