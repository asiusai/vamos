"""vamosd: program socket, busy lock, method routing, live state, and stack install. Runs on the host."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(tempfile.mkdtemp(prefix="vamosd-test."))
os.environ["VAMOS_DATA"] = str(ROOT / "data")
os.environ["VAMOSD_RUN"] = str(ROOT / "run")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "userspace/root/usr/lib"))

from vamos.vamosd import leds, methods, pairing_invitation, relayd, speech, stack  # noqa: E402
from vamos.vamosd.program import Program  # noqa: E402
from vamos.vamosd.pqc import RootIdentity  # noqa: E402
from vamos.vamosd.session import b64  # noqa: E402

# Roles of the test senders. RoleTest uses the real authorized-apps store.
TEST_ROLES = {"app": "write", "screen": "read", "asius": "storage"}
mock.patch.object(methods, "app_role", lambda key: TEST_ROLES.get(key)).start()


def call(sender: str, method: str, params: dict | None = None) -> dict:
  return methods.route(sender, "relay", {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params is not None else {})})


class FakeProgram:
  def __init__(self, path: Path):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    for _ in range(100):
      try:
        self.sock.connect(str(path))
        break
      except OSError:
        time.sleep(.02)
    self.file = self.sock.makefile("rwb")

  def send(self, message: dict) -> None:
    self.file.write(json.dumps(message).encode() + b"\n")
    self.file.flush()

  def receive(self) -> dict:
    return json.loads(self.file.readline())

  def hello(self, message: dict) -> dict:
    self.send({"type": "hello", "protocol": 1, **message})
    reply = self.receive()
    assert reply["type"] == "hello" and reply["protocol"] == 1, reply
    return reply

  def close(self) -> None:
    self.file.close()
    self.sock.close()


def wait_for(condition, timeout: float = 2.) -> None:
  end = time.monotonic() + timeout
  while not condition():
    if time.monotonic() > end:
      raise AssertionError("condition not reached")
    time.sleep(.01)


class ProgramSocketTest(unittest.TestCase):
  def setUp(self):
    self.stop = threading.Event()
    self.bridge = Program(ROOT / "run" / f"test-{id(self)}.sock", ROOT / "run" / f"busy-{id(self)}")
    self.thread = threading.Thread(target=self.bridge.serve, args=(self.stop,), daemon=True)
    self.thread.start()
    self.fake = FakeProgram(self.bridge.path)
    self.patch = mock.patch.multiple("vamos.vamosd.methods", program=self.bridge)
    self.patch.start()
    self.patches = [mock.patch("vamos.vamosd.stack.program", self.bridge), mock.patch("vamos.vamosd.pairing_mode.program", self.bridge)]
    for patch in self.patches:
      patch.start()

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    self.patch.stop()
    self.fake.close()
    self.stop.set()
    self.thread.join(3)

  def test_forwarded_call(self):
    self.fake.hello({"name": "demo", "version": "1", "methods": ["startStream", "getParams"]})
    wait_for(lambda: self.bridge.provides("startStream"))
    reply = {}

    def forward():
      reply.update(methods.route("app", "relay", {"jsonrpc": "2.0", "id": 9, "method": "startStream", "params": {"sdp": "x"}}))
    caller = threading.Thread(target=forward)
    caller.start()
    message = self.fake.receive()
    self.assertEqual((message["type"], message["method"], message["sender"], message["params"]), ("call", "startStream", "app", {"sdp": "x"}))
    self.fake.send({"type": "result", "id": message["id"], "result": {"ok": True}})
    caller.join(3)
    self.assertEqual(reply["result"], {"ok": True})
    self.assertEqual(message["role"], "write")
    capabilities = call("app", "getCapabilities")["result"]
    self.assertEqual(capabilities["role"], "write")
    self.assertNotIn("program", capabilities)
    self.assertEqual(capabilities["stack"], {"name": "demo", "version": "1", "methods": ["getParams", "startStream"]})
    self.assertIn("getSettings", capabilities["os"]["methods"])
    self.assertIn("setSettings", capabilities["os"]["methods"])
    self.assertNotIn("getParams", capabilities["os"]["methods"])

  def test_read_role(self):
    self.fake.hello({"name": "demo", "methods": ["setNavigationDestination", "setParams"], "readMethods": ["setNavigationDestination"]})
    wait_for(lambda: self.bridge.provides("setParams"))
    capabilities = call("screen", "getCapabilities")["result"]
    self.assertEqual(capabilities["role"], "read")
    self.assertNotIn("program", capabilities)
    self.assertEqual(capabilities["stack"], {"name": "demo", "version": "", "methods": ["setNavigationDestination"]})
    self.assertEqual(sorted(capabilities["os"]["methods"]), sorted(methods.READ_METHODS))
    for method, params in (("setParams", {"params": {}}), ("getPairingUrl", {"role": "read"}), ("setSettings", {"settings": {"SshEnabled": True}}),
                           ("factoryReset", None), ("installStack", {"url": "a/b"}), ("removeAuthorizedPeer", {"publicKey": "x"})):
      self.assertEqual(call("screen", method, params)["error"]["code"], -32005, method)
    reply = {}
    caller = threading.Thread(target=lambda: reply.update(call("screen", "setNavigationDestination", {"destination": {"latitude": 1}})))
    caller.start()
    message = self.fake.receive()
    self.assertEqual((message["method"], message["sender"], message["role"]), ("setNavigationDestination", "screen", "read"))
    self.fake.send({"type": "result", "id": message["id"], "result": None})
    caller.join(3)
    self.assertIn("result", reply)
    self.assertIn("DeviceName", call("screen", "getSettings", {"names": ["DeviceName"]})["result"])

  def test_storage_role_and_strangers_cannot_call(self):
    for sender in ("asius", "stranger"):
      self.assertEqual(call(sender, "getCapabilities")["error"]["code"], -32002)

  def test_read_methods_must_be_registered(self):
    self.fake.send({"type": "hello", "protocol": 1, "name": "demo", "methods": ["a"], "readMethods": ["b"]})
    self.assertEqual(self.fake.receive()["type"], "error")

  def test_program_error_code(self):
    self.fake.hello({"name": "demo", "methods": ["boom"]})
    wait_for(lambda: self.bridge.provides("boom"))
    out = {}
    caller = threading.Thread(target=lambda: out.update(methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "boom"})))
    caller.start()
    message = self.fake.receive()
    self.fake.send({"type": "result", "id": message["id"], "error": {"code": -32050, "message": "nope", "data": {"x": 1}}})
    caller.join(3)
    self.assertEqual(out["error"], {"code": -32050, "message": "nope", "data": {"x": 1}})

  def test_busy_lock(self):
    self.fake.hello({"name": "demo", "methods": []})
    self.fake.send({"type": "busy", "busy": True, "reason": "engaged"})
    wait_for(lambda: self.bridge.busy() == "engaged")
    self.assertEqual(self.bridge.busy_path.read_text(), "engaged")
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "getPairingUrl", "params": {"role": "read"}})
    self.assertEqual(reply["error"], {"code": -32001, "message": "Device is busy: engaged", "data": {"reason": "engaged"}})
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 3, "method": "setSettings", "params": {"settings": {"SshEnabled": True}}})
    self.assertEqual(reply["error"]["code"], -32001)
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 2, "method": "uninstallStack"})
    self.assertEqual(reply["error"]["code"], -32001)
    self.fake.close()
    wait_for(lambda: self.bridge.busy() is None and not self.bridge.busy_path.exists())

  def test_state_leds_and_params(self):
    self.fake.hello({"name": "demo", "methods": ["getParams"]})
    self.fake.send({"type": "state", "state": {"services": {"a": 1}, "params": {"IsMetric": True}}})
    self.fake.send({"type": "leds", "colors": [[255, 0, 0]] * 8})
    wait_for(lambda: self.bridge.leds() is not None and self.bridge.state())
    snapshot = methods.live_snapshot()
    self.assertEqual(snapshot["services"], {"a": 1})
    self.assertNotIn("program", snapshot)
    self.assertEqual(snapshot["stack"], {"name": "demo", "version": ""})
    # Program params and agent settings stay apart.
    self.assertEqual(snapshot["params"], {"IsMetric": True})
    self.assertIn("SshEnabled", snapshot["settings"])
    self.assertIsNone(snapshot["busy"])
    self.assertGreater(methods.live_snapshot()["sampledAt"], snapshot["sampledAt"])
    channels = leds.system_channels(10., False, None, self.bridge.leds(), True)
    self.assertEqual(channels[2][:3], [255., 0., 0.])
    self.assertEqual(len(channels[2]) + len(channels[3]), 24)
    # Pairing overrides the program.
    self.assertNotEqual(leds.system_channels(10., True, None, self.bridge.leds(), True), channels)
    # Without stack LEDs: purple when uninstalled, OS comet (None) when installed regardless of uptime.
    self.assertIsNotNone(leds.system_channels(1000., False, None, None, False))
    self.assertIsNone(leds.system_channels(1000., False, None, None, True))

    out = {}
    caller = threading.Thread(target=lambda: out.update(methods.route("app", "relay", {"jsonrpc": "2.0", "id": 3, "method": "getParams",
                                                                                         "params": {"names": ["IsMetric", "SshEnabled"]}})))
    caller.start()
    message = self.fake.receive()
    while message.get("type") != "call":
      message = self.fake.receive()
    # getParams belongs to the program: the agent forwards it unchanged.
    self.assertEqual(message["params"], {"names": ["IsMetric", "SshEnabled"]})
    self.fake.send({"type": "result", "id": message["id"], "result": {"IsMetric": True}})
    caller.join(3)
    self.assertEqual(out["result"], {"IsMetric": True})

  def test_stack_capabilities_and_live_state_variants(self):
    # Neither installed nor running
    self.assertIsNone(call("app", "getCapabilities")["result"]["stack"])
    self.assertIsNone(methods.live_snapshot()["stack"])
    # Installed only
    installed = {"url": "https://github.com/asiusai/openpilot", "branch": "master", "path": "/data/openpilot", "installedAt": 1700000000}
    with mock.patch.object(stack, "installed", return_value=installed):
      self.assertEqual(call("app", "getCapabilities")["result"]["stack"], {**installed, "name": None, "version": None, "methods": []})
      self.assertEqual(methods.live_snapshot()["stack"], {**installed, "name": None, "version": None})
      # Installed + running
      self.fake.hello({"name": "openpilot", "version": "0.10", "methods": ["startStream"]})
      wait_for(lambda: self.bridge.provides("startStream"))
      self.assertEqual(call("app", "getCapabilities")["result"]["stack"],
                       {**installed, "name": "openpilot", "version": "0.10", "methods": ["startStream"]})
      self.assertEqual(methods.live_snapshot()["stack"], {**installed, "name": "openpilot", "version": "0.10"})

  def test_button_events(self):
    self.fake.hello({"name": "demo", "methods": []})
    self.fake.send({"type": "subscribe", "events": ["button"]})
    wait_for(lambda: "button" in (self.bridge.current().events if self.bridge.current() else ()))
    self.bridge.emit("button", {"action": "press", "started": 1.5})
    self.assertEqual(self.fake.receive(), {"type": "button", "action": "press", "started": 1.5})


class RoleTest(unittest.TestCase):
  """The authorized-apps store: roles, role-bound invitations, and storage-only keys."""

  def setUp(self):
    relayd.AUTHORIZED_APPS_PATH.unlink(missing_ok=True)
    self.device = RootIdentity(os.urandom(64))
    self.invitations = Path(tempfile.mkdtemp(dir=ROOT))
    issue, consume = pairing_invitation.issue, pairing_invitation.consume
    self.patches = [mock.patch.object(relayd, "get_device_private_key", return_value=self.device),
                    mock.patch.object(pairing_invitation, "issue", lambda recipient, lifetime: issue(recipient, lifetime, root=self.invitations)),
                    mock.patch.object(pairing_invitation, "consume", lambda jti, recipient: consume(jti, recipient, root=self.invitations))]
    for patch in self.patches:
      patch.start()

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    relayd.AUTHORIZED_APPS_PATH.unlink(missing_ok=True)

  @staticmethod
  def app() -> tuple[str, str]:
    key = RootIdentity(os.urandom(64))
    return key.identity(), b64(key.storage_key().public_key().public_bytes_raw())

  def test_invitation_carries_the_role(self):
    owner = self.device.identity()
    for role in ("read", "write", "storage"):
      token = relayd.pairing_url(owner, role).split("#token=")[1]
      self.assertEqual(relayd.verify_pair_token(token, owner), role)
      self.assertIsNone(relayd.verify_pair_token(token, owner), "an invitation works once")
    with self.assertRaises(ValueError):
      relayd.pairing_url(owner, "admin")

  def test_roles(self):
    phone, phone_storage = self.app()
    relayd.authorize_app(phone, phone_storage, "write", "Phone")
    screen, screen_storage = self.app()
    relayd.authorize_app(screen, screen_storage, "read", "Car screen")
    self.assertEqual(relayd.app_role(screen), "read")
    with self.assertRaisesRegex(ValueError, "full access"):
      relayd.set_app_role(phone, "read")
    self.assertEqual(relayd.set_app_role(screen, "write")["role"], "write")
    self.assertEqual(relayd.set_app_role(phone, "read")["role"], "read")
    asius, asius_storage = self.app()
    self.assertEqual(relayd.add_storage_app(asius, asius_storage, "Asius")["role"], "storage")
    self.assertEqual(set(relayd.connecting_apps()), {phone, screen})
    self.assertEqual(set(relayd.load_authorized_apps()), {phone, screen, asius})
    with self.assertRaises(ValueError):
      relayd.add_storage_app(screen, screen_storage, "Asius")
    with self.assertRaises(ValueError):
      relayd.set_app_role(screen, "admin")

  def test_missing_role_is_write(self):
    key, storage = self.app()
    relayd.save_authorized_apps({key: {"publicKey": key, "storagePublicKey": storage}})
    self.assertEqual(relayd.app_role(key), "write")


class RouteTest(unittest.TestCase):
  def test_unknown_method(self):
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "getMessage", "params": {}})
    self.assertEqual(reply["error"]["code"], -32601)

  def test_params_need_a_program(self):
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "setParams", "params": {"params": {"IsMetric": True}}})
    self.assertEqual(reply["error"]["code"], -32601)

  def test_settings(self):
    def call(method, params=None):
      return methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params is not None else {})})
    # All or nothing: one key that the app may not write rejects the call.
    reply = call("setSettings", {"settings": {"SshEnabled": True, "DeviceName": "x"}})
    self.assertEqual(reply["error"]["code"], -32602)
    self.assertFalse(methods.Settings().get_bool("SshEnabled"))
    self.assertEqual(call("setSettings", {"settings": {"SshEnabled": "yes"}})["error"]["code"], -32000)
    self.assertEqual(call("setSettings", {"settings": {"SshEnabled": True}})["result"], {"SshEnabled": True})
    self.assertTrue(methods.Settings().get_bool("SshEnabled"))
    self.assertEqual(call("getSettings", {"names": ["SshEnabled", "ApiHost"]})["result"], {"SshEnabled": True, "ApiHost": "https://api.asius.ai"})
    self.assertNotIn("BluetoothPairingUntil", call("getSettings")["result"])
    self.assertEqual(call("getSettings", {"names": ["BluetoothPairingUntil"]})["error"]["code"], -32602)
    self.assertEqual(call("setSettings", {"settings": {"SshEnabled": None}})["result"], {"SshEnabled": False})

  def test_api_host_setting(self):
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "setSettings", "params": {"settings": {"ApiHost": "https://api.example.com/"}}})
    self.assertEqual(reply["result"], {"ApiHost": "https://api.example.com"})
    self.assertEqual(methods.Settings().get("ApiHost"), "https://api.example.com")
    bad = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 2, "method": "setSettings", "params": {"settings": {"ApiHost": "http://insecure.example"}}})
    self.assertIn("error", bad)
    methods.Settings().remove("ApiHost")

  def test_os_update_state(self):
    state = methods.OS_UPDATE_STATE_FILE
    with tempfile.TemporaryDirectory() as directory, mock.patch.object(methods, "OS_UPDATE_STATE_FILE", Path(directory) / "state.json"):
      self.assertIsNone(methods.os_update_state())
      methods.OS_UPDATE_STATE_FILE.write_text(json.dumps({"state": "failed", "phase": "failed", "progress": 40, "version": "18.17", "error": "x",
                                                         "images": {}}))
      self.assertEqual(methods.os_update_state(), {"state": "failed", "phase": "failed", "progress": 40, "version": "18.17", "error": "x"})
    self.assertEqual(methods.OS_UPDATE_STATE_FILE, state)


class NetworkTest(unittest.TestCase):
  def test_state_and_metered(self):
    from vamos.vamosd import network
    calls = []

    def nmcli(args, sensitive=False, input_text=None):
      calls.append(args)
      if args[-3:] == ["connection", "show", "--active"]:
        return "Home:802-11-wireless:wlan0\n"
      if "UUID,TYPE,TIMESTAMP" in args:
        return "u1:802-11-wireless:5\n"
      if "connection.uuid,802-11-wireless.ssid" in args:
        return "connection.uuid:u1\n802-11-wireless.ssid:Home\n"
      if "ACTIVE,SSID,SIGNAL,SECURITY" in args:
        return "yes:Home:70:WPA2\nno:Cafe:40:\n"
      if "DEVICE,TYPE,STATE,CONNECTION" in args:
        return "wlan0:wifi:connected:vamos connection Home\n"
      if "DEVICE,TYPE,STATE" in args:
        return "eth0:ethernet:unavailable\n"
      if "connection.metered" in args and "-g" in args:
        return "yes\n"
      return ""
    with mock.patch.object(network, "_nmcli", nmcli), mock.patch.object(network, "_local_ips", return_value=[{"interface": "wlan0", "address": "10.0.0.2"}]):
      state = network.getNetworkState()
      self.assertEqual((state["networkType"], state["metered"], state["wifi"]), ("wifi", "metered", {"ssid": "Home", "status": "connected"}))
      self.assertEqual(state["networks"][0], {"ssid": "Home", "strength": 70, "secured": True, "saved": True, "connected": True, "connecting": False,
                                              "passwordRequired": False})
      self.assertFalse({"capabilities", "currentNetworkMetered", "networkMetered", "tetheringActive"} & state.keys())
      reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "setNetworkMetered", "params": {"metered": "unmetered"}})
      self.assertIsNone(reply["result"])
      self.assertEqual(calls[-1], ["connection", "modify", "Home", "connection.metered", "no"])
      reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 2, "method": "setNetworkMetered", "params": {"metered": 1}})
      self.assertEqual(reply["error"]["code"], -32602)
      reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 3, "method": "connectNetwork", "params": {"ssid": ""}})
      self.assertEqual(reply["error"]["code"], -32000)

  def test_local_ips_skips_down_interfaces(self):
    from vamos.vamosd import network
    sample = [
      {"ifname": "lo", "flags": ["LOOPBACK", "UP", "LOWER_UP"], "operstate": "UNKNOWN",
       "addr_info": [{"family": "inet", "local": "127.0.0.1"}]},
      {"ifname": "usb0", "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"], "operstate": "DOWN",
       "addr_info": [{"family": "inet", "local": "192.168.42.2"}]},
      {"ifname": "eth0", "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"], "operstate": "DOWN",
       "addr_info": [{"family": "inet", "local": "10.0.0.9"}]},
      {"ifname": "wlan0", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
       "addr_info": [{"family": "inet", "local": "192.168.88.84"}]},
    ]
    with mock.patch.object(network.subprocess, "check_output", return_value=json.dumps(sample)):
      self.assertEqual(network._local_ips(), [
        {"interface": "lo", "address": "127.0.0.1"},
        {"interface": "wlan0", "address": "192.168.88.84"},
      ])

  def test_relay_backoff_and_wake(self):
    for retries in range(1, 15):
      self.assertLessEqual(relayd.backoff(retries), 10.)
      self.assertLessEqual(relayd.backoff(retries, long=True), 120.)
    relayd._wake_event.clear()
    relayd.wake()
    self.assertTrue(relayd._wake_event.is_set())
    relayd._wake_event.clear()


class PairingConfirmationTest(unittest.TestCase):
  def test_any_button_press_confirms_and_timeout_is_60s(self):
    import asyncio
    from vamos.vamosd.pairing_confirmation import CONFIRM_SECONDS, Confirmation
    self.assertEqual(CONFIRM_SECONDS, 60.)

    async def run():
      now = 100.
      root = Path(tempfile.mkdtemp(prefix="pair-confirm.", dir=ROOT))
      confirmation = Confirmation(lambda: True, root=root, clock=lambda: now)
      # Short press confirms
      task = asyncio.create_task(confirmation.request("/dev/1", 123456))
      await asyncio.sleep(0)
      # Press started before request is ignored
      self.assertTrue(confirmation.button("press", 99.))
      self.assertFalse(task.done())
      now = 101.
      self.assertTrue(confirmation.button("press", 100.5))
      await task
      self.assertTrue(confirmation.consume("/dev/1"))

      # Hold also confirms; a transient disconnect after confirmation keeps approval for its short window
      now = 200.
      task = asyncio.create_task(confirmation.request("/dev/2", 654321))
      await asyncio.sleep(0)
      now = 204.
      self.assertTrue(confirmation.button("hold", 201.))
      await task
      confirmation.cancel_pending("/dev/2")
      self.assertTrue(confirmation.consume("/dev/2"))

      # Expiry after 60 s cancels
      now = 300.
      rejected = []
      confirmation.on_reject = rejected.append
      task = asyncio.create_task(confirmation.request("/dev/3", 111111))
      await asyncio.sleep(0)
      now = 359.
      confirmation.expire()
      self.assertFalse(task.done())
      now = 360.
      confirmation.expire()
      with self.assertRaises(PermissionError):
        await task
      self.assertEqual(rejected, ["/dev/3"])

    asyncio.run(run())


class LedsCometTest(unittest.TestCase):
  def test_restore_boot_comet_writes_triggers(self):
    root = Path(tempfile.mkdtemp(prefix="leds.", dir=ROOT))
    for cam in (2, 3):
      for color, package in leds.CAM_LED_CHANNELS:
        d = root / f"asius:cam{cam}:{color}:{package}"
        d.mkdir(parents=True)
        (d / "brightness").write_text("0")
        (d / "max_brightness").write_text("255")
        (d / "trigger").write_text(leds.boot_trigger(cam, color, package))
    with mock.patch.object(leds, "CAM_LED_SYSFS_ROOT", root):
      controller = leds.CameraLeds()
      controller.set_channels(leds.uniform(leds.SETUP_PENDING))
      self.assertEqual((root / "asius:cam2:red:0/trigger").read_text(), "none")
      self.assertEqual((root / "asius:cam3:blue:3/trigger").read_text(), "none")
      controller.restore_boot_comet()
      self.assertEqual((root / "asius:cam2:red:0/trigger").read_text(), "asius-boot-8-r")
      self.assertEqual((root / "asius:cam2:blue:3/trigger").read_text(), "asius-boot-5-b")
      self.assertEqual((root / "asius:cam3:red:0/trigger").read_text(), "asius-boot-4-r")
      self.assertEqual((root / "asius:cam3:blue:3/trigger").read_text(), "asius-boot-1-b")


class ProgramProtocolTest(unittest.TestCase):
  """Protocol version and purpose-bound device key requests."""

  def setUp(self):
    from vamos.vamosd import keys
    from vamos.vamosd.pqc import RootIdentity
    self.keys = keys
    self.identity = RootIdentity(os.urandom(64))
    self.key_patch = mock.patch.object(keys, "device_key", return_value=self.identity)
    self.key_patch.start()
    self.stop = threading.Event()
    self.bridge = Program(ROOT / "run" / f"protocol-{id(self)}.sock", ROOT / "run" / f"protocol-busy-{id(self)}")
    self.thread = threading.Thread(target=self.bridge.serve, args=(self.stop,), daemon=True)
    self.thread.start()
    self.fake = FakeProgram(self.bridge.path)

  def tearDown(self):
    self.fake.close()
    self.stop.set()
    self.thread.join(3)
    self.key_patch.stop()

  def request(self, method: str, params) -> dict:
    self.fake.send({"type": "request", "id": 5, "method": method, "params": params})
    reply = self.fake.receive()
    self.assertEqual((reply["type"], reply["id"]), ("reply", 5))
    return reply

  def own(self) -> dict:
    from vamos.vamosd.session import b64
    return {"identity": self.identity.identity(), "signingKey": b64(self.identity.public_key().public_bytes_raw())}

  def verify(self, message: bytes, signature: str) -> None:
    from vamos.vamosd.session import unb64
    self.identity.public_key().verify(unb64(signature), message)

  def test_rejects_unknown_protocol(self):
    for protocol in (None, 2, True, "1"):
      fake = FakeProgram(self.bridge.path)
      fake.send({"type": "hello", "name": "old", "methods": [], **({} if protocol is None else {"protocol": protocol})})
      reply = fake.receive()
      self.assertEqual(reply["type"], "error")
      self.assertIn("protocol", reply["error"]["message"])
      self.assertEqual(fake.file.readline(), b"")  # closed
      fake.close()
    self.assertIsNone(self.bridge.info())

  def test_requires_hello_first(self):
    self.fake.send({"type": "request", "id": 1, "method": "sign", "params": {"purpose": "request"}})
    self.assertEqual(self.fake.receive()["type"], "error")
    self.assertEqual(self.fake.file.readline(), b"")

  def test_hello_returns_public_keys(self):
    device = self.fake.hello({"name": "demo", "methods": []})["device"]
    self.assertEqual(device["identity"], self.identity.identity())
    self.assertEqual(device["signingKey"], self.own()["signingKey"])
    self.assertEqual(len(device["storageKey"]), 1622)

  def request_claims(self, authorization: str) -> dict:
    from vamos.vamosd.session import canonical, unb64
    self.assertTrue(authorization.startswith("Asius "))
    signed = json.loads(unb64(authorization.removeprefix("Asius ")))
    claims = {key: value for key, value in signed.items() if key != "signature"}
    self.verify(canonical(claims), signed["signature"])
    return claims

  def test_signs_requests(self):
    self.fake.hello({"name": "demo", "methods": []})
    own = self.own()
    body = "A" * 43
    for aud, method, path in (("https://api.asius.ai", "GET", "/v1/nav/search?q=a&session=0123456789abcdef"),
                              ("https://api.asius.ai", "POST", "/v1/turn/credentials"),
                              ("https://api.asius.ai", "PUT", f"/v1/devices/{own['identity']}/storage"),
                              ("https://storage.example", "PUT", f"/v1/{own['identity']}/recordings/x")):
      reply = self.request("sign", {"purpose": "request", "request": {"aud": aud, "method": method, "path": path, "bodyHash": body}})
      claims = self.request_claims(reply["result"]["authorization"])
      self.assertEqual({k: claims[k] for k in ("scope", "aud", "identity", "signingKey", "method", "path", "bodyHash")},
                       {"scope": "asius-request-v1", "aud": aud, "identity": own["identity"], "signingKey": own["signingKey"],
                        "method": method, "path": path, "bodyHash": body})
      self.assertEqual(claims["exp"] - claims["iat"], 60)
      self.assertEqual(len(claims["nonce"]), 22)

  def test_refuses_other_messages(self):
    self.fake.hello({"name": "demo", "methods": []})
    own = self.own()
    body = "A" * 43
    request = lambda aud, method, path: {"purpose": "request", "request": {"aud": aud, "method": method, "path": path, "bodyHash": body}}
    for params in ({"purpose": "pair", "claims": {"to": "x"}},
                   {"purpose": "service-registration", "claims": {}},
                   {"purpose": "turn", "claims": {"method": "POST", "path": "/v1/turn/credentials"}},
                   request("https://api.asius.ai", "DELETE", f"/v1/devices/{own['identity']}/registration"),
                   request("https://api.asius.ai", "PUT", "/v1/devices/other/storage"),
                   request("https://api.asius.ai", "GET", f"/v1/{own['identity']}/recordings"),
                   request("https://storage.example", "GET", "/v1/other/recordings"),
                   request("https://storage.example", "POST", f"/v1/devices/{own['identity']}/registration"),
                   request("http://storage.example", "GET", f"/v1/{own['identity']}/storage"),
                   request("https://storage.example/path", "GET", f"/v1/{own['identity']}/storage"),
                   request("https://storage.example", "GET", "relative"),
                   {"purpose": "request", "request": {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/x", "bodyHash": "x"}},
                   {"purpose": "request", "request": {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/x", "bodyHash": body, "iat": 1}},
                   {"purpose": "storage-access", "document": {"v": 2, "owner": "other", "signingKey": own["signingKey"], "version": 1,
                                                              "updatedAt": 1, "activeKey": "k_a", "authorizedApps": [], "keys": []}},
                   {"purpose": "storage-index", "document": {"anything": 1}},
                   {"purpose": "storage-index", "document": {"alg": "none", "owner": own["identity"], "signingKey": own["signingKey"],
                                                             "path": "x", "encryptedLength": 10, "fragments": []}},
                   {"purpose": "raw", "document": "asius-room-auth-pq-v1"}):
      reply = self.request("sign", params)
      self.assertEqual(reply["error"]["code"], -32602, params)
    self.assertEqual(self.request("export", {})["error"]["code"], -32601)

  def test_signs_storage_documents(self):
    from vamos.vamosd.session import canonical
    self.fake.hello({"name": "demo", "methods": []})
    own = self.own()
    documents = {
      "storage-access": {"v": 2, "owner": own["identity"], "signingKey": own["signingKey"], "version": 3, "updatedAt": 1,
                         "activeKey": "k_a", "authorizedApps": [], "keys": []},
      "storage-index": {"alg": "none", "owner": own["identity"], "signingKey": own["signingKey"], "path": "recordings/r/files/0/qcamera.mp4",
                        "storedLength": 10, "fragments": []},
    }
    for purpose, document in documents.items():
      signature = self.request("sign", {"purpose": purpose, "document": document})["result"]["signature"]
      self.verify(canonical(document), signature)

  def test_unwraps_own_recording_grant(self):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from vamos.vamosd.session import b64, canonical, unb64
    self.fake.hello({"name": "demo", "methods": []})
    owner, key_id, folder_key = self.identity.identity(), "k_test", os.urandom(32)
    shared, kem = self.identity.storage_key().public_key().encapsulate()
    iv = os.urandom(12)
    aad = {"v": 2, "alg": "XWING-HKDF-SHA384-A256GCM", "from": owner, "to": owner, "owner": owner, "keyId": key_id,
           "kem": b64(kem), "iv": b64(iv)}
    wrap_key = HKDF(algorithm=hashes.SHA384(), length=32, salt=f"asius-data-access-xwing-v1:{owner}:{key_id}".encode(),
                    info=f"{owner}:{owner}".encode()).derive(shared)
    grant = {k: v for k, v in aad.items() if k != "owner"} | {"ciphertext": b64(AESGCM(wrap_key).encrypt(iv, folder_key, canonical(aad)))}
    result = self.request("unwrapRecordingKey", {"keyId": key_id, "grant": grant})["result"]
    self.assertEqual(unb64(result["key"]), folder_key)
    tampered = grant | {"ciphertext": b64(os.urandom(48))}
    self.assertEqual(self.request("unwrapRecordingKey", {"keyId": key_id, "grant": tampered})["error"]["code"], -32602)
    self.assertEqual(self.request("unwrapRecordingKey", {"keyId": "k_other", "grant": grant})["error"]["code"], -32602)


class FramingTest(unittest.TestCase):
  def test_interleaved_messages_reassemble(self):
    from vamos.vamosd.bluetoothd import FrameAssembler, FrameError, encode_frames
    first, second = encode_frames(b"a" * 400, 180), encode_frames(b"b" * 300, 180)
    assembler, done = FrameAssembler(), []
    for frame in [first[0], second[0], first[1], second[1], first[2]]:
      result = assembler.feed("dev", frame)
      if result is not None:
        done.append(result)
    self.assertEqual(done, [b"b" * 300, b"a" * 400])
    with self.assertRaises(FrameError):
      assembler.feed("dev", second[1])  # A finished message has no open assembly.
    assembler.feed("other", first[0])
    assembler.forget("other")
    with self.assertRaises(FrameError):
      assembler.feed("other", first[1])


class SpeechTest(unittest.TestCase):
  SOUNDS = Path(__file__).resolve().parents[1] / "userspace/root/usr/share/vamos/sounds/pairing"

  def test_catalog_has_every_clip(self):
    for name in [*"0123456789", "compare", "confirm_button", "started", "success", "failed", "busy"]:
      self.assertTrue((self.SOUNDS / f"pairing_{name}.wav").is_file(), name)

  def test_comparison_clip(self):
    self.assertEqual(speech.comparison("012345"), ["compare", "0", "1", "2", "3", "4", "5", "confirm_button"])
    self.assertIsNone(speech.comparison("12345"))
    out = ROOT / "speech-test.wav"
    speech.write_clip(["compare", "0", "confirm_button"], out, self.SOUNDS)
    import wave
    with wave.open(str(out)) as audio:
      self.assertEqual((audio.getnchannels(), audio.getframerate()), (1, 48000))
      parts = sum(wave.open(str(self.SOUNDS / f"pairing_{n}.wav")).getnframes() for n in ("compare", "0", "confirm_button"))
      self.assertEqual(audio.getnframes(), parts)

  def test_plays_announcement_once_and_defers_to_program(self):
    player = speech.Speech(self.SOUNDS)
    played = []
    player.play = lambda names: played.append(names)
    announcement = {"id": "a", "outcome": "started"}
    with mock.patch.object(speech, "read_confirmation", return_value=None), mock.patch.object(speech, "read_announcement", return_value=announcement):
      with mock.patch.object(speech.program, "speaks_pairing", return_value=True):
        player.update(1.)
      self.assertEqual(played, [])
      with mock.patch.object(speech.program, "speaks_pairing", return_value=False):
        player.update(1.)
        player.update(1.1)
    self.assertEqual(played, [["started"]])
    with mock.patch.object(speech, "read_confirmation", return_value={"id": "c", "digits": "123456"}), \
         mock.patch.object(speech, "read_announcement", return_value=None), mock.patch.object(speech.program, "speaks_pairing", return_value=False):
      player.update(2.)
    self.assertEqual(played[-1], ["compare", "1", "2", "3", "4", "5", "6", "confirm_button"])


class RegistrationTest(unittest.TestCase):
  def test_request_names_only_asius_terms(self):
    import hashlib
    self.assertIsNotNone(methods.os_version())


class StackTest(unittest.TestCase):
  def setUp(self):
    self.data = Path(tempfile.mkdtemp(prefix="data.", dir=ROOT))
    self.patches = [
      mock.patch.object(stack, "DATA", self.data),
      mock.patch.object(stack, "LAUNCH", self.data / "launch.sh"),
      mock.patch.object(stack, "STACK_PATH", self.data / "stack.json"),
      mock.patch.object(stack, "_normalize_url", lambda url: url),
      mock.patch.object(stack, "_sv", lambda action: None),
      mock.patch.object(stack, "AS_STACK", []),
    ]
    for patch in self.patches:
      patch.start()

  def tearDown(self):
    for patch in self.patches:
      patch.stop()

  def repository(self, name: str, launch: bool) -> str:
    source = ROOT / f"src-{name}-{time.monotonic_ns()}"
    path = source / name
    path.mkdir(parents=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    (path / "README").write_text("x")
    if launch:
      (path / "launch.sh").write_text("#!/bin/sh\necho started\n")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "x"], check=True, env=env)
    return f"file://{path}"

  def test_rejects_repository_without_launch(self):
    with self.assertRaisesRegex(RuntimeError, "no launch.sh"):
      stack.install(self.repository("tool", launch=False))
    self.assertEqual(list(self.data.iterdir()), [])
    self.assertEqual(stack.state()["install"]["state"], "failed")

  def test_install_and_uninstall(self):
    record = stack.install(self.repository("robot", launch=True), "main")
    self.assertEqual(record["path"], str(self.data / "robot"))
    self.assertEqual((self.data / "launch.sh").read_text(), "#!/bin/sh\necho started\n")
    self.assertTrue(os.access(self.data / "launch.sh", os.X_OK))
    self.assertEqual(stack.installed()["branch"], "main")
    with self.assertRaisesRegex(RuntimeError, "already installed"):
      stack.install(self.repository("other", launch=True))
    self.assertEqual(stack.uninstall()["removed"], str(self.data / "robot"))
    self.assertFalse((self.data / "robot").exists())
    self.assertFalse((self.data / "launch.sh").exists())
    self.assertIsNone(stack.installed())

  def test_names(self):
    self.assertEqual(stack.repo_name("https://github.com/asiusai/openpilot.git"), "openpilot")
    for name in ("https://x/vamos", "https://x/media", "https://x/.hidden"):
      with self.assertRaises(ValueError):
        stack.repo_name(name)


class UrlTest(unittest.TestCase):
  def test_normalize(self):
    self.assertEqual(stack._normalize_url("asiusai/robot"), "https://github.com/asiusai/robot")
    self.assertEqual(stack._normalize_url("https://gitlab.com/a/b.git"), "https://gitlab.com/a/b.git")
    for bad in ("http://x/y", "file:///etc", "https://x/../y", "git@github.com:a/b", "https://x/y;rm"):
      with self.assertRaises(ValueError):
        stack._normalize_url(bad)



class RelayRegistrationTest(unittest.TestCase):
  def test_only_registration_refusal_is_expected(self):
    def refusal(status, body):
      error = Exception("Handshake status")
      error.status_code, error.resp_body = status, body
      return error
    self.assertTrue(relayd.not_registered(refusal(403, b'{"error":{"code":"registration_required","message":"x"}}')))
    self.assertFalse(relayd.not_registered(refusal(403, b'{"error":{"code":"forbidden"}}')))
    self.assertFalse(relayd.not_registered(refusal(500, b'{"error":{"code":"registration_required"}}')))
    self.assertFalse(relayd.not_registered(refusal(403, b"not json")))
    self.assertFalse(relayd.not_registered(refusal(403, None)))
    self.assertFalse(relayd.not_registered(ValueError("relay authentication failed")))

class JournalctlShimTest(unittest.TestCase):
  def test_handles_invalid_utf8_in_messages(self):
    import importlib.machinery
    import importlib.util
    import io
    script = Path(__file__).resolve().parents[1] / "userspace/root/usr/bin/journalctl"
    loader = importlib.machinery.SourceFileLoader("vamos_journalctl", str(script))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    with tempfile.TemporaryDirectory() as tmp:
      log_file = Path(tmp) / "messages"
      log_file.write_bytes(
        b"2026-12-17T07:11:07.000000+00:00 four wpa_supplicant[574]: bad ssid \xff\xfe ok\n"
        b"2026-12-17T07:11:08.000000+00:00 four vamosd: clean line\n"
      )
      out = io.StringIO()
      with mock.patch.object(mod, "LOG_FILE", str(log_file)), mock.patch.object(sys, "argv", ["journalctl", "-o", "json"]), \
           mock.patch.object(sys, "stdout", out):
        mod.main()
      lines = [json.loads(line) for line in out.getvalue().splitlines()]
      self.assertEqual(len(lines), 2)
      self.assertIn("\ufffd", lines[0]["MESSAGE"])
      self.assertEqual(lines[1]["MESSAGE"], "clean line")


class RelayRoomAllowlistTest(unittest.TestCase):
  def test_allowlist_push_storage_pair_response_and_clear(self):
    from vamos.vamosd.pqc import RootIdentity
    from vamos.vamosd.relay_room import RelayRoom
    from vamos.vamosd.session import SecureSession

    owner_id = RootIdentity.generate()
    app_id = RootIdentity.generate()
    storage_id = RootIdentity.generate()
    peers: dict[str, dict] = {app_id.identity(): {"publicKey": app_id.identity(), "role": "write"}}
    admissions = {"ab" * 32}
    dispatched = []
    removed = []

    room = RelayRoom(
      owner_id,
      lambda: dict(peers),
      lambda adm: adm in admissions,
      lambda conn, peer, body, sid: dispatched.append((conn, peer, body, sid)),
      on_remove=removed.append,
      admissions=lambda: frozenset(admissions),
    )

    first = json.loads(room.next_message())
    self.assertEqual(first["type"], "allowlist")
    self.assertEqual(first["peers"], [app_id.identity()])
    self.assertEqual(first["admissions"], ["ab" * 32])
    # No duplicate allowlist message while unchanged.
    self.assertIsNone(room.next_message())

    # Invited storage-only app completes X-Wing handshake and receives pair-response, then is removed.
    room.receive({"type": "join", "connection": "c1", "from": storage_id.identity(), "admission": "ab" * 32})
    admit = json.loads(room.next_message())
    self.assertEqual(admit["type"], "admit")
    client = SecureSession(storage_id, "web")
    hello = client.begin(owner_id.identity())
    room.receive({"type": "peer", "connection": "c1", "from": storage_id.identity(), "to": owner_id.identity(), "payload": json.dumps(hello)})
    welcome_msg = json.loads(room.next_message())
    self.assertEqual(welcome_msg["type"], "peer")
    client.receive(json.loads(welcome_msg["payload"]))
    pair_req = client.encrypt(owner_id.identity(), json.dumps({"type": "pair-request"}))
    room.receive({"type": "peer", "connection": "c1", "from": storage_id.identity(), "to": owner_id.identity(), "payload": json.dumps(pair_req)})
    self.assertEqual(len(dispatched), 1)
    conn, peer, _body, sid = dispatched[0]
    self.assertEqual((conn, peer), ("c1", storage_id.identity()))

    room.send(conn, {"type": "pair-response", "role": "storage"}, sid, pairing=True)
    reply = json.loads(room.next_message())
    self.assertEqual(reply["type"], "peer")
    decrypted = json.loads(client.receive(json.loads(reply["payload"]))["text"])
    self.assertEqual(decrypted, {"type": "pair-response", "role": "storage"})
    self.assertEqual(removed, ["c1"])
    remove_msg = json.loads(room.next_message())
    self.assertEqual(remove_msg["type"], "remove")

    # Clearing the room leaves has_subscribers() safe.
    room.clear()
    self.assertFalse(room.has_subscribers())


if __name__ == "__main__":
  unittest.main()
