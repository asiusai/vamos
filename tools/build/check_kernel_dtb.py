#!/usr/bin/env python3
"""Validate firmware reservations and the Dragon UFS link policy."""

from pathlib import Path
import struct
import subprocess
import sys


def check_reservations(path: Path) -> None:
  def get(node: str, prop: str) -> list[int]:
    result = subprocess.check_output(["fdtget", "-t", "x", str(path), node, prop], text=True)
    return [int(value, 16) for value in result.split()]

  def cells(values: list[int]) -> int:
    result = 0
    for value in values:
      result = result << 32 | value
    return result

  blob = path.read_bytes()
  magic, size, _, _, offset = struct.unpack_from(">5I", blob)
  if magic != 0xD00DFEED or size > len(blob):
    raise ValueError("invalid DTB header")
  reservations = []
  while True:
    start, length = struct.unpack_from(">QQ", blob, offset)
    offset += 16
    if not length:
      break
    reservations.append((start, start + length))

  address_cells = get("/reserved-memory", "#address-cells")[0]
  size_cells = get("/reserved-memory", "#size-cells")[0]
  children = subprocess.check_output(["fdtget", "-l", str(path), "/reserved-memory"], text=True)
  for child in children.splitlines():
    node = f"/reserved-memory/{child}"
    properties = subprocess.check_output(["fdtget", "-p", str(path), node], text=True).splitlines()
    if "no-map" not in properties or "reg" not in properties:
      continue
    reg = get(node, "reg")
    width = address_cells + size_cells
    if len(reg) % width:
      raise ValueError(f"invalid reg property: {node}")
    for offset in range(0, len(reg), width):
      start = cells(reg[offset:offset + address_cells])
      end = start + cells(reg[offset + address_cells:offset + width])
      for low, high in reservations:
        if start < high and low < end:
          raise ValueError(f"{node} overlaps /memreserve/ {low:#x}-{high:#x}; reserve firmware gaps separately")


def check_ufs_link(path: Path) -> None:
  node = "/soc@0/ufshc@1d84000"
  rate = subprocess.check_output(["fdtget", "-t", "s", str(path), node, "limit-gear-rate"], text=True).strip()
  lanes = subprocess.check_output(["fdtget", "-t", "u", str(path), node, "lanes-per-direction"], text=True).strip()
  if rate != "rate-a" or lanes != "2":
    raise ValueError(f"Dragon UFS requires Rate A with two lanes; found rate={rate!r}, lanes={lanes!r}")


def check_gnss_uart(path: Path) -> None:
  uart = "/soc@0/geniqup@ac0000/serial@a98000"
  spi = "/soc@0/geniqup@ac0000/spi@a98000"
  alias = subprocess.check_output(["fdtget", "-t", "s", str(path), "/aliases", "serial1"], text=True).strip()
  uart_status = subprocess.check_output(["fdtget", "-t", "s", str(path), uart, "status"], text=True).strip()
  spi_status = subprocess.check_output(["fdtget", "-t", "s", str(path), spi, "status"], text=True).strip()
  pinctrl_names = subprocess.check_output(["fdtget", "-t", "s", str(path), uart, "pinctrl-names"], text=True).split()
  pinctrl_0 = subprocess.check_output(["fdtget", "-t", "u", str(path), uart, "pinctrl-0"], text=True).split()
  pinctrl_1 = subprocess.check_output(["fdtget", "-t", "u", str(path), uart, "pinctrl-1"], text=True).split()
  if alias != uart or uart_status != "okay" or spi_status != "disabled":
    raise ValueError(f"Dragon GNSS UART14 misconfigured: alias={alias!r}, uart={uart_status!r}, spi={spi_status!r}")
  if pinctrl_names != ["default", "sleep"] or len(pinctrl_0) != 2 or len(pinctrl_1) != 2:
    raise ValueError(f"Dragon GNSS UART14 requires 2-wire default/sleep pinctrl; found names={pinctrl_names!r}, p0={len(pinctrl_0)}, p1={len(pinctrl_1)}")


if __name__ == "__main__":
  path = Path(sys.argv[1])
  check_reservations(path)
  check_ufs_link(path)
  check_gnss_uart(path)
