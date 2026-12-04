"""Scan decisions of vamos-wifi-scan."""
import importlib.machinery
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / 'userspace/root/usr/bin/vamos-wifi-scan'
spec = importlib.util.spec_from_loader('wifi_scan', importlib.machinery.SourceFileLoader('wifi_scan', str(SOURCE)))
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


class ProfileTest(unittest.TestCase):
  def profiles(self, *texts):
    directory = TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    for i, text in enumerate(texts):
      (Path(directory.name) / f'{i}.nmconnection').write_text(text)
    return scan.saved_wifi_profile(Path(directory.name))

  def test_station_profile_counts(self):
    self.assertTrue(self.profiles('[connection]\nid=phone\ntype=wifi\n[wifi]\nmode=infrastructure\n'))

  def test_other_profiles_do_not_count(self):
    self.assertFalse(self.profiles('[connection]\ntype=ethernet\n'))
    self.assertFalse(self.profiles('[connection]\ntype=wifi\nautoconnect=false\n'))
    self.assertFalse(self.profiles('[connection]\ntype=wifi\n[wifi]\nmode=ap\n'))
    self.assertFalse(scan.saved_wifi_profile(Path('/nonexistent')))


class StepTest(unittest.TestCase):
  def supplicant(self, state, scanning=(False,)):
    supplicant = Mock()
    states = iter(scanning)
    supplicant.get.side_effect = lambda name: state if name == 'State' else next(states)
    return supplicant

  def test_scans_back_to_back_while_disconnected(self):
    for state in ('disconnected', 'inactive'):
      supplicant = self.supplicant(state, scanning=(True, False))
      with patch.object(scan.time, 'sleep'):
        self.assertEqual(scan.step(supplicant, profile=True, hotspot=False), scan.SCAN_GAP)
      supplicant.scan.assert_called_once()

  def test_leaves_connections_and_hotspots_alone(self):
    for state in ('associating', '4way_handshake', 'completed', 'scanning', 'interface_disabled'):
      supplicant = self.supplicant(state)
      self.assertEqual(scan.step(supplicant, profile=True, hotspot=False), scan.IDLE)
      supplicant.scan.assert_not_called()
    for profile, hotspot in ((False, False), (True, True)):
      supplicant = self.supplicant('disconnected')
      self.assertEqual(scan.step(supplicant, profile=profile, hotspot=hotspot), scan.IDLE)
      supplicant.scan.assert_not_called()

  def test_rejected_scan_waits_and_finds_the_interface_again(self):
    supplicant = self.supplicant('disconnected')
    supplicant.path = '/fi/w1/wpa_supplicant1/Interfaces/1'
    supplicant.scan.side_effect = RuntimeError('fi.w1.wpa_supplicant1.Interface.ScanError')
    self.assertEqual(scan.step(supplicant, profile=True, hotspot=False), scan.IDLE)
    self.assertIsNone(supplicant.path)

  def test_channels_exclude_radar_channels(self):
    self.assertTrue(all(f <= 2472 or 5180 <= f <= 5240 or 5745 <= f <= 5825 for f in scan.CHANNELS))
    self.assertIn(2437, scan.CHANNELS)
    self.assertIn(5180, scan.CHANNELS)
    self.assertIn(5745, scan.CHANNELS)


if __name__ == '__main__':
  unittest.main()
