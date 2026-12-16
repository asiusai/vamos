#!/usr/bin/env python3
import unittest
from unittest.mock import AsyncMock, patch

import dragon_health


class TestServiceHealth(unittest.TestCase):
    @patch.object(dragon_health, "run")
    def test_all_services_running(self, run):
        run.return_value = (0, "run: /var/service/stack: (pid 1) 5s", "")
        self.assertTrue(dragon_health.check_services())
        self.assertEqual(run.call_count, len(dragon_health.SERVICES))

    @patch.object(dragon_health, "run")
    def test_stopped_service_fails(self, run):
        run.return_value = (0, "down: /var/service/stack: 5s", "")
        self.assertFalse(dragon_health.check_services())


class TestBluetoothHealth(unittest.TestCase):
    @patch.object(dragon_health, "bluez_adapter_state", new_callable=AsyncMock, return_value=(True, True))
    @patch.object(dragon_health, "run", return_value=(-1, "", ""))
    def test_bluez_adapter_without_cli_tools(self, run, bluez_adapter_state):
        self.assertTrue(dragon_health.check_bluetooth())
        bluez_adapter_state.assert_awaited_once()
        self.assertEqual(run.call_count, 2)

    @patch.object(dragon_health, "bluez_adapter_state", new_callable=AsyncMock, return_value=(False, False))
    @patch.object(dragon_health, "run", return_value=(-1, "", ""))
    def test_missing_controller_fails(self, run, bluez_adapter_state):
        self.assertFalse(dragon_health.check_bluetooth())
        bluez_adapter_state.assert_awaited_once()
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
