import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch


MODULE_PATH = Path(__file__).resolve().parents[1] / "userspace/root/usr/lib/vamos/hardware.py"
spec = importlib.util.spec_from_file_location("vamos_hardware", MODULE_PATH)
assert spec is not None and spec.loader is not None
hardware = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hardware)


class HardwarePolicyTest(unittest.TestCase):
  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.root = Path(temporary.name)
    for name in ("SYS", "PROC", "DEV"):
      patcher = patch.object(hardware, name, self.root / name.lower())
      patcher.start()
      self.addCleanup(patcher.stop)

  def write(self, path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)
    return path

  def gpu(self):
    control = self.write(hardware.SYS / "devices/platform/soc@0/3d00000.gpu/power/control", "on")
    governor = self.write(hardware.SYS / "class/devfreq/3d00000.gpu/governor", "simple_ondemand")
    frequency = self.write(hardware.SYS / "class/devfreq/3d00000.gpu/userspace/set_freq", "0")
    return control, governor, frequency

  def test_initialize_routes_irqs_and_all_spi_workers(self):
    kmsg = self.write(hardware.DEV / "kmsg", "")
    kmsg.chmod(0o600)
    stats = self.write(hardware.SYS / "kernel/debug/ufshcd/ufs/stats", "")
    stats.chmod(0o600)
    default = self.write(hardware.PROC / "irq/default_smp_affinity", "ff")
    camera_latency = self.write(hardware.SYS / "devices/system/cpu/cpu6/power/pm_qos_resume_latency_us", "0")
    other_latency = self.write(hardware.SYS / "devices/system/cpu/cpu7/power/pm_qos_resume_latency_us", "0")
    _, governor, frequency = self.gpu()
    affinities = []
    for irq, action in enumerate(("msm_vidc", "i2c_geni,other", "spi_geni", "spi_geni_extra",
                                  "venus", "988000.i2c", "998000.i2c", "a88000.i2c", "a90000.spi")):
      self.write(hardware.SYS / f"kernel/irq/{irq}/actions", action)
      affinities.append(self.write(hardware.PROC / f"irq/{irq}/smp_affinity_list", "0-7"))

    with patch.object(hardware.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "101\n102\n")) as run:
      hardware.initialize()

    self.assertEqual([p.read_text() for p in affinities], ["2", "2", "3", "0-7", "2", "2", "2", "2", "3"])
    self.assertEqual(default.read_text(), "ff")
    self.assertEqual(camera_latency.read_text(), "100")
    self.assertEqual(other_latency.read_text(), "0")
    self.assertEqual(kmsg.stat().st_mode & 0o777, 0o622)
    self.assertEqual(stats.stat().st_mode & 0o777, 0o644)
    self.assertEqual(governor.read_text(), "userspace")
    self.assertEqual(frequency.read_text(), "812000000")
    self.assertEqual(run.call_args_list[1:], [
      call(["chrt", "-f", "-p", "1", "101"], check=False),
      call(["taskset", "-pc", "3", "101"], check=False),
      call(["chrt", "-f", "-p", "1", "102"], check=False),
      call(["taskset", "-pc", "3", "102"], check=False),
    ])

  def test_gpu_power_save_restores_clock_when_leaving_idle(self):
    control, governor, frequency = self.gpu()
    hardware.set_gpu_power_save(True)
    self.assertEqual(control.read_text(), "auto")
    self.assertEqual(governor.read_text(), "simple_ondemand")
    hardware.set_gpu_power_save(False)
    self.assertEqual(control.read_text(), "on")
    self.assertEqual(governor.read_text(), "userspace")
    self.assertEqual(frequency.read_text(), "812000000")

  def test_program_power_save(self):
    cpu = hardware.SYS / "devices/system/cpu"
    online = [self.write(cpu / f"cpu{i}/online", "1") for i in range(4, 8)]
    latency = [self.write(cpu / f"cpu{i}/power/pm_qos_resume_latency_us", "0") for i in (0, 7)]
    policies = {name: (self.write(cpu / f"cpufreq/{name}/scaling_governor", "schedutil"),
                       self.write(cpu / f"cpufreq/{name}/scaling_max_freq", "2000000")) for name in ("policy0", "policy4", "policy7")}
    self.write(hardware.SYS / "kernel/irq/5/actions", "ipcc_0")
    self.write(hardware.SYS / "kernel/irq/6/actions", "acb3000.isp_msm_vfe2")
    irqs = [self.write(hardware.PROC / f"irq/{irq}/smp_affinity_list", "0-1") for irq in (5, 6)]

    hardware.set_power_save(True)
    self.assertEqual([p.read_text() for p in online], ["0"] * 4)
    self.assertEqual([p.read_text() for p in latency], ["0", "0"])
    self.assertEqual({name: governor.read_text() for name, (governor, _) in policies.items()},
                     {"policy0": "ondemand", "policy4": "schedutil", "policy7": "schedutil"})
    self.assertEqual([p.read_text() for p in irqs], ["0-1", "0-1"])

    hardware.set_power_save(False)
    self.assertEqual([p.read_text() for p in online], ["1"] * 4)
    self.assertEqual([p.read_text() for p in latency], ["100", "100"])
    self.assertEqual({name: (g.read_text(), f.read_text()) for name, (g, f) in policies.items()},
                     {name: ("performance", "1689600") for name in policies})
    self.assertEqual([p.read_text() for p in irqs], ["0", "6"])

    hw_maxes = {"policy0": "1958400", "policy4": "2400000", "policy7": "2707200"}
    for name, freq in hw_maxes.items():
      self.write(cpu / f"cpufreq/{name}/cpuinfo_max_freq", freq)
    hardware.set_power_save(False, full=True)
    self.assertEqual({name: (g.read_text(), f.read_text()) for name, (g, f) in policies.items()},
                     {name: ("performance", hw_maxes[name]) for name in policies})

    hardware.set_power_save(True)
    self.assertEqual(policies["policy0"][1].read_text(), "1689600")

  def test_usb_runtime_pm(self):
    autosuspend = self.write(hardware.SYS / "devices/platform/soc@0/a600000.usb/power/autosuspend_delay_ms", "2000")
    usb_controls = [
      self.write(hardware.SYS / f"devices/platform/soc@0/{dev}/power/control", "on")
      for dev in ("a600000.usb", "88e3000.phy", "88e8000.phy")
    ]
    hardware.enable_usb_runtime_pm()
    self.assertEqual(autosuspend.read_text(), "1000")
    self.assertEqual([p.read_text() for p in usb_controls], ["auto"] * 3)

  def test_thermal_policy_preserves_critical_and_unrelated_trips(self):
    temps = []
    for index, (zone_type, trip_type, temp) in enumerate((
      ("cpu0-thermal", "passive", "90000"),
      ("gpuss0-thermal", "hot", "95000"),
      ("cpu1-thermal", "critical", "100000"),
      ("ufs-thermal", "passive", "90000"),
      ("ddr-thermal", "passive", "85000"),
    )):
      zone = hardware.SYS / f"class/thermal/thermal_zone{index}"
      self.write(zone / "type", zone_type)
      self.write(zone / "trip_point_0_type", trip_type)
      temps.append(self.write(zone / "trip_point_0_temp", temp))
    hardware.raise_thermal_limits()
    self.assertEqual([p.read_text() for p in temps], ["100000", "105000", "100000", "90000", "85000"])

  def test_gpu_trips_remain_ordered_across_repeated_initialization(self):
    trips = []
    for index in range(2):
      zone = hardware.SYS / f"class/thermal/thermal_zone{index}"
      self.write(zone / "type", f"gpuss{index}-thermal")
      temps = []
      for trip, temp in enumerate((95000, 100000, 105000, 110000)):
        self.write(zone / f"trip_point_{trip}_type", "critical" if trip == 3 else "passive")
        temps.append(self.write(zone / f"trip_point_{trip}_temp", str(temp)))
      trips.append(temps)
    for _ in range(3):
      hardware.raise_thermal_limits()
      for temps in trips:
        self.assertEqual([p.read_text() for p in temps], ["105000", "108000", "109000", "110000"])

  def panda_pins(self, base):
    root = hardware.SYS / "class/gpio"
    self.write(root / f"gpiochip{base}/label", "f100000.pinctrl\n")
    self.write(root / f"gpiochip{base}/base", str(base))
    for offset in (28, 31):
      self.write(root / f"gpio{base + offset}/direction", "in")
      self.write(root / f"gpio{base + offset}/value", "0")
    return [root / f"gpio{base + offset}/value" for offset in (28, 31)]

  def test_panda_reset_and_rom_entry_with_dynamic_gpio_base(self):
    for base, bootloader in ((547, False), (512, True)):
      with self.subTest(base=base, bootloader=bootloader):
        boot, reset = self.panda_pins(base)
        levels = []
        def delay(_):
          levels.append((boot.read_text(), reset.read_text()))
        with patch.object(hardware, "PANDA_RESET_LOCK", self.root / "panda.lock"), \
             patch.object(hardware.time, "sleep", side_effect=delay):
          hardware.reset_panda(bootloader)
        self.assertEqual(levels, [(str(int(bootloader)), "1"), (str(int(bootloader)), "0")])
        self.assertEqual((boot.read_text(), reset.read_text()), ("0", "0"))
        self.assertFalse((boot.parent.parent / f"gpio{base + 27}").exists())
        # Do not leave two matching chips for the next subtest.
        (boot.parent.parent / f"gpiochip{base}/label").write_text("other-controller")

  def test_panda_recovery_releases_both_pins_on_failure(self):
    boot, reset = self.panda_pins(547)
    with patch.object(hardware, "PANDA_RESET_LOCK", self.root / "panda.lock"), \
         patch.object(hardware.time, "sleep", side_effect=RuntimeError("interrupted")):
      with self.assertRaisesRegex(RuntimeError, "interrupted"):
        hardware.reset_panda(True)
    self.assertEqual((boot.read_text(), reset.read_text()), ("0", "0"))

  def test_panda_heartbeat_spi_request_matches_panda_protocol(self):
    import binascii
    import struct
    packet = hardware._build_spi_request(0, 0x11223344, hardware._PANDA_HEARTBEAT_CTRL, max_rx_len=0)
    self.assertEqual(len(packet), 20)
    endpoint, req_id, tx_len, rx_len = struct.unpack_from("<BIHH", packet, 0)
    self.assertEqual((endpoint, req_id, tx_len, rx_len), (0, 0x11223344, 7, 11))
    self.assertEqual(packet[9:16], struct.pack("<BHHH", 0xF3, 0, 0, 0))
    self.assertEqual(struct.unpack_from("<I", packet, 16)[0], binascii.crc32(packet[:16]))

  def test_wake_panda_skips_reset_when_already_awake(self):
    marker = self.root / "run/vamos/panda-bootkick-cleared"
    with patch.object(hardware, "PANDA_BOOTKICK_CLEARED", marker), \
         patch.object(hardware, "_get_panda_info", return_value=(b"\x01" * 12, 0x0A, hardware._PANDA_PID_APP)), \
         patch.object(hardware, "_send_panda_heartbeat", side_effect=[True, True]) as hb, \
         patch.object(hardware, "reset_panda") as reset, \
         patch.object(hardware.time, "sleep") as sleep:
      self.assertTrue(hardware.wake_panda())
    reset.assert_not_called()
    sleep.assert_called_once_with(0.55)
    self.assertEqual(hb.call_count, 2)
    self.assertTrue(marker.exists())
    # Second call with marker present skips the 0.55s bootkick delay.
    with patch.object(hardware, "PANDA_BOOTKICK_CLEARED", marker), \
         patch.object(hardware, "_get_panda_info", return_value=(b"\x01" * 12, 0x0A, hardware._PANDA_PID_APP)), \
         patch.object(hardware, "_send_panda_heartbeat", return_value=True) as hb2, \
         patch.object(hardware.time, "sleep") as sleep2:
      self.assertTrue(hardware.wake_panda())
    sleep2.assert_not_called()
    self.assertEqual(hb2.call_count, 1)

  def test_wake_panda_resets_when_sleeping_and_sends_followup_heartbeat(self):
    marker = self.root / "run/vamos/panda-bootkick-cleared"
    with patch.object(hardware, "PANDA_BOOTKICK_CLEARED", marker), \
         patch.object(hardware, "_get_panda_info", side_effect=[None, (b"\x01" * 12, 0x0A, hardware._PANDA_PID_APP)]), \
         patch.object(hardware, "_send_panda_heartbeat", side_effect=[True, True]) as hb, \
         patch.object(hardware, "reset_panda") as reset, \
         patch.object(hardware.time, "sleep") as sleep:
      self.assertTrue(hardware.wake_panda())
    reset.assert_called_once_with(bootloader=False)
    sleep.assert_called_once_with(0.55)
    self.assertEqual(hb.call_count, 2)

  def test_wake_panda_flashes_bootstub_only_panda(self):
    fw_dir = self.root / "panda_fw"
    fw_dir.mkdir()
    (fw_dir / "panda_h7.bin.signed").write_bytes(b"app")
    marker = self.root / "run/vamos/panda-bootkick-cleared"
    with patch.object(hardware, "PANDA_FW_DIR", fw_dir), \
         patch.object(hardware, "PANDA_BOOTKICK_CLEARED", marker), \
         patch.object(hardware, "_get_panda_info", side_effect=[
           (b"\x01" * 12, 0x0A, hardware._PANDA_PID_BOOTSTUB),
           (b"\x01" * 12, 0x0A, hardware._PANDA_PID_APP),
         ]), \
         patch.object(hardware, "_flash_panda_app", return_value=True) as flash_app, \
         patch.object(hardware, "_send_panda_heartbeat", side_effect=[True, True]), \
         patch.object(hardware, "reset_panda") as reset, \
         patch.object(hardware.time, "sleep"):
      self.assertTrue(hardware.wake_panda())
    reset.assert_not_called()
    flash_app.assert_called_once_with(fw_dir / "panda_h7.bin.signed")

  def test_wake_panda_recovers_blank_panda_via_rom_bootloader(self):
    fw_dir = self.root / "panda_fw"
    fw_dir.mkdir()
    (fw_dir / "bootstub.panda_h7.bin").write_bytes(b"bootstub")
    (fw_dir / "panda_h7.bin.signed").write_bytes(b"app")
    marker = self.root / "run/vamos/panda-bootkick-cleared"
    with patch.object(hardware, "PANDA_FW_DIR", fw_dir), \
         patch.object(hardware, "PANDA_BOOTKICK_CLEARED", marker), \
         patch.object(hardware, "_get_panda_info", side_effect=[
           None,
           None,
           (b"\x01" * 12, 0x0A, hardware._PANDA_PID_BOOTSTUB),
           (b"\x01" * 12, 0x0A, hardware._PANDA_PID_APP),
         ]), \
         patch.object(hardware, "_recover_panda_rom", return_value=True) as recover, \
         patch.object(hardware, "_flash_panda_app", return_value=True) as flash_app, \
         patch.object(hardware, "_send_panda_heartbeat", side_effect=[True, True]), \
         patch.object(hardware, "reset_panda") as reset, \
         patch.object(hardware.time, "sleep"):
      self.assertTrue(hardware.wake_panda())
    reset.assert_called_once_with(bootloader=False)
    recover.assert_called_once_with(fw_dir / "bootstub.panda_h7.bin")
    flash_app.assert_called_once_with(fw_dir / "panda_h7.bin.signed")

  def test_wake_panda_returns_false_when_no_panda_responds(self):
    with patch.object(hardware, "PANDA_FW_DIR", self.root / "empty"), \
         patch.object(hardware, "_get_panda_info", side_effect=[None, None]), \
         patch.object(hardware, "reset_panda") as reset, \
         patch.object(hardware.time, "sleep") as sleep:
      self.assertFalse(hardware.wake_panda())
    reset.assert_called_once_with(bootloader=False)
    sleep.assert_not_called()

  def test_disable_idle_gnss_requests_low_output_and_ignores_busy(self):
    chip = self.root / "sys/bus/platform/devices/f100000.pinctrl/gpiochip0"
    chip.mkdir(parents=True)
    captured = []

    def fake_ioctl(fd, code, req):
      captured.append((fd, code, req.lineoffsets[0], req.flags, req.default_values[0], req.lines))
      req.fd = 42
      return 0

    with patch.object(hardware.os, "open", return_value=11) as mock_open, \
         patch.object(hardware.fcntl, "ioctl", side_effect=fake_ioctl), \
         patch.object(hardware.os, "close") as mock_close:
      hardware.disable_idle_gnss()
    mock_open.assert_called_once_with("/dev/gpiochip0", hardware.os.O_RDWR)
    self.assertEqual(captured, [(11, hardware._GPIO_GET_LINEHANDLE_IOCTL, 56, hardware._GPIOHANDLE_REQUEST_OUTPUT, 0, 1)])
    self.assertEqual([c.args for c in mock_close.call_args_list], [(42,), (11,)])

    with patch.object(hardware.os, "open", return_value=11), \
         patch.object(hardware.fcntl, "ioctl", side_effect=OSError(16, "Device or resource busy")), \
         patch.object(hardware.os, "close") as mock_close:
      hardware.disable_idle_gnss()
    mock_close.assert_called_once_with(11)


if __name__ == "__main__":
  unittest.main()
