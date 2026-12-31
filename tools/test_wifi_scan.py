"""Scan decisions of vamos-wifi-scan."""
import importlib.machinery
import json
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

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
  def scanner(self, state='disconnected', known=None, phone=False):
    directory = TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    path = Path(directory.name) / 'known.json'
    if known is not None:
      path.write_text(json.dumps(known))
    supplicant = Mock()
    self.state = state
    supplicant.get.side_effect = lambda name: {'State': self.state, 'CurrentBSS': '/bss/1', 'Scanning': False}[name]
    supplicant.frequency.return_value = 2437
    self.link = '1' if state == 'completed' else '0'
    return scan.Scanner(supplicant, path, now=0.0, link=lambda: self.link, phone=lambda: int(phone)), supplicant, path

  def scans(self, scanner, supplicant, times, profile=True, hotspot=False):
    """Scans made at these times: 'known', 'full', or None."""
    out = []
    for now in times:
      supplicant.scan.reset_mock()
      scanner.step(profile, hotspot, now)
      out.append(None if not supplicant.scan.called else 'full' if supplicant.scan.call_args.args[0] is scan.CHANNELS else 'known')
    return out

  def test_boot_scans_known_channels_first_then_alternates(self):
    scanner, supplicant, _ = self.scanner(known=[5745, 2437, 5260])  # radar channel dropped
    # At boot, scan the most recent known channel first, then remaining known channels, then full.
    # Afterward: known channels every 2 s, everything every 8 s.
    called = []
    for now in [0, 0.1, 0.5, 1, 2, 3, 4, 5, 6, 8.5, 9]:
      supplicant.scan.reset_mock()
      scanner.step(True, False, now)
      called.append(None if not supplicant.scan.called else supplicant.scan.call_args.args[0])
    self.assertEqual(called, [[5745], [2437], scan.CHANNELS, None, None, [5745, 2437], None, [5745, 2437], None, scan.CHANNELS, None])
    self.assertEqual(scanner.known, [5745, 2437])

  def test_fresh_interface_scans_without_state_or_flush_roundtrips(self):
    scanner, supplicant, _ = self.scanner(known=[2462, 5805])
    self.assertEqual(scanner.step(True, False, 0, fresh_interface=True), 0.0)
    supplicant.flush.assert_not_called()
    supplicant.scan.assert_called_once_with([2462])

  def test_stale_networks_are_dropped_before_each_scan(self):
    scanner, supplicant, _ = self.scanner(known=[2462])
    self.scans(scanner, supplicant, [0, 0.5])
    self.assertEqual([c.args for c in supplicant.flush.call_args_list], [(scan.STALE,), (scan.STALE,)])

  def test_without_known_channels_fast_mode_scans_everything_every_8_s(self):
    scanner, supplicant, _ = self.scanner()
    self.assertEqual(self.scans(scanner, supplicant, [0, 4, 7.9, 8]), ['full', None, None, 'full'])

  def test_after_two_minutes_only_known_channels_every_10_s(self):
    scanner, supplicant, _ = self.scanner(known=[2462])
    times = [scan.ATTENTION + t for t in (0, 1, 5, 9, 10, 15, 20)]
    self.assertEqual(self.scans(scanner, supplicant, times), ['known', None, None, None, 'known', None, 'known'])
    scanner, supplicant, _ = self.scanner()  # nothing known: NetworkManager's own scans only
    self.assertEqual(self.scans(scanner, supplicant, [scan.ATTENTION + t for t in (0, 10, 30)]), [None, None, None])

  def test_a_connected_phone_keeps_fast_mode(self):
    scanner, supplicant, _ = self.scanner(known=[2462], phone=True)
    times = [scan.ATTENTION + t for t in (0, 1, 3)]
    self.assertEqual(self.scans(scanner, supplicant, times), ['known', 'full', 'known'])

  def test_losing_the_network_restarts_fast_mode_and_remembers_its_channel(self):
    scanner, supplicant, path = self.scanner(state='completed', known=[5180])
    later = scan.ATTENTION + 100
    for now in (later, later + 2, later + 4):
      self.assertEqual(scanner.step(True, False, now), scan.CONNECTED_CHECK)
    supplicant.frequency.assert_called_once_with('/bss/1')
    self.assertEqual(json.loads(path.read_text()), [2437, 5180])
    self.state, self.link = 'disconnected', '0'
    self.assertEqual(self.scans(scanner, supplicant, [later + 6, later + 7]), ['known', 'full'])

  def test_no_dbus_while_connected_and_close_wait_only_at_boot(self):
    scanner, supplicant, _ = self.scanner(state='completed')
    scanner.step(True, False, 0)
    calls = supplicant.get.call_count
    for now in (2, 4, 6):
      scanner.step(True, False, now)
    self.assertEqual(supplicant.get.call_count, calls)
    self.link = None
    self.assertEqual(scanner.step(True, False, 1), scan.WAIT_INTERFACE)
    self.assertEqual(scanner.step(True, False, scan.BOOT_WAIT + 1), scan.CHECK)

  def test_leaves_connections_and_hotspots_alone(self):
    for state in ('associating', '4way_handshake', 'scanning', 'interface_disabled'):
      scanner, supplicant, _ = self.scanner(state)
      self.link = '0'
      self.assertEqual(self.scans(scanner, supplicant, [0, 5]), [None, None])
    for profile, hotspot in ((False, False), (True, True)):
      scanner, supplicant, _ = self.scanner()
      self.assertEqual(self.scans(scanner, supplicant, [0, 5], profile, hotspot), [None, None])

  def test_errors_wait_closely_for_the_interface_and_retry_rejected_scans(self):
    scanner, supplicant, _ = self.scanner()
    supplicant.get.side_effect = RuntimeError('wpa_supplicant knows nothing about this interface.')
    self.assertEqual(scanner.step(True, False, 0), scan.WAIT_INTERFACE)
    self.assertEqual(scanner.step(True, False, scan.BOOT_WAIT + 1), scan.CHECK)  # never a busy loop
    supplicant.get.side_effect = lambda name: {'State': 'disconnected', 'Scanning': False}[name]
    supplicant.path = '/fi/w1/wpa_supplicant1/Interfaces/1'
    supplicant.scan.side_effect = RuntimeError('fi.w1.wpa_supplicant1.Interface.ScanError')
    self.assertEqual(scanner.step(True, False, 0), scan.RETRY)
    self.assertIsNone(supplicant.path)

  def test_channels_exclude_radar_channels(self):
    self.assertTrue(all(f <= 2472 or 5180 <= f <= 5240 or 5745 <= f <= 5825 for f in scan.CHANNELS))
    self.assertIn(2437, scan.CHANNELS)
    self.assertIn(5180, scan.CHANNELS)
    self.assertIn(5745, scan.CHANNELS)

  def test_wait_scan_done_ignores_other_interfaces_and_returns_on_match(self):
    from queue import Queue
    import sys
    from types import SimpleNamespace
    from unittest.mock import patch

    fake_jeepney = SimpleNamespace(HeaderFields=SimpleNamespace(path='path'))
    sup = object.__new__(scan.Supplicant)
    sup.path = '/fi/w1/wpa_supplicant1/Interfaces/1'
    sup._scan_queue = Queue()
    sup.get = Mock(return_value=True)
    other = Mock()
    other.header.fields = {fake_jeepney.HeaderFields.path: '/fi/w1/wpa_supplicant1/Interfaces/2'}
    match = Mock()
    match.header.fields = {fake_jeepney.HeaderFields.path: sup.path}
    sup.bus = Mock()
    sup.bus.recv_until_filtered.side_effect = [other, match]
    with patch.dict(sys.modules, {'jeepney': fake_jeepney}):
      sup.wait_scan_done(1.0)
    self.assertEqual(sup.bus.recv_until_filtered.call_count, 2)


if __name__ == '__main__':
  unittest.main()
