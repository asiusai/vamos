import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "userspace/power-monitor/power-monitor.c"


class PowerMonitorTests(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.build = tempfile.TemporaryDirectory()
    cls.binary = Path(cls.build.name) / "vamos-power-monitor"
    subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-O2", "-o", str(cls.binary), str(SOURCE), "-lm"], check=True)

  @classmethod
  def tearDownClass(cls):
    cls.build.cleanup()

  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name)
    for sub in ("var/tmp", "data/vamos", "run/vamos/vamosd", "proc/net"):
      (self.root / sub).mkdir(parents=True)
    self.marker = self.root / "poweroff.called"
    self.poweroff = self.root / "fake-poweroff"
    self.poweroff.write_text(f"#!/bin/sh\ntouch '{self.marker}'\n")
    self.poweroff.chmod(0o755)

  def run_monitor(self, threshold="0.5", interval="1"):
    proc = subprocess.Popen(
      [str(self.binary), "--root", str(self.root), "--threshold", threshold, "--interval", interval, "--poweroff-cmd", str(self.poweroff)],
      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
    return proc

  def test_idle_triggers_shutdown_with_safe_log_permissions(self):
    proc = self.run_monitor(threshold="0.3", interval="1")
    proc.wait(timeout=5)
    self.assertEqual(proc.returncode, 0)
    self.assertTrue(self.marker.exists())
    log = self.root / "data/vamos/power-monitor.log"
    self.assertTrue(log.is_file())
    self.assertEqual(log.stat().st_mode & 0o777, 0o644)
    self.assertIn("SHUTDOWN", log.read_text())

  def test_busy_lock_prevents_shutdown(self):
    (self.root / "run/vamos/vamosd/busy").write_text("engaged")
    proc = self.run_monitor(threshold="0.3", interval="1")
    time.sleep(1.5)
    self.assertIsNone(proc.poll())
    self.assertFalse(self.marker.exists())

  def test_program_heartbeat_prevents_shutdown(self):
    (self.root / "var/tmp/power_watchdog").write_text(f"{time.monotonic() + 60:.3f}")
    proc = self.run_monitor(threshold="0.3", interval="1")
    time.sleep(1.5)
    self.assertIsNone(proc.poll())
    self.assertFalse(self.marker.exists())

  def test_active_ssh_prevents_shutdown(self):
    # Local port 0x0016 (22) in state 01 (ESTABLISHED)
    (self.root / "proc/net/tcp").write_text(
      "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
      "   0: 0100007F:0016 0100007F:C350 01 00000000:00000000 00:00000000 00000000     0        0 12345\n"
    )
    proc = self.run_monitor(threshold="0.3", interval="1")
    time.sleep(1.5)
    self.assertIsNone(proc.poll())
    self.assertFalse(self.marker.exists())


if __name__ == "__main__":
  unittest.main()
