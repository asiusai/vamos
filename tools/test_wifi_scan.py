"""Scan decisions of vamos-wifi-scan."""
import importlib.machinery
import json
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
  def scanner(self, state, scanning=(False,), known=None):
    directory = TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    path = Path(directory.name) / 'known.json'
    if known is not None:
      path.write_text(json.dumps(known))
    supplicant = Mock()
    states = iter(scanning)
    supplicant.get.side_effect = lambda name: {'State': state, 'CurrentBSS': '/bss/1'}.get(name) or next(states, False)
    supplicant.frequency.return_value = 2437
    return scan.Scanner(supplicant, path), supplicant, path

  def test_scans_back_to_back_while_disconnected(self):
    for state in ('disconnected', 'inactive'):
      scanner, supplicant, _ = self.scanner(state, scanning=(True, False))
      with patch.object(scan.time, 'sleep'):
        self.assertEqual(scanner.step(profile=True, hotspot=False), scan.SCAN_GAP)
      supplicant.scan.assert_called_once_with(scan.CHANNELS)

  def test_known_channels_alternate_with_full_scans(self):
    scanner, supplicant, _ = self.scanner('disconnected', known=[5745, 2437, 5260])  # radar channel dropped
    with patch.object(scan.time, 'sleep'):
      for _ in range(4):
        scanner.step(profile=True, hotspot=False)
    self.assertEqual([c.args[0] for c in supplicant.scan.call_args_list], [[5745, 2437], scan.CHANNELS, [5745, 2437], scan.CHANNELS])

  def test_joined_channel_is_remembered_once(self):
    scanner, supplicant, path = self.scanner('completed', known=[5180])
    for _ in range(3):
      self.assertEqual(scanner.step(profile=True, hotspot=False), scan.IDLE)
    supplicant.frequency.assert_called_once_with('/bss/1')
    self.assertEqual(json.loads(path.read_text()), [2437, 5180])
    supplicant.scan.assert_not_called()

  def test_waits_closely_for_the_interface_at_boot(self):
    scanner, supplicant, _ = self.scanner('disconnected')
    supplicant.get.side_effect = RuntimeError('wpa_supplicant knows nothing about this interface.')
    self.assertEqual(scanner.step(profile=True, hotspot=False), scan.WAIT_INTERFACE)

  def test_leaves_connections_and_hotspots_alone(self):
    for state in ('associating', '4way_handshake', 'scanning', 'interface_disabled'):
      scanner, supplicant, _ = self.scanner(state)
      self.assertEqual(scanner.step(profile=True, hotspot=False), scan.IDLE)
      supplicant.scan.assert_not_called()
    for profile, hotspot in ((False, False), (True, True)):
      scanner, supplicant, _ = self.scanner('disconnected')
      self.assertEqual(scanner.step(profile=profile, hotspot=hotspot), scan.IDLE)
      supplicant.scan.assert_not_called()

  def test_rejected_scan_retries_soon_and_finds_the_interface_again(self):
    scanner, supplicant, _ = self.scanner('disconnected')
    supplicant.path = '/fi/w1/wpa_supplicant1/Interfaces/1'
    supplicant.scan.side_effect = RuntimeError('fi.w1.wpa_supplicant1.Interface.ScanError')
    self.assertEqual(scanner.step(profile=True, hotspot=False), scan.RETRY)
    self.assertIsNone(supplicant.path)

  def test_channels_exclude_radar_channels(self):
    self.assertTrue(all(f <= 2472 or 5180 <= f <= 5240 or 5745 <= f <= 5825 for f in scan.CHANNELS))
    self.assertIn(2437, scan.CHANNELS)
    self.assertIn(5180, scan.CHANNELS)
    self.assertIn(5745, scan.CHANNELS)


if __name__ == '__main__':
  unittest.main()
