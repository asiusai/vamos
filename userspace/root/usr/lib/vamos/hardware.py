"""Dragon hardware policy, invoked by the workload when its power state changes."""

import argparse
import fcntl
import subprocess
import sys
import time
from pathlib import Path

SYS = Path("/sys")
PROC = Path("/proc")
DEV = Path("/dev")
PANDA_RESET_LOCK = Path("/run/lock/vamos-panda-reset.lock")


def reset_panda(bootloader: bool = False) -> None:
  root = SYS / "class/gpio"
  chip = next(c for c in root.glob("gpiochip*") if (c / "label").read_text().strip() == "f100000.pinctrl")
  base = int((chip / "base").read_text())
  # Panda v6: header pins 29/31 are TLMM 31/28. Both are active high;
  # the board's reset transistor converts GPIO31 high into STM32 NRST low.
  with PANDA_RESET_LOCK.open("w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    pins = []
    for offset in (28, 31):
      pin = root / f"gpio{base + offset}"
      if not pin.exists():
        (root / "export").write_text(str(base + offset))
        deadline = time.monotonic() + 1.
        while not (pin / "direction").exists():
          if time.monotonic() >= deadline:
            raise TimeoutError(f"GPIO{offset} did not export")
          time.sleep(.01)
      (pin / "direction").write_text("low")
      pins.append(pin / "value")
    boot, reset = pins
    try:
      reset.write_text("1")
      boot.write_text("1" if bootloader else "0")
      time.sleep(.02)
      reset.write_text("0")
      time.sleep(.02)
    finally:
      boot.write_text("0")
      reset.write_text("0")


def affine_irqs(action_cpus: dict[str, int]) -> None:
  for irq in (SYS / "kernel/irq").glob("[0-9]*"):
    try:
      actions = (irq / "actions").read_text().strip().split(",")
    except FileNotFoundError:
      continue
    for action in actions:
      cpu = action_cpus.get(action)
      if cpu is not None:
        (PROC / f"irq/{irq.name}/smp_affinity_list").write_text(str(cpu))
        break


def affine_irq(cpu: int, action: str) -> None:
  affine_irqs({action: cpu})


def set_gpu_power_save(enabled: bool) -> None:
  (SYS / "devices/platform/soc@0/3d00000.gpu/power/control").write_text("auto" if enabled else "on")
  if not enabled:
    set_gpu_clock()


def set_gpu_clock() -> None:
  (SYS / "class/devfreq/3d00000.gpu/governor").write_text("userspace")
  (SYS / "class/devfreq/3d00000.gpu/userspace/set_freq").write_text("812000000")


def raise_thermal_limits() -> None:
  trip_overrides = {90000: 100000, 95000: 105000, 100000: 108000, 105000: 109000}
  for zone in (SYS / "class/thermal").glob("thermal_zone*"):
    try:
      zone_type = (zone / "type").read_text().strip()
    except OSError:
      continue
    if not zone_type.startswith(("cpu", "aoss", "ddr", "video", "cpuss", "gpuss")):
      continue

    for i in range(4):
      temp_path = zone / f"trip_point_{i}_temp"
      try:
        temp = int(temp_path.read_text().strip())
        trip_type = (zone / f"trip_point_{i}_type").read_text().strip()
      except (OSError, ValueError):
        continue
      if trip_type not in ("passive", "hot"):
        continue
      if zone_type.startswith("gpuss") and i < 3:
        # The Dragon DTS orders GPU passive trips before its critical trip.
        # Select fixed limits so repeated initialization cannot raise them again.
        temp_path.write_text(str((105000, 108000, 109000)[i]))
      elif temp in trip_overrides:
        temp_path.write_text(str(trip_overrides[temp]))


def initialize() -> None:
  kmsg = DEV / "kmsg"
  kmsg.chmod(kmsg.stat().st_mode | 0o222)
  for stats in (SYS / "kernel/debug/ufshcd").glob("*/stats"):
    stats.chmod(stats.stat().st_mode | 0o444)
  # Boot resource policy keeps unrelated IRQs on CPUs 0-1. Route workload
  # interrupts by action name in one pass; mainline Dragon uses its own interrupt names.
  affine_irqs({
    "msm_vidc": 2,
    "venus": 2,
    "i2c_geni": 2,
    "988000.i2c": 2,
    "998000.i2c": 2,
    "a88000.i2c": 2,
    "spi_geni": 3,
    "a90000.spi": 3,
  })
  # Camera DMA timestamps are sampled in the IRQ on CPU 6. Its deep idle
  # states take over 1 ms to exit, exceeding the camera timing budget.
  # WFI remains available; a program can take this core offline while idle.
  (SYS / "devices/system/cpu/cpu6/power/pm_qos_resume_latency_us").write_text("100")
  set_gpu_clock()
  raise_thermal_limits()

  # pgrep can return more than one SPI worker. Apply the policy to each PID.
  workers = subprocess.run(["pgrep", "-f", "spi0"], capture_output=True, text=True, check=False)
  for pid in workers.stdout.split():
    subprocess.run(["chrt", "-f", "-p", "1", pid], check=False)
    subprocess.run(["taskset", "-pc", "3", pid], check=False)


def _write(path: Path, value: str) -> None:
  try:
    path.write_text(value)
  except OSError as error:
    print(f"vamos-hardware: {path}: {error}", file=sys.stderr)


def set_power_save(enabled: bool) -> None:
  """Offroad power save of a program. On: CPUs 4-7 offline, ondemand governor on CPUs 0-3.
  Off: all CPUs online, performance governor capped at 1.69 GHz, shallow idle on CPU 0 (DSP reply
  interrupt) and CPU 7 (models wait for the DSP), DSP and camera interrupts on their CPUs."""
  for cpu in range(4, 8):
    _write(SYS / f"devices/system/cpu/cpu{cpu}/online", "0" if enabled else "1")
  for policy in sorted((SYS / "devices/system/cpu/cpufreq").glob("policy*")):
    if enabled:
      if policy.name == "policy0":
        _write(policy / "scaling_governor", "ondemand")
    else:
      _write(policy / "scaling_governor", "performance")
      _write(policy / "scaling_max_freq", "1689600")
  # Deep idle states take 1.4-2.4 ms to exit and slow each model call. WFI exits within 100 us.
  for cpu in (0, 7):
    _write(SYS / f"devices/system/cpu/cpu{cpu}/power/pm_qos_resume_latency_us", "0" if enabled else "100")
  if not enabled:
    affine_irqs({"ipcc_0": 0, "ac4a000.cci": 6, "ac4b000.cci": 6,
                 **{f"acb3000.isp_msm_{block}{i}": 6 for block in ("csid", "vfe") for i in range(5)}})


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  commands = parser.add_subparsers(dest="command", required=True)
  commands.add_parser("initialize")
  panda = commands.add_parser("panda-reset")
  panda.add_argument("--bootloader", action="store_true", help="enter the STM32 ROM bootloader")
  gpu = commands.add_parser("gpu-power-save")
  gpu.add_argument("state", choices=("on", "off"))
  power = commands.add_parser("power-save", help="offroad power save of a program")
  power.add_argument("state", choices=("on", "off"))
  args = parser.parse_args()
  if args.command == "initialize":
    initialize()
  elif args.command == "panda-reset":
    reset_panda(args.bootloader)
  elif args.command == "power-save":
    set_power_save(args.state == "on")
  else:
    set_gpu_power_save(args.state == "on")
  return 0
