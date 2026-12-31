"""Dragon hardware policy, invoked by the workload when its power state changes."""

import argparse
import binascii
import ctypes
import fcntl
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

SYS = Path("/sys")
PROC = Path("/proc")
DEV = Path("/dev")
PANDA_RESET_LOCK = Path("/run/lock/vamos-panda-reset.lock")
PANDA_FW_DIR = Path("/usr/share/vamos/panda")
PANDA_BOOTKICK_CLEARED = Path("/run/vamos/panda-bootkick-cleared")

_SPI_IOC_RD_BITS_PER_WORD = 0x80016B03
_SPI_IOC_WR_MAX_SPEED_HZ = 0x40046B04
_SPI_IOC_MESSAGE_1 = 0x40206B00
_SPI_IOC_TRANSFER = struct.Struct("=QQIIHBBBBBB")
_SPI_SPEED_HZ = 50_000_000
_SPI_ROM_SPEED_HZ = 1_000_000
_SPI_SLAVE_READY = 0x3C
_SPI_ACK = 0xC3
_SPI_NACK = 0x5A
_SPI_POLL = 0xFF
_SPI_REQ_HEADER = struct.Struct("<BIHH")
_SPI_RESP_HEADER = struct.Struct("<BIH")
_SPI_CRC = struct.Struct("<I")
_SPI_RESP_OVERHEAD = _SPI_RESP_HEADER.size + _SPI_CRC.size
_PANDA_INFO_ENDPOINT = 0xF0
_PANDA_PID_APP = 0xCC
_PANDA_PID_BOOTSTUB = 0xEE
_PANDA_HEARTBEAT_CTRL = struct.pack("<BHHH", 0xF3, 0, 0, 0)
_PANDA_FLASH_MAGIC = b"\xde\xad\xd0\x0d"
_PANDA_FLASH_FILL = b"\xff\xde"
_PANDA_H7_IDCODE = 0x483
_PANDA_H7_BOOTSTUB_ADDR = 0x08000000
_PANDA_H7_SECTOR_SIZE = 0x20000
_PANDA_H7_MAX_APP_SECTORS = 6
_ST_SYNC = 0x5A
_ST_ACK = 0x79
_ST_NACK = 0x1F
_GNSS_PWR_EN_GPIO = 56
_GPIOHANDLE_REQUEST_OUTPUT = 0x2
_GPIO_GET_LINEHANDLE_IOCTL = 0xC16CB403


class _GpioHandleRequest(ctypes.Structure):
  _fields_ = [
    ("lineoffsets", ctypes.c_uint32 * 64),
    ("flags", ctypes.c_uint32),
    ("default_values", ctypes.c_uint8 * 64),
    ("consumer_label", ctypes.c_char * 32),
    ("lines", ctypes.c_uint32),
    ("fd", ctypes.c_int),
  ]


def disable_idle_gnss() -> None:
  """Clear boot-firmware SPI14 high state on GPIO56 (GNSS_PWR_EN) when unclaimed."""
  chips = sorted((SYS / "bus/platform/devices/f100000.pinctrl").glob("gpiochip*"))
  if not chips:
    return
  req = _GpioHandleRequest()
  req.lineoffsets[0] = _GNSS_PWR_EN_GPIO
  req.flags = _GPIOHANDLE_REQUEST_OUTPUT
  req.default_values[0] = 0
  req.consumer_label = b"vamos-hardware"
  req.lines = 1
  try:
    chip_fd = os.open(f"/dev/{chips[0].name}", os.O_RDWR)
  except OSError:
    return
  try:
    fcntl.ioctl(chip_fd, _GPIO_GET_LINEHANDLE_IOCTL, req)
    os.close(int(req.fd))
  except OSError:
    pass
  finally:
    os.close(chip_fd)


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


def _build_spi_request(endpoint: int, req_id: int, data: bytes, max_rx_len: int = 0) -> bytes:
  rx_len = max_rx_len + _SPI_RESP_OVERHEAD
  packet = _SPI_REQ_HEADER.pack(endpoint, req_id, len(data), rx_len) + data
  return packet + _SPI_CRC.pack(binascii.crc32(packet))


def _spi_xfer(fd: int, data: bytes, bits: int, speed: int = _SPI_SPEED_HZ) -> bytes:
  buf = bytearray(data)
  address = ctypes.addressof(ctypes.c_char.from_buffer(buf))
  transfer = bytearray(_SPI_IOC_TRANSFER.pack(address, address, len(buf), speed, 0, bits, 0, 0, 0, 0, 0))
  if fcntl.ioctl(fd, _SPI_IOC_MESSAGE_1, transfer) != len(buf):
    raise OSError("Short SPI transfer")
  return bytes(buf)


def _panda_spi_transfer(
  fd: int,
  bits: int,
  endpoint: int,
  data: bytes,
  *,
  max_rx_len: int = 0,
  timeout: float = 0.5,
  expect_disconnect: bool = False,
) -> bytes | None:
  req_id = int.from_bytes(os.urandom(4), "little")
  packet = _build_spi_request(endpoint, req_id, data, max_rx_len=max_rx_len)
  poll = bytes((_SPI_POLL,)) * (max_rx_len + _SPI_RESP_OVERHEAD)
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if _spi_xfer(fd, packet, bits)[0] == _SPI_SLAVE_READY:
      if expect_disconnect:
        return b""
      while time.monotonic() < deadline:
        dat = _spi_xfer(fd, poll, bits)
        if dat[0] == _SPI_SLAVE_READY:
          break
        status, resp_id, resp_len = _SPI_RESP_HEADER.unpack_from(dat)
        end = _SPI_RESP_HEADER.size + resp_len
        if status in (_SPI_ACK, _SPI_NACK) and resp_len <= max_rx_len and \
           _SPI_CRC.unpack_from(dat, end)[0] == binascii.crc32(dat[:end]):
          if resp_id == req_id:
            return dat[_SPI_RESP_HEADER.size:end] if status == _SPI_ACK else None
          break
        time.sleep(0.002)
    else:
      time.sleep(0.002)
  return None


def _open_panda_spi(speed: int = _SPI_SPEED_HZ):
  spidev = DEV / "spidev0.0"
  if not spidev.exists():
    return None
  handle = spidev.open("r+b", buffering=0)
  try:
    fd = handle.fileno()
    fcntl.ioctl(fd, _SPI_IOC_WR_MAX_SPEED_HZ, struct.pack("=I", speed))
    bits = fcntl.ioctl(fd, _SPI_IOC_RD_BITS_PER_WORD, b"\x00")[0]
    fcntl.flock(fd, fcntl.LOCK_EX)
  except BaseException:
    handle.close()
    raise
  return handle, fd, bits


def _get_panda_info(timeout: float = 0.15) -> tuple[bytes, int, int] | None:
  opened = _open_panda_spi()
  if opened is None:
    return None
  handle, fd, bits = opened
  try:
    dat = _panda_spi_transfer(fd, bits, _PANDA_INFO_ENDPOINT, b"", max_rx_len=14, timeout=timeout)
    if dat is None or len(dat) < 14:
      return None
    return dat[:12], dat[12], dat[13]
  finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    handle.close()


def _send_panda_heartbeat(timeout: float = 0.5) -> bool:
  opened = _open_panda_spi()
  if opened is None:
    return False
  handle, fd, bits = opened
  try:
    return _panda_spi_transfer(fd, bits, 0, _PANDA_HEARTBEAT_CTRL, max_rx_len=0, timeout=timeout) is not None
  finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    handle.close()


def _st_checksum(data: bytes) -> bytes:
  if len(data) == 1:
    return bytes((data[0] ^ 0xFF,))
  checksum = 0
  for byte in data:
    checksum ^= byte
  return bytes((checksum,))


def _st_get_ack(fd: int, bits: int, timeout: float = 1.0) -> None:
  data = 0x00
  deadline = time.monotonic() + timeout
  while data not in (_ST_ACK, _ST_NACK) and time.monotonic() < deadline:
    data = _spi_xfer(fd, b"\x00", bits, speed=_SPI_ROM_SPEED_HZ)[0]
  _spi_xfer(fd, bytes((_ST_ACK,)), bits, speed=_SPI_ROM_SPEED_HZ)
  if data != _ST_ACK:
    raise OSError(f"STM32 ROM bootloader ACK failed (0x{data:02x})")


def _st_rom_cmd(
  fd: int,
  bits: int,
  cmd: int,
  *,
  data: list[bytes] | None = None,
  read_bytes: int = 0,
  predata: bytes | None = None,
) -> bytes:
  last_error: OSError | None = None
  for _ in range(5):
    try:
      _spi_xfer(fd, bytes((_ST_SYNC,)), bits, speed=_SPI_ROM_SPEED_HZ)
      _spi_xfer(fd, bytes((cmd, cmd ^ 0xFF)), bits, speed=_SPI_ROM_SPEED_HZ)
      _st_get_ack(fd, bits, timeout=0.1)
      if predata is not None:
        _spi_xfer(fd, predata, bits, speed=_SPI_ROM_SPEED_HZ)
        _st_get_ack(fd, bits, timeout=1.0)
      if data is not None:
        for chunk in data:
          chk = _st_checksum(predata + chunk if predata is not None else chunk)
          _spi_xfer(fd, chunk + chk, bits, speed=_SPI_ROM_SPEED_HZ)
          _st_get_ack(fd, bits, timeout=20.0)
      if read_bytes > 0:
        ret = _spi_xfer(fd, bytes(read_bytes + 1), bits, speed=_SPI_ROM_SPEED_HZ)[1:]
        if not data:
          _st_get_ack(fd, bits, timeout=1.0)
        return ret
      return b""
    except OSError as error:
      last_error = error
  assert last_error is not None
  raise last_error


def _recover_panda_rom(bootstub_path: Path) -> bool:
  """Flash the Panda H7 bootstub via STM32H7 SPI ROM bootloader (AN4286)."""
  bootstub = bootstub_path.read_bytes()
  if not bootstub or len(bootstub) > _PANDA_H7_SECTOR_SIZE:
    return False
  reset_panda(bootloader=True)
  time.sleep(0.05)
  try:
    opened = _open_panda_spi(speed=_SPI_ROM_SPEED_HZ)
    if opened is None:
      return False
    handle, fd, bits = opened
    try:
      _spi_xfer(fd, bytes((_ST_SYNC,)), bits, speed=_SPI_ROM_SPEED_HZ)
      try:
        _st_get_ack(fd, bits, timeout=0.1)
      except OSError:
        pass
      chip_reply = _st_rom_cmd(fd, bits, 0x02, read_bytes=3)
      if len(chip_reply) != 3 or chip_reply[0] != 1:
        return False
      chip_id = (chip_reply[1] << 8) | chip_reply[2]
      if chip_id != _PANDA_H7_IDCODE:
        print(f"vamos-hardware: unexpected STM32 chip id 0x{chip_id:03x}", file=sys.stderr)
        return False
      for sector in (0, 1):
        _st_rom_cmd(fd, bits, 0x44, data=[struct.pack(">H", sector)], predata=struct.pack(">H", 0))
      padded = bootstub + b"\xff" * ((256 - len(bootstub)) % 256)
      for offset in range(0, len(padded), 256):
        block = padded[offset:offset + 256]
        _st_rom_cmd(
          fd, bits, 0x31,
          data=[struct.pack(">I", _PANDA_H7_BOOTSTUB_ADDR + offset), bytes((len(block) - 1,)) + block],
        )
    finally:
      fcntl.flock(fd, fcntl.LOCK_UN)
      handle.close()
  except OSError as error:
    print(f"vamos-hardware: panda ROM recovery failed: {error}", file=sys.stderr)
    return False
  finally:
    reset_panda(bootloader=False)
  return True


def _flash_panda_app(fw_path: Path) -> bool:
  """Flash signed Panda H7 app firmware over the Panda SPI bootstub protocol."""
  code = fw_path.read_bytes()
  if not code:
    return False
  last_sector = (len(code) // _PANDA_H7_SECTOR_SIZE) + 1
  if not 1 <= last_sector <= _PANDA_H7_MAX_APP_SECTORS:
    return False
  erased_size = last_sector * _PANDA_H7_SECTOR_SIZE
  pad = (_PANDA_FLASH_FILL * ((erased_size - len(code) + len(_PANDA_FLASH_FILL) - 1) // len(_PANDA_FLASH_FILL)))
  code = code + pad[:erased_size - len(code)]
  opened = _open_panda_spi()
  if opened is None:
    return False
  handle, fd, bits = opened
  try:
    magic = _panda_spi_transfer(fd, bits, 0, struct.pack("<BHHH", 0xB0, 0, 0, 0x0C), max_rx_len=0x0C, timeout=1.0)
    if magic is None or len(magic) < 8 or magic[4:8] != _PANDA_FLASH_MAGIC:
      return False
    if _panda_spi_transfer(fd, bits, 0, struct.pack("<BHHH", 0xB1, 0, 0, 0), timeout=1.0) is None:
      return False
    for sector in range(1, last_sector + 1):
      if _panda_spi_transfer(fd, bits, 0, struct.pack("<BHHH", 0xB2, sector, 0, 0), timeout=10.0) is None:
        return False
    for offset in range(0, len(code), 0x200):
      if _panda_spi_transfer(fd, bits, 2, code[offset:offset + 0x200], timeout=2.0) is None:
        return False
    _panda_spi_transfer(fd, bits, 0, struct.pack("<BHHH", 0xD8, 0, 0, 0), timeout=1.0, expect_disconnect=True)
    return True
  finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    handle.close()


def _mark_bootkick_cleared() -> None:
  try:
    PANDA_BOOTKICK_CLEARED.parent.mkdir(parents=True, exist_ok=True)
    PANDA_BOOTKICK_CLEARED.write_text("1\n")
  except OSError:
    pass


def wake_panda() -> bool:
  """Wake Panda audio when no stack owns it, provision blank/bootstub Pandas, and release stock bootkick."""
  try:
    info = _get_panda_info(timeout=0.15)
    if info is not None and info[2] == _PANDA_PID_APP:
      if not _send_panda_heartbeat(timeout=0.15):
        return False
      if PANDA_BOOTKICK_CLEARED.exists():
        return True
      # Stock Panda latches BOOT_BOOTKICK on its first 1 Hz tick when a harness is
      # attached, then releases it on the next tick that sees a recent heartbeat.
      time.sleep(0.55)
      _send_panda_heartbeat(timeout=0.5)
      _mark_bootkick_cleared()
      return True

    if info is None:
      reset_panda(bootloader=False)
      info = _get_panda_info(timeout=1.0)

    bootstub_fw = PANDA_FW_DIR / "bootstub.panda_h7.bin"
    app_fw = PANDA_FW_DIR / "panda_h7.bin.signed"

    if info is None and bootstub_fw.is_file() and app_fw.is_file():
      print("vamos-hardware: panda not responding on SPI; attempting STM32 ROM recovery", file=sys.stderr)
      if _recover_panda_rom(bootstub_fw):
        info = _get_panda_info(timeout=2.0)

    if info is not None and info[2] == _PANDA_PID_BOOTSTUB and app_fw.is_file():
      print("vamos-hardware: panda in bootstub; flashing bundled Panda H7 firmware", file=sys.stderr)
      if _flash_panda_app(app_fw):
        info = _get_panda_info(timeout=2.0)

    if info is None or info[2] != _PANDA_PID_APP or not _send_panda_heartbeat(timeout=1.0):
      print("vamos-hardware: panda did not respond on SPI after reset", file=sys.stderr)
      return False

    time.sleep(0.55)
    _send_panda_heartbeat(timeout=0.5)
    _mark_bootkick_cleared()
    return True
  except OSError as error:
    print(f"vamos-hardware: panda wake failed: {error}", file=sys.stderr)
    return False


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


def enable_usb_runtime_pm() -> None:
  """Let the idle external USB-C controller and PHYs runtime-suspend when unplugged."""
  autosuspend = SYS / "devices/platform/soc@0/a600000.usb/power/autosuspend_delay_ms"
  if autosuspend.exists():
    _write(autosuspend, "1000")
  for device in ("a600000.usb", "88e3000.phy", "88e8000.phy"):
    control = SYS / f"devices/platform/soc@0/{device}/power/control"
    if control.exists():
      _write(control, "auto")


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
  disable_idle_gnss()
  enable_usb_runtime_pm()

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


def set_power_save(enabled: bool, *, full: bool = False) -> None:
  """Offroad power save of a program. On: CPUs 4-7 offline, ondemand governor on CPUs 0-3.
  Off: all CPUs online, performance governor capped at 1.69 GHz, shallow idle on CPU 0 (DSP reply
  interrupt) and CPU 7 (models wait for the DSP), DSP and camera interrupts on their CPUs.
  Full: all CPUs online at hardware max frequency for offroad builds."""
  for cpu in range(4, 8):
    _write(SYS / f"devices/system/cpu/cpu{cpu}/online", "0" if enabled else "1")
  for policy in sorted((SYS / "devices/system/cpu/cpufreq").glob("policy*")):
    if enabled:
      if policy.name == "policy0":
        _write(policy / "scaling_governor", "ondemand")
        _write(policy / "scaling_max_freq", "1689600")
    else:
      _write(policy / "scaling_governor", "performance")
      max_freq = "1689600"
      if full:
        hw_max = policy / "cpuinfo_max_freq"
        if hw_max.exists():
          try:
            max_freq = hw_max.read_text().strip()
          except OSError:
            pass
      _write(policy / "scaling_max_freq", max_freq)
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
  commands.add_parser("panda-wake", help="wake Panda audio and clear bootkick when no stack runs")
  gpu = commands.add_parser("gpu-power-save")
  gpu.add_argument("state", choices=("on", "off"))
  power = commands.add_parser("power-save", help="offroad power save of a program")
  power.add_argument("state", choices=("on", "off", "full"))
  args = parser.parse_args()
  if args.command == "initialize":
    initialize()
  elif args.command == "panda-reset":
    reset_panda(args.bootloader)
  elif args.command == "panda-wake":
    wake_panda()
  elif args.command == "power-save":
    set_power_save(args.state == "on", full=args.state == "full")
  else:
    set_gpu_power_save(args.state == "on")
  return 0
