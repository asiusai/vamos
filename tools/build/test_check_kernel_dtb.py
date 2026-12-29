from pathlib import Path
import subprocess
import tempfile
import unittest

from tools.build.check_kernel_dtb import check_gnss_uart, check_reservations


class FirmwareReservationsTest(unittest.TestCase):
  def compile(self, reservation: str) -> Path:
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    path = Path(temporary.name) / "board.dtb"
    source = f"""/dts-v1/;
{reservation}
/ {{
  #address-cells = <2>;
  #size-cells = <2>;
  reserved-memory {{
    #address-cells = <2>;
    #size-cells = <2>;
    ranges;
    adsp@8b800000 {{ reg = <0 0x8b800000 0 0x2800000>; no-map; }};
  }};
}};
"""
    subprocess.run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(path)], input=source, text=True, check=True)
    return path

  def test_named_region_without_duplicate_reservation(self):
    check_reservations(self.compile(""))

  def test_firmware_gap_can_end_at_dsp_region(self):
    check_reservations(self.compile("/memreserve/ 0x84300000 0x7500000;"))

  def test_old_blanket_reservation_rejects_dsp_probe(self):
    with self.assertRaisesRegex(ValueError, "adsp@8b800000 overlaps"):
      check_reservations(self.compile("/memreserve/ 0x84300000 0x1bd00000;"))


class GnssUartTest(unittest.TestCase):
  def compile(self, uart_pinctrl: str, spi_status: str = "disabled") -> Path:
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    path = Path(temporary.name) / "board.dtb"
    source = f"""/dts-v1/;
/ {{
  aliases {{
    serial1 = "/soc@0/geniqup@ac0000/serial@a98000";
  }};
  soc@0 {{
    pinctrl@f100000 {{
      tx: tx {{}};
      rx: rx {{}};
      cts: cts {{}};
      stx: stx {{}};
      srx: srx {{}};
    }};
    geniqup@ac0000 {{
      spi@a98000 {{ status = "{spi_status}"; }};
      serial@a98000 {{
        status = "okay";
        {uart_pinctrl}
      }};
    }};
  }};
}};
"""
    subprocess.run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(path)], input=source, text=True, check=True)
    return path

  def test_two_wire_uart14_with_sleep_state_passes(self):
    check_gnss_uart(self.compile('pinctrl-names = "default", "sleep"; pinctrl-0 = <&tx>, <&rx>; pinctrl-1 = <&stx>, <&srx>;'))

  def test_four_wire_uart14_is_rejected(self):
    with self.assertRaisesRegex(ValueError, "2-wire"):
      check_gnss_uart(self.compile('pinctrl-names = "default", "sleep"; pinctrl-0 = <&cts>, <&tx>, <&rx>; pinctrl-1 = <&stx>, <&srx>;'))

  def test_enabled_spi14_is_rejected(self):
    with self.assertRaisesRegex(ValueError, "misconfigured"):
      check_gnss_uart(self.compile('pinctrl-names = "default", "sleep"; pinctrl-0 = <&tx>, <&rx>; pinctrl-1 = <&stx>, <&srx>;', spi_status="okay"))


if __name__ == "__main__":
  unittest.main()
