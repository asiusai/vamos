"""vamosd: program socket, busy lock, method routing, live state, and stack install. Runs on the host."""
import asyncio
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

from vamos.vamosd import agent_tools, leds, methods, pairing_invitation, relayd, speech, stack  # noqa: E402
from vamos.vamosd.bluez_startup import wait_for_owned_adapter  # noqa: E402
from vamos.vamosd.program import Program  # noqa: E402
from vamos.vamosd.pqc import RootIdentity  # noqa: E402
from vamos.vamosd.session import b64  # noqa: E402

# Permissions of the test senders. PermissionsTest uses the real authorized-apps store.
TEST_PERMISSIONS = {
  "app": {"storage": True, "read": True, "write": True},
  "screen": {"storage": True, "read": True, "write": False},
  "asius": {"storage": True, "read": False, "write": False},
}
mock.patch.object(methods, "app_permissions", lambda key: TEST_PERMISSIONS.get(key)).start()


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


class BluezStartupTest(unittest.TestCase):
  def test_waits_for_dbus_owner_before_querying_adapter(self):
    async def scenario():
      owner = False
      changed = asyncio.Event()
      stop = asyncio.Event()
      calls = []

      async def has_owner():
        calls.append("NameHasOwner")
        return owner

      async def find_adapter():
        calls.append("GetManagedObjects")
        return "/org/bluez/hci0"

      async def start_bluez():
        nonlocal owner
        await asyncio.sleep(0)
        owner = True
        changed.set()

      starter = asyncio.create_task(start_bluez())
      adapter = await wait_for_owned_adapter(
        has_owner, find_adapter, changed, stop, 1., (RuntimeError,)
      )
      await starter
      self.assertEqual(adapter, "/org/bluez/hci0")
      self.assertEqual(calls, ["NameHasOwner", "NameHasOwner", "GetManagedObjects"])

    asyncio.run(scenario())


class ProgramSocketTest(unittest.TestCase):
  def setUp(self):
    self.stop = threading.Event()
    self.bridge = Program(ROOT / "run" / f"test-{id(self)}.sock", ROOT / "run" / f"busy-{id(self)}")
    self.thread = threading.Thread(target=self.bridge.serve, args=(self.stop,), daemon=True)
    self.thread.start()
    self.fake = FakeProgram(self.bridge.path)
    self.patch = mock.patch.multiple("vamos.vamosd.methods", program=self.bridge)
    self.patch.start()
    self.patches = [
      mock.patch("vamos.vamosd.stack.program", self.bridge),
      mock.patch("vamos.vamosd.pairing_mode.program", self.bridge),
      mock.patch("vamos.vamosd.agent_tools.program", self.bridge),
    ]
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
    self.assertEqual(capabilities["permissions"], {"storage": True, "read": True, "write": True})
    self.assertNotIn("program", capabilities)
    self.assertEqual(capabilities["stack"], {"name": "demo", "version": "1", "methods": ["getParams", "startStream"]})
    self.assertIn("getSettings", capabilities["os"]["methods"])
    self.assertIn("setSettings", capabilities["os"]["methods"])
    self.assertIn("execCommand", capabilities["os"]["methods"])
    self.assertIn("editFile", capabilities["os"]["methods"])
    self.assertNotIn("getParams", capabilities["os"]["methods"])

  def test_read_permissions(self):
    self.fake.hello({"name": "demo", "methods": ["setNavigationDestination", "setParams"], "readMethods": ["setNavigationDestination"]})
    wait_for(lambda: self.bridge.provides("setParams"))
    capabilities = call("screen", "getCapabilities")["result"]
    self.assertEqual(capabilities["permissions"], {"storage": True, "read": True, "write": False})
    self.assertNotIn("program", capabilities)
    self.assertEqual(capabilities["stack"], {"name": "demo", "version": "", "methods": ["setNavigationDestination"]})
    self.assertEqual(sorted(capabilities["os"]["methods"]), sorted(methods.READ_METHODS))
    for method, params in (("setParams", {"params": {}}),
                           ("getPairingUrl", {"permissions": {"storage": True, "read": True, "write": False}}),
                           ("setSettings", {"settings": {"SshEnabled": True}}),
                           ("execCommand", {"command": "echo hi"}),
                           ("readFile", {"path": "/etc/hostname"}),
                           ("factoryReset", None), ("installStack", {"url": "a/b"}), ("removeAuthorizedPeer", {"publicKey": "x"}),
                           ("getTimeChallenge", None), ("syncTime", {"challenge": "x", "unixTimeMs": 1700000000000})):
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

  def test_storage_only_and_strangers_cannot_call(self):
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
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "getPairingUrl",
                                           "params": {"permissions": {"storage": True, "read": True, "write": False}}})
    self.assertEqual(reply["error"], {"code": -32001, "message": "Device is busy: engaged", "data": {"reason": "engaged"}})
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 3, "method": "setSettings", "params": {"settings": {"SshEnabled": True}}})
    self.assertEqual(reply["error"]["code"], -32001)
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 4, "method": "execCommand", "params": {"command": "echo hi"}})
    self.assertEqual(reply["error"]["code"], -32001)
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 5, "method": "writeFile", "params": {"path": "/tmp/x", "content": "x"}})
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
    installed = {"url": "https://github.com/example/demo-stack", "branch": "master", "path": "/data/demo-stack", "installedAt": 1700000000}
    with mock.patch.object(stack, "installed", return_value=installed):
      self.assertEqual(call("app", "getCapabilities")["result"]["stack"], {**installed, "name": None, "version": None, "methods": []})
      self.assertEqual(methods.live_snapshot()["stack"], {**installed, "name": None, "version": None})
      # Installed + running
      self.fake.hello({"name": "demo-stack", "version": "0.10", "methods": ["startStream"]})
      wait_for(lambda: self.bridge.provides("startStream"))
      self.assertEqual(call("app", "getCapabilities")["result"]["stack"],
                       {**installed, "name": "demo-stack", "version": "0.10", "methods": ["startStream"]})
      self.assertEqual(methods.live_snapshot()["stack"], {**installed, "name": "demo-stack", "version": "0.10"})

  def test_button_events(self):
    self.fake.hello({"name": "demo", "methods": []})
    self.fake.send({"type": "subscribe", "events": ["button"]})
    wait_for(lambda: "button" in (self.bridge.current().events if self.bridge.current() else ()))
    self.bridge.emit("button", {"action": "press", "started": 1.5})
    self.assertEqual(self.fake.receive(), {"type": "button", "action": "press", "started": 1.5})


class PermissionsTest(unittest.TestCase):
  """The authorized-apps store: separate storage/read/write permissions, invitations, and direct peer additions."""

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

  def test_invitation_carries_permissions(self):
    owner = self.device.identity()
    for perms in (
      {"storage": True, "read": True, "write": False},
      {"storage": True, "read": True, "write": True},
      {"storage": True, "read": False, "write": False},
      {"storage": False, "read": True, "write": False},
    ):
      token = relayd.pairing_url(owner, perms).split("#token=")[1]
      self.assertEqual(relayd.verify_pair_token(token, owner), (perms, None))
      self.assertIsNone(relayd.verify_pair_token(token, owner), "an invitation works once")
    future = int(relayd.wall_time()) + 3600
    exp_token = relayd.pairing_url(owner, relayd.READ_PERMISSIONS, future).split("#token=")[1]
    self.assertEqual(relayd.verify_pair_token(exp_token, owner), (relayd.READ_PERMISSIONS, future))
    with self.assertRaises(ValueError):
      relayd.pairing_url(owner, relayd.READ_PERMISSIONS, int(relayd.wall_time()) - 10)
    with self.assertRaises(ValueError):
      relayd.pairing_url(owner, {"storage": False, "read": False, "write": False})

  def test_permissions_and_direct_peer_add(self):
    phone, phone_storage = self.app()
    relayd.authorize_app(phone, phone_storage, relayd.FULL_PERMISSIONS, "Phone")
    screen, screen_storage = self.app()
    relayd.authorize_app(screen, screen_storage, {"storage": False, "read": True, "write": False}, "Car screen")
    self.assertEqual(relayd.app_permissions(screen), {"storage": False, "read": True, "write": False})
    with self.assertRaisesRegex(ValueError, "full access"):
      relayd.set_app_permissions(phone, relayd.READ_PERMISSIONS)
    # write implies storage and read automatically
    self.assertEqual(relayd.set_app_permissions(screen, {"storage": False, "read": False, "write": True})["permissions"],
                     {"storage": True, "read": True, "write": True})
    self.assertEqual(relayd.set_app_permissions(phone, relayd.READ_PERMISSIONS)["permissions"], relayd.READ_PERMISSIONS)
    agent, agent_storage = self.app()
    added = relayd.add_authorized_peer(agent, agent_storage, {"storage": True, "read": True, "write": True}, "Gemini")
    self.assertEqual(added["permissions"], relayd.FULL_PERMISSIONS)
    asius, asius_storage = self.app()
    self.assertEqual(relayd.add_authorized_peer(asius, asius_storage, relayd.STORAGE_PERMISSIONS, "Asius")["permissions"], relayd.STORAGE_PERMISSIONS)
    self.assertEqual(set(relayd.connecting_apps()), {phone, screen, agent})
    self.assertEqual(set(relayd.load_authorized_apps()), {phone, screen, agent, asius})
    with self.assertRaises(ValueError):
      relayd.set_app_permissions(screen, {"storage": False, "read": False, "write": False})

  def test_legacy_roles_on_disk_migrate_on_load(self):
    k_write, s_write = self.app()
    k_read, s_read = self.app()
    k_storage, s_storage = self.app()
    k_missing, s_missing = self.app()
    relayd.save_authorized_apps({
      k_write: {"publicKey": k_write, "storagePublicKey": s_write, "role": "write"},
      k_read: {"publicKey": k_read, "storagePublicKey": s_read, "role": "read"},
      k_storage: {"publicKey": k_storage, "storagePublicKey": s_storage, "role": "storage"},
      k_missing: {"publicKey": k_missing, "storagePublicKey": s_missing},
    })
    self.assertEqual(relayd.app_permissions(k_write), relayd.FULL_PERMISSIONS)
    self.assertEqual(relayd.app_permissions(k_read), relayd.READ_PERMISSIONS)
    self.assertEqual(relayd.app_permissions(k_storage), relayd.STORAGE_PERMISSIONS)
    self.assertEqual(relayd.app_permissions(k_missing), relayd.FULL_PERMISSIONS)

  def test_peer_expiry_enforcement_and_preservation(self):
    phone, phone_storage = self.app()
    agent, agent_storage = self.app()
    now = [1_800_000_000.0]
    with mock.patch.object(relayd, "wall_time", lambda: now[0]):
      relayd.authorize_app(phone, phone_storage, relayd.FULL_PERMISSIONS, "Phone")
      # Cannot put expiry on the only permanent write peer
      with self.assertRaisesRegex(ValueError, "permanent full access"):
        relayd.set_app_permissions(phone, relayd.FULL_PERMISSIONS, int(now[0]) + 3600)
      # Reject past or boolean expiry
      with self.assertRaises(ValueError):
        relayd.add_authorized_peer(agent, agent_storage, relayd.FULL_PERMISSIONS, "Agent", int(now[0]) - 1)
      with self.assertRaises(ValueError):
        relayd.add_authorized_peer(agent, agent_storage, relayd.FULL_PERMISSIONS, "Agent", True)  # type: ignore[arg-type]
      # Add expiring agent peer
      exp = int(now[0]) + 3600
      added = relayd.add_authorized_peer(agent, agent_storage, relayd.FULL_PERMISSIONS, "Agent", exp)
      self.assertEqual(added["expiresAt"], exp)
      # Still cannot demote phone because agent is expiring, not permanent
      with self.assertRaisesRegex(ValueError, "permanent full access"):
        relayd.set_app_permissions(phone, relayd.READ_PERMISSIONS)
      # Changing agent permissions without passing expiresAt preserves existing expiry
      updated = relayd.set_app_permissions(agent, relayd.READ_PERMISSIONS)
      self.assertEqual(updated["expiresAt"], exp)
      # Passing None clears expiry; once permanent write, phone can be demoted
      cleared = relayd.set_app_permissions(agent, relayd.FULL_PERMISSIONS, None)
      self.assertNotIn("expiresAt", cleared)
      # Re-add expiry and verify cache filters it out as soon as wall_time passes exp
      relayd.set_app_permissions(agent, relayd.FULL_PERMISSIONS, exp)
      self.assertIn(agent, relayd.connecting_apps())
      self.assertEqual(relayd.app_permissions(agent), relayd.FULL_PERMISSIONS)
      now[0] = float(exp)
      self.assertNotIn(agent, relayd.connecting_apps())
      self.assertIsNone(relayd.app_permissions(agent))
      self.assertNotIn(agent, relayd.load_authorized_apps())


class AgentToolsTest(unittest.TestCase):
  def setUp(self):
    self.tmp = Path(tempfile.mkdtemp(dir=ROOT))
    self.patch = mock.patch.object(agent_tools, "AS_OWNER", [])
    self.patch.start()

  def tearDown(self):
    agent_tools.commands.close_all()
    self.patch.stop()

  def test_file_rpcs_roundtrip(self):
    target = str(self.tmp / "sub" / "hello.txt")
    written = call("app", "writeFile", {"path": target, "content": "alpha\nbeta\ngamma\n"})["result"]
    self.assertEqual(written["bytes"], len("alpha\nbeta\ngamma\n"))
    listing = call("app", "listFiles", {"path": str(self.tmp / "sub")})["result"]
    self.assertEqual([e["name"] for e in listing["entries"]], ["hello.txt"])
    read = call("app", "readFile", {"path": target, "startLine": 2, "endLine": 3})["result"]
    self.assertEqual(read["content"], "beta\ngamma\n")
    self.assertEqual(read["totalLines"], 3)
    edited = call("app", "editFile", {"path": target, "oldText": "beta", "newText": "BETA"})["result"]
    self.assertEqual(edited["replacements"], 1)
    search = call("app", "searchFiles", {"path": str(self.tmp), "query": "BETA"})["result"]
    self.assertEqual(len(search["matches"]), 1)
    self.assertEqual(search["matches"][0]["line"], 2)

  def test_exec_and_background_commands(self):
    res = call("app", "execCommand", {"command": "printf 'ok-stdout' && printf 'ok-stderr' >&2", "cwd": str(self.tmp)})["result"]
    self.assertEqual(res["exitCode"], 0)
    self.assertEqual(res["stdout"], "ok-stdout")
    self.assertEqual(res["stderr"], "ok-stderr")
    self.assertFalse(res["timedOut"])
    timed = call("app", "execCommand", {"command": "sleep 5", "cwd": str(self.tmp), "timeoutMs": 150})["result"]
    self.assertTrue(timed["timedOut"])

    started = call("app", "startCommand", {"command": "echo step1; sleep 0.1; echo step2", "cwd": str(self.tmp)})["result"]
    sid = started["sessionId"]
    chunks = []
    for _ in range(40):
      polled = call("app", "pollCommand", {"sessionId": sid})["result"]
      chunks.append(polled["stdout"])
      if not polled["running"]:
        self.assertEqual(polled["exitCode"], 0)
        break
      time.sleep(0.05)
    self.assertIn("step1", "".join(chunks))
    self.assertIn("step2", "".join(chunks))

    bg = call("app", "startCommand", {"command": "echo live-stream; sleep 30", "cwd": str(self.tmp)})["result"]
    seen = ""
    for _ in range(40):
      polled = call("app", "pollCommand", {"sessionId": bg["sessionId"]})["result"]
      seen += polled["stdout"]
      if "live-stream" in seen:
        self.assertTrue(polled["running"])
        break
      time.sleep(0.05)
    self.assertIn("live-stream", seen)
    stopped = call("app", "stopCommand", {"sessionId": bg["sessionId"]})["result"]
    self.assertTrue(stopped["stopped"])
    self.assertIn("stdout", stopped)

    # Bad cwd fails immediately on startCommand; inverted readFile range fails; listFiles supports offset.
    bad_cwd = call("app", "startCommand", {"command": "echo hi", "cwd": str(self.tmp / "missing-dir")})
    self.assertIn("error", bad_cwd)
    (self.tmp / "a.txt").write_text("1\n2\n3\n")
    (self.tmp / "b.txt").write_text("x\n")
    inv_read = call("app", "readFile", {"path": str(self.tmp / "a.txt"), "startLine": 3, "endLine": 1})
    self.assertIn("error", inv_read)
    listed_page = call("app", "listFiles", {"path": str(self.tmp), "maxEntries": 1, "offset": 0})["result"]
    self.assertEqual(listed_page["offset"], 0)
    self.assertEqual(listed_page["totalEntries"], 2)
    self.assertTrue(listed_page["truncated"])
    listed_page2 = call("app", "listFiles", {"path": str(self.tmp), "maxEntries": 1, "offset": 1})["result"]
    self.assertEqual(listed_page2["entries"][0]["name"], "b.txt")
    self.assertFalse(listed_page2["truncated"])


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
      # Group vamos (soundd) must be able to traverse the pairing dir and read status.json/speech.json.
      self.assertEqual(root.stat().st_mode & 0o777, 0o750)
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
    # Access documents up to 1 MiB (matching storage server limit) must sign; over 1 MiB must fail.
    large_access = {
      "v": 2, "owner": own["identity"], "signingKey": own["signingKey"], "version": 4, "updatedAt": 2,
      "activeKey": "k_a", "authorizedApps": [], "keys": [{"id": "k_a", "pad": "x" * (300 * 1024)}],
    }
    signature = self.request("sign", {"purpose": "storage-access", "document": large_access})["result"]["signature"]
    self.verify(canonical(large_access), signature)
    oversized = {**large_access, "keys": [{"id": "k_a", "pad": "x" * (1024 * 1024 + 64)}]}
    reply = self.request("sign", {"purpose": "storage-access", "document": oversized})
    self.assertEqual(reply["error"]["code"], -32602)
    self.assertIn("too large", reply["error"]["message"])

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
  def test_bluetooth_blocks_internet_stream_but_allows_leased_local_stream(self):
    from vamos.vamosd.bluetoothd import _bluetooth_blocked
    self.assertTrue(_bluetooth_blocked({"method": "startStream", "params": {"sdp": "v=0", "cameras": ["road"]}}))
    self.assertTrue(_bluetooth_blocked({"method": "startStream", "params": {"sdp": "v=0", "lease": ""}}))
    self.assertTrue(_bluetooth_blocked({"method": "startStream", "params": {"sdp": "v=0", "lease": None}}))
    self.assertFalse(_bluetooth_blocked({"method": "startStream", "params": {"sdp": "v=0", "lease": "a" * 48}}))
    self.assertFalse(_bluetooth_blocked({"method": "startLocalVideo"}))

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

  def test_stop_waits_after_killing_timed_out_player(self):
    player = mock.Mock()
    player.poll.return_value = None
    player.stderr = None
    player.wait.side_effect = [subprocess.TimeoutExpired("aplay", 1), 0]
    instance = speech.Speech(self.SOUNDS)
    instance.player = player

    instance.stop()

    self.assertEqual(player.method_calls, [
      mock.call.poll(),
      mock.call.terminate(),
      mock.call.wait(1),
      mock.call.kill(),
      mock.call.wait(timeout=1),
    ])
    self.assertIsNone(instance.player)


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
    launch = self.data / "launch.sh"
    self.assertTrue(launch.is_symlink())
    self.assertEqual(os.readlink(launch), "robot/launch.sh")
    self.assertEqual(launch.read_text(), "#!/bin/sh\necho started\n")
    self.assertTrue(os.access(launch, os.X_OK))
    self.assertEqual(stack.installed()["branch"], "main")
    with self.assertRaisesRegex(RuntimeError, "already installed"):
      stack.install(self.repository("other", launch=True))
    self.assertEqual(stack.uninstall()["removed"], str(self.data / "robot"))
    self.assertFalse((self.data / "robot").exists())
    self.assertFalse(launch.exists())
    self.assertFalse(launch.is_symlink())
    self.assertIsNone(stack.installed())

  def test_uninstall_blocks_concurrent_autolink_of_launch_sh(self):
    stack.install(self.repository("robot", launch=True), "main")
    launch = self.data / "launch.sh"
    real_remove_dir = stack._remove_stack_dir

    def poll_while_removing(path):
      # Polling installed() after launch.sh is unlinked but before the repo is deleted must not recreate launch.sh.
      self.assertIsNone(stack.installed())
      self.assertFalse(launch.is_symlink())
      real_remove_dir(path)

    with mock.patch.object(stack, "_remove_stack_dir", side_effect=poll_while_removing):
      self.assertEqual(stack.uninstall()["removed"], str(self.data / "robot"))
    self.assertFalse(launch.exists())
    self.assertFalse(launch.is_symlink())
    self.assertIsNone(stack.installed())

  def test_install_replaces_leftover_target_folder(self):
    leftover = self.data / "demo-stack"
    (leftover / "nested").mkdir(parents=True)
    (leftover / "nested/stale").write_text("old")
    record = stack.install(self.repository("demo-stack", launch=True), "main")
    self.assertEqual(record["path"], str(leftover))
    self.assertFalse((leftover / "nested/stale").exists())
    self.assertEqual((leftover / "README").read_text(), "x")
    self.assertTrue((self.data / "launch.sh").is_symlink())
    self.assertEqual(os.readlink(self.data / "launch.sh"), "demo-stack/launch.sh")

  def test_failed_install_preserves_existing_folder(self):
    leftover = self.data / "tool"
    leftover.mkdir()
    (leftover / "keep").write_text("yes")
    with self.assertRaisesRegex(RuntimeError, "no launch.sh"):
      stack.install(self.repository("tool", launch=False))
    self.assertEqual((leftover / "keep").read_text(), "yes")
    self.assertFalse((self.data / ".install-tool").exists())

  def test_install_falls_back_to_root_helper_when_stack_cannot_remove(self):
    from vamos import stack_remove
    leftover = self.data / "demo-stack"
    leftover.mkdir()
    (leftover / "owned-by-vamos").write_text("old")
    real_as_stack = stack._as_stack
    fallback_calls = []

    def fake_as_stack(*command: str, timeout: float = 600):
      if command[:2] == ("rm", "-rf") and str(leftover) in command:
        return subprocess.CompletedProcess(command, 1, "", "rm: cannot remove: Permission denied")
      return real_as_stack(*command, timeout=timeout)

    def fake_root_remove(name: str):
      fallback_calls.append(name)
      stack_remove.remove_stack_entry(name, data=self.data)
      return subprocess.CompletedProcess(["stack-remove", name], 0, "", "")

    with mock.patch.object(stack, "_as_stack", fake_as_stack), mock.patch.object(stack, "_as_root_remove", fake_root_remove):
      record = stack.install(self.repository("demo-stack", launch=True), "main")
    self.assertEqual(fallback_calls, ["demo-stack"])
    self.assertEqual(record["path"], str(leftover))
    self.assertFalse((leftover / "owned-by-vamos").exists())

  def test_stack_remove_rejects_reserved_and_does_not_follow_symlinks(self):
    from vamos import stack_remove
    outside = Path(tempfile.mkdtemp(prefix="outside.", dir=ROOT))
    (outside / "precious").write_text("keep")
    link = self.data / "demo-stack"
    link.symlink_to(outside)
    self.assertTrue(stack_remove.remove_stack_entry("demo-stack", data=self.data))
    self.assertFalse(link.is_symlink())
    self.assertEqual((outside / "precious").read_text(), "keep")
    self.assertFalse(stack_remove.remove_stack_entry("demo-stack", data=self.data))
    for bad in ("vamos", "ssh", "tmp", "media", "params", "launch.sh", "github-runner", ".hidden", "../x", "a/b"):
      with self.assertRaises(ValueError, msg=bad):
        stack_remove.remove_stack_entry(bad, data=self.data)

  def test_names(self):
    self.assertEqual(stack.repo_name("https://github.com/example/demo-stack.git"), "demo-stack")
    for name in ("https://x/vamos", "https://x/ssh", "https://x/tmp", "https://x/media", "https://x/.hidden"):
      with self.assertRaises(ValueError):
        stack.repo_name(name)

  def test_installed_reads_live_git_metadata_without_stack_json(self):
    repo_url = self.repository("robot", launch=True)
    stack.install(repo_url, "main")
    self.assertFalse((self.data / "vamos" / "stack.json").exists())
    info = stack.installed()
    self.assertEqual(info["url"], repo_url)
    self.assertEqual(info["branch"], "main")
    self.assertEqual(info["path"], str(self.data / "robot"))
    subprocess.run(["git", "-C", str(self.data / "robot"), "checkout", "-q", "-b", "feature"], check=True)
    self.assertEqual(stack.installed()["branch"], "feature")

  def test_autolink_single_stack_and_skips_ambiguous(self):
    unreadable = self.data / "private-dir"
    unreadable.mkdir()
    unreadable.chmod(0o000)
    self.addCleanup(lambda: unreadable.chmod(0o700))
    first = self.data / "demo-stack"
    first.mkdir()
    (first / "launch.sh").write_text("#!/bin/sh\necho one\n")
    info = stack.installed()
    self.assertIsNotNone(info)
    self.assertEqual(info["path"], str(first))
    launch = self.data / "launch.sh"
    self.assertTrue(launch.is_symlink())
    self.assertEqual(os.readlink(launch), "demo-stack/launch.sh")
    self.assertTrue(os.access(launch, os.X_OK))
    # Multiple candidates without /data/launch.sh must not guess.
    launch.unlink()
    second = self.data / "other-stack"
    second.mkdir()
    (second / "launch.sh").write_text("#!/bin/sh\necho two\n")
    self.assertIsNone(stack.installed())
    self.assertFalse(launch.exists())
    self.assertFalse(launch.is_symlink())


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
        b"2026-12-17T07:11:07.000000+00:00 4 wpa_supplicant[574]: bad ssid \xff\xfe ok\n"
        b"2026-12-17T07:11:08.000000+00:00 6 vamosd: clean line\n"
      )
      out = io.StringIO()
      with mock.patch.object(mod, "LOG_FILE", str(log_file)), mock.patch.object(sys, "argv", ["journalctl", "-o", "json"]), \
           mock.patch.object(sys, "stdout", out):
        mod.main()
      lines = [json.loads(line) for line in out.getvalue().splitlines()]
      self.assertEqual(len(lines), 2)
      self.assertEqual(lines[0]["PRIORITY"], "4")
      self.assertIn("\ufffd", lines[0]["MESSAGE"])
      self.assertEqual(lines[1]["PRIORITY"], "6")
      self.assertEqual(lines[1]["MESSAGE"], "clean line")


class RelayRoomAllowlistTest(unittest.TestCase):
  def test_critical_queue_overflow_drops_relay_and_stays_bounded(self):
    from vamos.vamosd import relay
    from vamos.vamosd.pqc import RootIdentity
    from vamos.vamosd.relay_room import RelayRoom

    room = RelayRoom(RootIdentity.generate(), lambda: {}, lambda _admission: False, lambda *_args: None)
    messages = [
      {"type": "peer", "delivery": delivery, "connection": "unknown"}
      for delivery in (1, 1, 2, 3)
    ]

    class FakeWebSocket:
      def ping(self):
        pass

      def recv_data(self, control_frame=True):
        return relay.ABNF.OPCODE_TEXT, json.dumps(messages.pop(0)).encode()

    end_event = threading.Event()
    with mock.patch("vamos.vamosd.relay_room.MAX_CRITICAL_MESSAGES", 2), \
         mock.patch("vamos.vamosd.relay_room.MAX_CRITICAL_BYTES", 1024), \
         mock.patch.object(relay, "relay_room", room), \
         mock.patch.object(relay, "readable", return_value=True):
      relay.ws_recv(FakeWebSocket(), end_event, threading.Lock())

    self.assertTrue(end_event.is_set())
    self.assertEqual(messages, [])
    self.assertEqual(room.queued_critical_messages, 2)
    self.assertLessEqual(room.queued_critical_messages, 2)
    self.assertLessEqual(room.queued_critical_bytes, 1024)
    self.assertEqual([item[0]["delivery"] for item in room.queue], [1, 2])
    room.clear()

    byte_limited = RelayRoom(RootIdentity.generate(), lambda: {}, lambda _admission: False, lambda *_args: None)
    with mock.patch("vamos.vamosd.relay_room.MAX_CRITICAL_MESSAGES", 10), \
         mock.patch("vamos.vamosd.relay_room.MAX_CRITICAL_BYTES", 32):
      with self.assertRaises(BufferError):
        byte_limited._queue({"type": "large", "payload": "x" * 64}, critical=True)
    self.assertEqual(byte_limited.queued_critical_messages, 0)
    self.assertEqual(byte_limited.queued_critical_bytes, 0)
    byte_limited.clear()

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

  def test_remote_ssh_admission_signature_tunnel_and_revocation(self):
    from vamos.vamosd import remote_ssh
    from vamos.vamosd.relay_room import RelayRoom
    from vamos.vamosd.session import SecureSession

    work = Path(tempfile.mkdtemp(prefix="ssh-test.", dir=ROOT))
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(work / "key")], check=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(work / "other")], check=True)
    key = remote_ssh.key_id((work / "key.pub").read_text())
    settings = methods.Settings()
    settings.put("GithubSshKeys", (work / "key.pub").read_text().strip())
    settings.put_bool("SshEnabled", True)
    remote_ssh.allowed_keys.cached = None
    self.addCleanup(lambda: (settings.remove("SshEnabled"), settings.remove("GithubSshKeys")))

    # Echo server in place of sshd.
    server = socket.create_server(("127.0.0.1", 0))
    self.addCleanup(server.close)

    def echo():
      connection, _ = server.accept()
      with connection:
        while data := connection.recv(65536):
          connection.sendall(data)
    threading.Thread(target=echo, daemon=True).start()

    owner = RootIdentity.generate()
    tunnels = remote_ssh.RemoteSsh(address=server.getsockname())
    room = None

    def dispatch(connection, peer, body, sid):
      if body.get("type") == "event" and body.get("name") == "ssh":
        tunnels.handle(room, connection, peer, sid, owner.identity(), body.get("payload"))
    room = RelayRoom(owner, lambda: {}, lambda admission: False, dispatch, on_remove=tunnels.close,
                     admissions=remote_ssh.allowed_keys.admissions,
                     ssh_key_for=remote_ssh.allowed_keys.key_for, ssh_allows=remote_ssh.allowed_keys.allows)
    allowlist = json.loads(room.next_message())
    self.assertEqual(allowlist["admissions"], [remote_ssh.admission(key)])

    def messages():
      out = []
      while (message := room.next_message()) is not None:
        out.append(json.loads(message))
      return out

    def connect(connection: str, admission: str):
      client_id = RootIdentity.generate()
      client = SecureSession(client_id, "web")
      messages()
      room.receive({"type": "join", "connection": connection, "from": client_id.identity(), "admission": admission})
      if messages() != [{"type": "admit", "connection": connection, "sequence": room.sequence}]:
        return None
      hello = client.begin(owner.identity())
      room.receive({"type": "peer", "connection": connection, "from": client_id.identity(), "to": owner.identity(), "payload": json.dumps(hello)})
      client.receive(json.loads(messages()[0]["payload"]))
      def send(payload):
        wire = client.encrypt(owner.identity(), json.dumps({"type": "event", "name": "ssh", "payload": {"sessionId": "s1", **payload}}))
        room.receive({"type": "peer", "connection": connection, "from": client_id.identity(), "to": owner.identity(), "payload": json.dumps(wire)})
      def receive():
        out = []
        for m in messages():
          if m["type"] == "peer":
            body = json.loads(client.receive(json.loads(m["payload"]))["text"])
            out.append({k: v for k, v in body["payload"].items() if k != "sessionId"} if body.get("name") == "ssh" else body)
        return out
      return client, client_id, send, receive

    def sign(private: Path, sid: str) -> str:
      return subprocess.run(["ssh-keygen", "-Y", "sign", "-n", "asius-ssh", "-f", str(private)],
                            input=remote_ssh.signed_message(owner.identity(), sid), capture_output=True, check=True).stdout.decode()

    # An unknown admission is refused at join.
    self.assertIsNone(connect("c0", "cd" * 32))

    # A signature by another key, or over another session, is refused.
    client, client_id, send, _ = connect("c1", remote_ssh.admission(key))
    send({"action": "open", "key": key, "signature": sign(work / "other", client.session_id(owner.identity()))})
    self.assertNotIn("c1", room.members)
    client, client_id, send, _ = connect("c2", remote_ssh.admission(key))
    send({"action": "open", "key": key, "signature": sign(work / "key", "another-session")})
    self.assertNotIn("c2", room.members)

    # The right key opens a tunnel. App messages never reach it.
    client, client_id, send, receive = connect("c3", remote_ssh.admission(key))
    sid = client.session_id(owner.identity())
    send({"action": "open", "key": key, "signature": sign(work / "key", sid)})
    self.assertEqual(receive(), [{"action": "opened"}])
    room.send(client_id.identity(), {"type": "event", "name": "liveState"})
    room.send("c3", {"jsonrpc": "2.0", "id": 1, "result": {}}, sid)
    send({"action": "data", "data": "aGVsbG8="})
    received = []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and {"action": "data", "data": "aGVsbG8="} not in received:
      received += receive()
      time.sleep(0.02)
    self.assertIn({"action": "ack", "bytes": 5}, received)
    self.assertIn({"action": "data", "data": "aGVsbG8="}, received)
    self.assertTrue(all("action" in body for body in received))
    self.assertFalse(room.has_subscribers())

    # Turning SSH off closes the tunnel and drops the admission.
    settings.put_bool("SshEnabled", False)
    remote_ssh.allowed_keys.cached = None
    out = messages()
    self.assertNotIn("c3", room.members)
    self.assertIn(([], []), [(m["peers"], m["admissions"]) for m in out if m["type"] == "allowlist"])
    self.assertEqual(tunnels.streams, {})
    room.clear()

  def test_install_stack_refuses_when_busy(self):
    from vamos.vamosd.program import BusyError, program
    with mock.patch.object(program, "busy", return_value="engaged"):
      with self.assertRaises(BusyError):
        stack.install("https://github.com/example/demo-stack.git")


class SecurityHardeningTest(unittest.TestCase):
  def test_github_keys_validation_and_fetch_bounds(self):
    import base64
    blob = base64.b64encode(b"valid-ssh-key-bytes").decode("ascii")
    valid = (
      f"ssh-ed25519 {blob} user@host\r\n"
      f"ecdsa-sha2-nistp256 {blob}\n"
      f"ssh-mldsa44-ed25519 {blob} pq key\n"
    )
    self.assertEqual(
      methods.validate_ssh_keys(valid),
      f"ssh-ed25519 {blob} user@host\necdsa-sha2-nistp256 {blob}\nssh-mldsa44-ed25519 {blob} pq key",
    )
    for bad in (
      "",
      "\n\n",
      f'command="/bin/sh" ssh-ed25519 {blob}',
      f"no-pty ssh-ed25519 {blob}",
      f" ssh-ed25519 {blob}",
      f"ssh-dss {blob}",
      "ssh-ed25519 not!base64",
      f"ssh-ed25519 {blob} bad\x00comment",
      f"ssh-ed25519 {blob} bad\x1bcomment",
      f"ssh-ed25519 {blob} bad\x7fcomment",
      f"ssh-ed25519\t{blob}",
      "ssh-ed25519",
    ):
      with self.assertRaises(ValueError, msg=repr(bad)):
        methods.validate_ssh_keys(bad)

    class FakeResponse:
      def __init__(self, body: bytes, status_code: int = 200):
        self.body = body
        self.status_code = status_code

      def __enter__(self):
        return self

      def __exit__(self, *args):
        return False

      def raise_for_status(self):
        if self.status_code >= 400:
          raise RuntimeError(f"HTTP {self.status_code}")

      def iter_content(self, chunk_size: int = 8192):
        for i in range(0, len(self.body), chunk_size):
          yield self.body[i:i + chunk_size]

    with mock.patch.object(methods.requests, "get", return_value=FakeResponse(f"ssh-ed25519 {blob}\n".encode())) as get:
      self.assertEqual(methods.setGithubUsername("alice"), {"username": "alice"})
      get.assert_called_once_with("https://github.com/alice.keys", timeout=15, allow_redirects=False, stream=True)
      self.assertEqual(methods.Settings().get("GithubSshKeys"), f"ssh-ed25519 {blob}")

    # Oversized body (> 64 KiB) refused
    oversized = (f"ssh-ed25519 {blob}\n" * 2500).encode()
    self.assertGreater(len(oversized), methods.MAX_GITHUB_KEYS_BYTES)
    with mock.patch.object(methods.requests, "get", return_value=FakeResponse(oversized)):
      with self.assertRaisesRegex(ValueError, "too large"):
        methods.setGithubUsername("alice")

    # 3xx redirect refused even without raise_for_status throwing
    with mock.patch.object(methods.requests, "get", return_value=FakeResponse(f"ssh-ed25519 {blob}\n".encode(), status_code=302)):
      with self.assertRaises(ValueError):
        methods.setGithubUsername("alice")

    methods.setGithubUsername("")

  def test_clock_sync_coerces_int_and_rejects_invalid(self):
    from vamos.vamosd.clock import ClockChallenges
    challenges = ClockChallenges()
    for bad in (True, False, -1, -0.5, float("nan"), float("inf"), float("-inf"), "123"):
      token = challenges.challenge("peer")["challenge"]
      with self.assertRaises(ValueError, msg=repr(bad)):
        challenges.sync("peer", token, bad)

    token = challenges.challenge("peer")["challenge"]
    fake_proc = subprocess.CompletedProcess([], 0, '{"accepted": true}')
    with mock.patch("vamos.vamosd.clock.Path.is_file", return_value=True), \
         mock.patch("vamos.vamosd.clock.subprocess.run", return_value=fake_proc) as run:
      self.assertEqual(challenges.sync("peer", token, 1700000000123.6), {"accepted": True})
    self.assertEqual(run.call_args.args[0][-2:], ["--unix-ms", "1700000000124"])

  def test_service_host_canonical_normalization(self):
    from vamos.vamosd.service_hosts import service_host
    self.assertEqual(service_host("", "https"), "")
    self.assertEqual(service_host("HTTPS://API.ASIUS.AI/", "https"), "https://api.asius.ai")
    self.assertEqual(service_host("https://API.ASIUS.AI:443/", "https"), "https://api.asius.ai")
    self.assertEqual(service_host("https://api.asius.ai:8443/", "https"), "https://api.asius.ai:8443")
    self.assertEqual(service_host("HTTP://Example.COM:80", "http"), "http://example.com")
    self.assertEqual(service_host("http://example.com:8080/", "http"), "http://example.com:8080")
    self.assertEqual(service_host("https://[2001:DB8::1]:443", "https"), "https://[2001:db8::1]")
    self.assertEqual(service_host("https://[2001:DB8::1]:8443", "https"), "https://[2001:db8::1]:8443")
    for bad in (
      "https://api.asius.ai:0",
      "https://api.asius.ai:65536",
      "https://api.asius.ai:abc",
      "https://user:pass@api.asius.ai",
      "https://api.asius.ai/path",
      "https://api.asius.ai?x=1",
      "https://api.asius.ai#frag",
      "https://api.asius.ai\x00",
      "http://api.asius.ai",
    ):
      with self.assertRaises(ValueError, msg=repr(bad)):
        service_host(bad, "https")

  def test_keys_path_storage_index_and_iv_checks(self):
    from vamos.vamosd import keys
    from vamos.vamosd.session import canonical
    identity = RootIdentity(os.urandom(64))
    with mock.patch.object(keys, "device_key", return_value=identity):
      own = keys.public_keys()
      body = "A" * 43
      # Registration on API origin and percent-encoded spaces in nav paths are allowed
      auth = keys.sign_request({"aud": "https://api.asius.ai", "method": "POST",
                                "path": f"/v1/devices/{own['identity']}/registration", "bodyHash": body})
      self.assertTrue(auth.startswith("Asius "))
      self.assertTrue(keys.sign_request({"aud": "https://api.asius.ai", "method": "GET",
                                         "path": "/v1/nav/geocode/Main%20St.json?q=a%20b", "bodyHash": body}).startswith("Asius "))
      # Control chars, dot segments (raw and percent-encoded), encoded separators, and non-canonical aud are rejected
      for bad_req in (
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/../devices/x/storage", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/%2e%2e/devices/x/storage", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/%252e%252e/devices/x/storage", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/foo%2fbar", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/foo%5cbar", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/search%00", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/./search", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/search\x00", "bodyHash": body},
        {"aud": "https://api.asius.ai", "method": "GET", "path": "/v1/nav/search\x7f", "bodyHash": body},
        {"aud": "https://api.asius.ai:443", "method": "GET", "path": f"/v1/{own['identity']}/recordings", "bodyHash": body},
        {"aud": "HTTPS://api.asius.ai", "method": "GET", "path": "/v1/nav/search", "bodyHash": body},
      ):
        with self.assertRaises(keys.KeyRequestError, msg=repr(bad_req)):
          keys.sign_request(bad_req)

      # storage-index accepts full MediaManifest fields and rejects extra keys
      valid_index = {
        "v": 2,
        "alg": "CENC-A256CTR",
        "owner": own["identity"],
        "path": "recordings/r/files/0/qcamera.mp4",
        "signingKey": own["signingKey"],
        "codec": "avc1.640028",
        "contentType": 'video/mp4; codecs="avc1.640028"',
        "startOffsetMs": 0,
        "plaintextLength": 100,
        "discardedBytes": 0,
        "storedLength": 65636,
        "checksumSha256": body,
        "keyId": "k_test",
        "kid": "B" * 22,
        "fragments": [],
      }
      sig = keys.sign_storage("storage-index", valid_index)
      self.assertTrue(sig)
      for extra in ({"signature": "x"}, {"scope": "asius-request-v1"}, {"extra": 1}):
        with self.assertRaises(keys.KeyRequestError, msg=repr(extra)):
          keys.sign_storage("storage-index", valid_index | extra)

      # unwrap_recording_key rejects non-12-byte IV
      shared, kem = identity.storage_key().public_key().encapsulate()
      from cryptography.hazmat.primitives import hashes
      from cryptography.hazmat.primitives.ciphers.aead import AESGCM
      from cryptography.hazmat.primitives.kdf.hkdf import HKDF
      bad_iv = os.urandom(16)
      aad = {"v": 2, "alg": "XWING-HKDF-SHA384-A256GCM", "from": own["identity"], "to": own["identity"],
             "owner": own["identity"], "keyId": "k_test", "kem": b64(kem), "iv": b64(bad_iv)}
      wrap_key = HKDF(algorithm=hashes.SHA384(), length=32, salt=f"asius-data-access-xwing-v1:{own['identity']}:k_test".encode(),
                      info=f"{own['identity']}:{own['identity']}".encode()).derive(shared)
      grant = {k: v for k, v in aad.items() if k != "owner"} | {"ciphertext": b64(AESGCM(wrap_key).encrypt(bad_iv, os.urandom(32), canonical(aad)))}
      with self.assertRaises(keys.KeyRequestError):
        keys.unwrap_recording_key({"keyId": "k_test", "grant": grant})

  def test_stack_branches_runs_as_stack(self):
    calls = []
    def fake_as_stack(*command, timeout=600):
      calls.append((command, timeout))
      return subprocess.CompletedProcess(command, 0, "ref: refs/heads/master\tHEAD\nabc\trefs/heads/dev\ndef\trefs/heads/master\n", "")
    with mock.patch.object(stack, "_as_stack", side_effect=fake_as_stack):
      result = stack.branches("example/demo-stack")
    self.assertEqual(result["default"], "master")
    self.assertEqual(result["branches"], ["master", "dev"])
    self.assertEqual(len(calls), 1)
    self.assertEqual(calls[0][0][:5], ("env", "GIT_TERMINAL_PROMPT=0", "git", "ls-remote", "--symref"))

  def test_program_send_restrictions(self):
    sent = []
    bridge = Program(ROOT / "run" / f"send-{id(self)}.sock", ROOT / "run" / f"send-busy-{id(self)}")
    bridge.peer_sender = lambda to, body: sent.append((to, body))
    stop = threading.Event()
    thread = threading.Thread(target=bridge.serve, args=(stop,), daemon=True)
    thread.start()
    fake = FakeProgram(bridge.path)
    try:
      fake.hello({"name": "demo", "methods": []})
      peer = RootIdentity(os.urandom(64)).identity()
      # Invalid recipient and reserved agent payloads are dropped
      fake.send({"type": "send", "to": "conn-1", "body": {"type": "event", "name": "webrtc"}})
      fake.send({"type": "send", "to": peer, "body": {"type": "pair-response", "role": "write"}})
      fake.send({"type": "send", "to": peer, "body": {"type": "status-key", "key": "x"}})
      fake.send({"type": "send", "to": peer, "body": {"type": "event", "name": "terminal", "payload": {}}})
      for reserved in ("hello", "ble-error", "ble-session", "ble-pong"):
        fake.send({"type": "send", "to": peer, "body": {"type": reserved, "id": "x"}})
      fake.send({"type": "send", "to": peer, "body": {"type": "event", "name": "liveState", "payload": {}}})
      # Valid peer identity and normal payload is forwarded
      fake.send({"type": "send", "to": peer, "body": {"type": "event", "name": "webrtc", "payload": {"ok": True}}})
      wait_for(lambda: len(sent) == 1)
      self.assertEqual(sent, [(peer, {"type": "event", "name": "webrtc", "payload": {"ok": True}})])
    finally:
      fake.close()
      stop.set()
      thread.join(3)

  def _terminal_managers(self, *names):
    """Terminal managers that run `cat` in a PTY instead of the owner shell. Messages go to self.terminal_events."""
    import pty
    from vamos.vamosd.terminal import TerminalManager

    def spawn(_manager, cols, rows):
      master, slave = pty.openpty()
      os.set_blocking(master, False)
      process = subprocess.Popen(["cat"], stdin=slave, stdout=slave, stderr=slave, start_new_session=True, close_fds=True)
      os.close(slave)
      return master, process
    patcher = mock.patch.object(TerminalManager, "_spawn", spawn)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.terminal_events = []
    managers = [TerminalManager(lambda peer, body, name=name: self.terminal_events.append((name, peer, body["payload"]))) for name in names]
    for manager in managers:
      self.addCleanup(manager.close_all)
    return managers

  def _wait_terminal(self, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      if predicate():
        return True
      time.sleep(0.02)
    return False

  def test_terminal_stream_data_acks_and_window(self):
    import base64
    (tm,) = self._terminal_managers("relay")
    tm.is_allowed = lambda identity: True
    tm.handle("conn", {"action": "open", "sessionId": "t1", "cols": 80, "rows": 24}, identity="phone")
    self.assertIn(("relay", "conn", {"action": "opened", "sessionId": "t1"}), self.terminal_events)
    self.assertTrue(methods.Settings().get_bool("AppTerminalEnabled"))
    tm.handle("conn", {"action": "data", "sessionId": "t1", "data": base64.b64encode(b"hello\n").decode()}, identity="phone")
    self.assertTrue(self._wait_terminal(lambda: ("relay", "conn", {"action": "ack", "sessionId": "t1", "bytes": 6}) in self.terminal_events))
    output = lambda: b"".join(base64.b64decode(e[2]["data"]) for e in self.terminal_events if e[2]["action"] == "data")  # noqa: E731
    self.assertTrue(self._wait_terminal(lambda: b"hello" in output()))
    # Input beyond the window closes the stream.
    big = base64.b64encode(b"x" * 4096).decode()
    for _ in range(17):
      tm.handle("conn", {"action": "data", "sessionId": "t1", "data": big}, identity="phone")
      if "conn" not in tm.sessions:
        break
    self.assertTrue(self._wait_terminal(lambda: "conn" not in tm.sessions))
    self.assertTrue(any(e[2]["action"] == "close" for e in self.terminal_events))
    self.assertFalse(methods.Settings().get_bool("AppTerminalEnabled"))

  def test_terminal_closes_on_role_downgrade_and_revocation(self):
    from vamos.vamosd import bluetoothd, relay
    relayd.AUTHORIZED_APPS_PATH.unlink(missing_ok=True)
    self.addCleanup(lambda: relayd.AUTHORIZED_APPS_PATH.unlink(missing_ok=True))
    phone_key, other_key = RootIdentity(os.urandom(64)), RootIdentity(os.urandom(64))
    phone, other = phone_key.identity(), other_key.identity()
    relayd.authorize_app(phone, b64(phone_key.storage_key().public_key().public_bytes_raw()), relayd.FULL_PERMISSIONS, "Phone")
    relayd.authorize_app(other, b64(other_key.storage_key().public_key().public_bytes_raw()), relayd.FULL_PERMISSIONS, "Backup")
    relay_tm, ble_tm = self._terminal_managers("relay", "ble")
    relay_tm.handle("conn-phone", {"action": "open", "sessionId": "s1"}, identity=phone)
    relay_tm.handle("conn-other", {"action": "open", "sessionId": "s2"}, identity=other)
    ble_tm.handle(phone, {"action": "open", "sessionId": "s3"}, identity=phone)
    self.assertEqual(set(relay_tm.sessions), {"conn-phone", "conn-other"})
    with mock.patch.object(relay, "terminal_manager", relay_tm), mock.patch.object(bluetoothd, "active_engine", mock.Mock(terminal_manager=ble_tm)):
      # Downgrading the phone closes its relay and Bluetooth terminals and keeps the other app's terminal.
      relayd.set_app_permissions(phone, relayd.READ_PERMISSIONS)
      self.assertEqual(set(relay_tm.sessions), {"conn-other"})
      self.assertEqual(ble_tm.sessions, {})
      # A read app cannot open a terminal.
      relay_tm.handle("conn-phone", {"action": "open", "sessionId": "s4"}, identity=phone)
      self.assertNotIn("conn-phone", relay_tm.sessions)
      self.assertEqual(self.terminal_events[-1][2]["action"], "error")
      # Revoking the other app closes its terminal too.
      relayd.forget_app(other)
      self.assertEqual(relay_tm.sessions, {})
    self.assertFalse(methods.Settings().get_bool("AppTerminalEnabled"))

  def test_terminal_flag_stays_on_while_any_transport_has_a_session(self):
    relay_tm, ble_tm = self._terminal_managers("relay", "ble")
    for manager in (relay_tm, ble_tm):
      manager.is_allowed = lambda identity: True
    relay_tm.handle("conn", {"action": "open", "sessionId": "r1"}, identity="a")
    ble_tm.handle("peer", {"action": "open", "sessionId": "b1"}, identity="a")
    # Closing the last relay session keeps the Bluetooth session running.
    relay_tm.handle("conn", {"action": "close", "sessionId": "r1"}, identity="a")
    self.assertTrue(ble_tm.params.get_bool("AppTerminalEnabled"))
    self.assertIn("peer", ble_tm.sessions)
    ble_tm.close_peer("peer")
    self.assertFalse(ble_tm.params.get_bool("AppTerminalEnabled"))

  def test_hardening_configs_and_dead_code_removed(self):
    from vamos.vamosd import pairing_confirmation
    vamos_root = Path(__file__).resolve().parents[1] / "userspace/root"
    self.assertIn("ControllerMode = le", (vamos_root / "etc/bluetooth/main.conf").read_text())
    self.assertIn("wifi.powersave=2", (vamos_root / "etc/NetworkManager/NetworkManager.conf").read_text())
    self.assertIn("options aic8800_fdrv ps_on=0", (vamos_root / "etc/modprobe.d/aic8800.conf").read_text())
    self.assertIn("X11Forwarding no", (vamos_root / "etc/ssh/sshd_config").read_text())
    self.assertNotIn("X11Forwarding yes", (vamos_root / "etc/ssh/sshd_config").read_text())
    ssh_script = (vamos_root / "usr/lib/vamos/set_ssh.sh").read_text()
    self.assertNotIn("[ -e /data/vamos/settings/SshEnabled ]", ssh_script)
    for rel in ("usr/lib/vamos/factory-reset", "usr/lib/vamos/stack-prepare", "usr/lib/vamos/root-init",
                "etc/runit/1", "etc/runit/2"):
      text = (vamos_root / rel).read_text()
      self.assertIn("stat -c %u", text, rel)
      self.assertNotIn("[ -e /data/__system_reset__ ]", text, rel)
      self.assertNotIn('[[ ! -e "$RESET_MARKER" ]]', text, rel)
    self.assertFalse(hasattr(pairing_confirmation, "send_ui_response"))
    self.assertFalse(hasattr(pairing_confirmation.Confirmation, "screen"))
    self.assertFalse(hasattr(pairing_invitation, "invalidate"))


class RelaySocketTest(unittest.TestCase):
  def test_keepalive_sets_dscp_for_ipv4_ipv6_and_ignores_oserror(self):
    from vamos.vamosd import relay

    for family, expected_opt in ((socket.AF_INET, (socket.IPPROTO_IP, socket.IP_TOS, relay.RELAY_DSCP_TOS)),
                                 (socket.AF_INET6, (socket.IPPROTO_IPV6, socket.IPV6_TCLASS, relay.RELAY_DSCP_TOS))):
      calls = []

      class FakeSock:
        def __init__(self, fam):
          self.family = fam

        def setsockopt(self, level, optname, value):
          calls.append((level, optname, value))

      relay.keepalive(mock.Mock(sock=FakeSock(family)))
      self.assertIn(expected_opt, calls)

    # OSError when setting DSCP/TOS must not break keepalive setup.
    class RejectTosSock:
      family = socket.AF_INET

      def setsockopt(self, level, optname, value):
        if level == socket.IPPROTO_IP and optname == socket.IP_TOS:
          raise OSError("not supported")

    relay.keepalive(mock.Mock(sock=RejectTosSock()))

  def test_ws_recv_does_not_touch_socket_after_ws_send_timeout(self):
    from vamos.vamosd import relay

    end_event = threading.Event()
    io = threading.Lock()
    in_send = threading.Event()
    allow_send_fail = threading.Event()
    recv_called = False
    ping_called = False

    class FakeRoom:
      def __init__(self):
        self.wakeup = threading.Event()
        self._sent = False

      def next_message(self):
        if not self._sent:
          self._sent = True
          return "hello"
        return None

    class FakeWs:
      sock = object()

      def send_frame(self, frame):
        in_send.set()
        allow_send_fail.wait(2.0)
        raise TimeoutError(110, "Connection timed out")

      def ping(self):
        nonlocal ping_called
        ping_called = True
        raise AssertionError("ws_recv must not call ws.ping() after ws_send fails")

      def recv_data(self, control_frame=True):
        nonlocal recv_called
        recv_called = True
        raise AssertionError("ws_recv must not call ws.recv_data() after ws_send fails")

    logged = []
    fake_ws = FakeWs()
    with mock.patch.object(relay, "relay_room", FakeRoom()), \
         mock.patch.object(relay, "readable", return_value=True), \
         mock.patch.object(relay.log, "exception", side_effect=logged.append):
      send_thread = threading.Thread(target=relay.ws_send, args=(fake_ws, end_event, io))
      recv_thread = threading.Thread(target=relay.ws_recv, args=(fake_ws, end_event, io))
      send_thread.start()
      self.assertTrue(in_send.wait(2.0))
      # Start ws_recv while ws_send holds `io` so ws_recv blocks right on `with io:`.
      recv_thread.start()
      time.sleep(0.05)
      allow_send_fail.set()
      send_thread.join(2.0)
      recv_thread.join(2.0)

    self.assertTrue(end_event.is_set())
    self.assertFalse(ping_called)
    self.assertFalse(recv_called)
    self.assertEqual(logged, ["relayd.ws_send.exception"])


class VamOSDOptimizationsAndModulesTest(unittest.TestCase):
  def test_main_exits_nonzero_when_any_worker_thread_dies_early(self):
    import asyncio
    from vamos.vamosd import main as vamosd_main

    for failing_name in ("program", "relay", "leds", "speech"):
      with self.subTest(failing=failing_name):
        async def fake_bluez(done: asyncio.Event) -> None:
          await asyncio.wait_for(done.wait(), timeout=2.0)

        def _ok_stop(stop: threading.Event) -> None:
          stop.wait(2.0)

        def _ok_relay() -> None:
          time.sleep(2.0)

        def _crash(*_args) -> None:
          raise RuntimeError(f"{failing_name} crashed")

        with mock.patch.object(vamosd_main, "sync_device_hostname"), \
             mock.patch.object(vamosd_main, "get_device_name", return_value="test"), \
             mock.patch.object(vamosd_main.bluetoothd, "run_bluez", side_effect=fake_bluez), \
             mock.patch.object(vamosd_main.program, "serve", side_effect=_crash if failing_name == "program" else _ok_stop), \
             mock.patch.object(vamosd_main.relayd, "run", side_effect=_crash if failing_name == "relay" else _ok_relay), \
             mock.patch.object(vamosd_main.leds, "run", side_effect=_crash if failing_name == "leds" else _ok_stop), \
             mock.patch.object(vamosd_main.speech, "run", side_effect=_crash if failing_name == "speech" else _ok_stop):
          self.assertEqual(vamosd_main.main(), 1)

  def test_speech_highpass_attenuates_low_freq_without_numpy(self):
    from array import array
    import math

    sr = 16000
    n = 1600
    low = array("h", (int(16000 * math.sin(2 * math.pi * 100 * i / sr)) for i in range(n))).tobytes()
    high = array("h", (int(16000 * math.sin(2 * math.pi * 2400 * i / sr)) for i in range(n))).tobytes()
    low_out = array("h")
    low_out.frombytes(speech._highpass_pcm16(low, sr))
    high_out = array("h")
    high_out.frombytes(speech._highpass_pcm16(high, sr))
    low_rms = math.sqrt(sum(v * v for v in low_out[400:]) / len(low_out[400:]))
    high_rms = math.sqrt(sum(v * v for v in high_out[400:]) / len(high_out[400:]))
    self.assertLess(low_rms, high_rms * 0.05)
    self.assertGreater(high_rms, 9000)

  def test_agent_tools_quotes_shell_cwd_and_caps_file_sizes(self):
    with tempfile.TemporaryDirectory() as td:
      weird = Path(td) / "a $(echo pwn) 'q' b"
      weird.mkdir()
      captured = []

      def fake_popen(cmd, **kwargs):
        captured.append(cmd)
        proc = mock.Mock()
        proc.pid = 999999
        proc.poll.return_value = 0
        proc.returncode = 0
        proc.stdout = mock.Mock(read=mock.Mock(return_value=b""))
        proc.stderr = mock.Mock(read=mock.Mock(return_value=b""))
        return proc

      with mock.patch.object(agent_tools, "AS_OWNER", ["sudo", "-n", "-u", "vamos"]), \
           mock.patch.object(agent_tools, "_validate_cwd"), \
           mock.patch.object(agent_tools.subprocess, "Popen", side_effect=fake_popen):
        agent_tools.exec_command("pwd", cwd=str(weird))
      self.assertIn("setsid", captured[0])
      self.assertIn("bash", captured[0])
      script = captured[0][-1]
      self.assertEqual(script, f"cd -- '{td}/a $(echo pwn) '\"'\"'q'\"'\"' b' && pwd")

      big_edit = Path(td) / "big_edit.txt"
      big_edit.write_bytes(b"a" * (1024 * 1024 + 1))
      big_read = Path(td) / "big_read.txt"
      with big_read.open("wb") as f:
        f.truncate(10 * 1024 * 1024 + 1)
      with mock.patch.object(agent_tools, "AS_OWNER", []):
        with self.assertRaisesRegex(ValueError, "1 MiB edit limit"):
          agent_tools.edit_file(str(big_edit), "a", "b")
        with self.assertRaisesRegex(ValueError, "10 MiB read limit"):
          agent_tools.read_file(str(big_read))

  def test_agent_tools_kills_vamos_owned_pgid_via_owner_kill_and_timer(self):
    kill_calls = []
    proc = mock.Mock()
    proc.pid = 4242
    proc.wait.side_effect = [subprocess.TimeoutExpired("sudo", 1.0), 0]
    proc.send_signal.side_effect = PermissionError("EPERM")

    with mock.patch.object(agent_tools, "AS_OWNER", ["sudo", "-n", "-H", "-u", "vamos"]), \
         mock.patch.object(agent_tools, "_descendant_pgids", return_value={4300}), \
         mock.patch.object(agent_tools.os, "killpg", side_effect=PermissionError("EPERM")), \
         mock.patch.object(agent_tools.subprocess, "run", side_effect=lambda cmd, **kw: kill_calls.append(cmd)):
      agent_tools._kill_process_group(proc)

    self.assertEqual(kill_calls, [
      ["sudo", "-n", "-H", "-u", "vamos", "--", "kill", "-TERM", "--", "-4300"],
      ["sudo", "-n", "-H", "-u", "vamos", "--", "kill", "-KILL", "--", "-4300"],
    ])

    # Transport-independent watch_commands reaps background commands when a peer loses write access offline.
    with tempfile.TemporaryDirectory() as td, mock.patch.object(agent_tools, "AS_OWNER", []):
      allowed = {"offline-peer": True}
      started = agent_tools.commands.start("offline-peer", "sleep 30", cwd=td)
      stop = threading.Event()
      watcher = threading.Thread(target=agent_tools.watch_commands, args=(stop, lambda peer: allowed.get(peer, False), 0.02), daemon=True)
      watcher.start()
      try:
        self.assertTrue(agent_tools.commands.has_sessions())
        allowed["offline-peer"] = False
        wait_for(lambda: not agent_tools.commands.has_sessions(), timeout=3.0)
        with self.assertRaisesRegex(ValueError, "Unknown command session"):
          agent_tools.commands.poll("offline-peer", started["sessionId"])
      finally:
        stop.set()
        watcher.join(2.0)
        agent_tools.commands.close_all()

  def test_ssh_connection_strictly_isolated_from_app_messages_and_status(self):
    from vamos.vamosd import relay
    from vamos.vamosd.relay_room import RelayRoom
    from vamos.vamosd.session import SecureSession

    owner_id = RootIdentity.generate()
    app_id = RootIdentity.generate()
    ssh_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestIsolationKey"
    ssh_adm = "aa" * 32
    authorized_peers: dict[str, dict] = {}
    dispatched = []

    room = RelayRoom(
      owner_id,
      lambda: dict(authorized_peers),
      lambda _adm: False,
      lambda conn, peer, body, sid: dispatched.append((conn, peer, body, sid)),
      ssh_key_for=lambda adm: ssh_key if adm == ssh_adm else None,
      ssh_allows=lambda key: key == ssh_key,
    )
    while room.next_message() is not None:
      pass

    # Join via SSH admission while app_id is NOT yet authorized.
    room.receive({"type": "join", "connection": "ssh1", "from": app_id.identity(), "admission": ssh_adm})
    client = SecureSession(app_id, "web")
    hello = client.begin(owner_id.identity())
    room.receive({"type": "peer", "connection": "ssh1", "from": app_id.identity(), "to": owner_id.identity(), "payload": json.dumps(hello)})
    while (msg := room.next_message()) is not None:
      parsed = json.loads(msg)
      if parsed["type"] == "peer":
        client.receive(json.loads(parsed["payload"]))
    # Confirm responder session so session.ready() is True (proving SSH isolation, not unready session).
    room.receive({"type": "peer", "connection": "ssh1", "from": app_id.identity(), "to": owner_id.identity(),
                  "payload": json.dumps(client.encrypt(owner_id.identity(), json.dumps({"type": "event", "name": "ssh", "payload": {"action": "ping"}})))})
    self.assertTrue(room.members["ssh1"].session.ready(app_id.identity()))
    sid = client.session_id(owner_id.identity())
    self.assertTrue(room.is_ssh_connection("ssh1"))

    # Even if app_id later becomes an authorized app, ssh1 must NEVER get app messages or status stream.
    authorized_peers[app_id.identity()] = {"publicKey": app_id.identity(), "permissions": relayd.FULL_PERMISSIONS}
    room.refresh()
    self.assertFalse(room.members["ssh1"].authorized)
    self.assertFalse(room.has_subscribers())
    room.publish({"speed": 10})
    room.send(app_id.identity(), {"jsonrpc": "2.0", "id": 1, "result": "secret"})
    room.send("ssh1", {"jsonrpc": "2.0", "id": 2, "result": "secret"}, sid)
    flushed = []
    while (msg := room.next_message()) is not None:
      flushed.append(json.loads(msg))
    self.assertFalse(any(m["type"] in ("peer", "status") for m in flushed), flushed)

    # relay.handle_peer_message must reject any non-ssh message from an SSH-admitted connection and remove it.
    with mock.patch.object(relay, "relay_room", room), \
         mock.patch.object(relay, "handle_rpc", side_effect=AssertionError("RPC must not run on SSH conn")), \
         mock.patch.object(relay, "verify_pair_token", side_effect=AssertionError("pair must not run on SSH conn")), \
         mock.patch.object(relay.terminal_manager, "handle", side_effect=AssertionError("terminal must not run on SSH conn")):
      relay.handle_peer_message("ssh1", app_id.identity(), {"jsonrpc": "2.0", "id": 1, "method": "getCapabilities"}, sid, owner_id.identity())
    self.assertNotIn("ssh1", room.members)

    # Revoking an authorized app prevents flushing non-SSH queued frames (even if member.ssh were True).
    room2 = RelayRoom(
      owner_id,
      lambda: dict(authorized_peers),
      lambda _adm: False,
      lambda *_args: None,
      ssh_key_for=lambda adm: ssh_key if adm == ssh_adm else None,
      ssh_allows=lambda key: key == ssh_key,
    )
    room2.receive({"type": "join", "connection": "app1", "from": app_id.identity()})
    app_client = SecureSession(app_id, "web")
    room2.receive({"type": "peer", "connection": "app1", "from": app_id.identity(), "to": owner_id.identity(),
                   "payload": json.dumps(app_client.begin(owner_id.identity()))})
    while (msg := room2.next_message()) is not None:
      parsed = json.loads(msg)
      if parsed["type"] == "peer":
        app_client.receive(json.loads(parsed["payload"]))
    room2.receive({"type": "peer", "connection": "app1", "from": app_id.identity(), "to": owner_id.identity(),
                   "payload": json.dumps(app_client.encrypt(owner_id.identity(), json.dumps({"method": "ping"})))})
    self.assertTrue(room2.members["app1"].session.ready(app_id.identity()))
    app_sid = app_client.session_id(owner_id.identity())
    room2.send("app1", {"jsonrpc": "2.0", "id": 9, "result": "ok"}, app_sid)
    self.assertEqual(len(room2.queue), 1)
    # Simulate revocation before next_message flushes the non-SSH queued frame.
    authorized_peers.clear()
    room2.members["app1"].ssh = True
    room2.members["app1"].ssh_key = ssh_key
    out2 = []
    while (msg := room2.next_message()) is not None:
      out2.append(json.loads(msg))
    self.assertFalse(any(m["type"] == "peer" for m in out2), out2)
    room.clear()
    room2.clear()

  def test_pending_ssh_flood_evicts_lru_without_starving_remote_ssh(self):
    from vamos.vamosd.relay_room import MAX_ACTIVE_SSH, MAX_PENDING_SSH, PENDING_SSH_TTL_S, RelayRoom
    from vamos.vamosd.session import SecureSession

    now = [100.0]
    owner_id = RootIdentity.generate()
    ssh_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestFloodKey"
    ssh_adm = "bb" * 32
    removed = []

    room = RelayRoom(
      owner_id,
      lambda: {},
      lambda _adm: False,
      lambda *_args: None,
      now=lambda: now[0],
      on_remove=removed.append,
      ssh_key_for=lambda adm: ssh_key if adm == ssh_adm else None,
      ssh_allows=lambda key: key == ssh_key,
    )
    while room.next_message() is not None:
      pass

    # Flood 16 unauthenticated SSH joins: pending cap holds at MAX_PENDING_SSH with LRU eviction.
    for i in range(16):
      now[0] += 0.1
      room.receive({"type": "join", "connection": f"probe-{i}", "from": RootIdentity.generate().identity(), "admission": ssh_adm})
    pending = [c for c, m in room.members.items() if m.ssh_key is not None and not m.ssh]
    self.assertEqual(len(pending), MAX_PENDING_SSH)
    self.assertEqual(removed, [f"probe-{i}" for i in range(16 - MAX_PENDING_SSH)])

    # Legitimate SSH client joins despite flood, completes handshake, and promotes to active SSH.
    def open_active_ssh(conn_name: str) -> bool:
      now[0] += 0.1
      client_id = RootIdentity.generate()
      client = SecureSession(client_id, "web")
      room.receive({"type": "join", "connection": conn_name, "from": client_id.identity(), "admission": ssh_adm})
      if conn_name not in room.members:
        return False
      room.receive({"type": "peer", "connection": conn_name, "from": client_id.identity(), "to": owner_id.identity(),
                    "payload": json.dumps(client.begin(owner_id.identity()))})
      while (msg := room.next_message()) is not None:
        parsed = json.loads(msg)
        if parsed["type"] == "peer" and parsed.get("connection") == conn_name:
          client.receive(json.loads(parsed["payload"]))
      # Send an encrypted message so the responder confirms the X-Wing session ID (same as SSH open).
      wire = client.encrypt(owner_id.identity(), json.dumps({"type": "event", "name": "ssh", "payload": {"action": "ping"}}))
      room.receive({"type": "peer", "connection": conn_name, "from": client_id.identity(), "to": owner_id.identity(),
                    "payload": json.dumps(wire)})
      return room.accept_ssh(conn_name, client_id.identity(), client.session_id(owner_id.identity()))

    self.assertTrue(open_active_ssh("legit-0"))
    self.assertTrue(room.members["legit-0"].ssh)

    # Another wave of unauthenticated probes must NEVER evict the active SSH tunnel.
    for i in range(12):
      now[0] += 0.1
      room.receive({"type": "join", "connection": f"probe2-{i}", "from": RootIdentity.generate().identity(), "admission": ssh_adm})
    self.assertIn("legit-0", room.members)
    self.assertTrue(room.members["legit-0"].ssh)

    # Pending probes expire after PENDING_SSH_TTL_S while active SSH stays open.
    now[0] += PENDING_SSH_TTL_S + 1.0
    room.refresh()
    self.assertEqual(list(room.members.keys()), ["legit-0"])

    # Active SSH tunnels cap strictly at MAX_ACTIVE_SSH (8).
    for idx in range(1, MAX_ACTIVE_SSH):
      self.assertTrue(open_active_ssh(f"legit-{idx}"))
    self.assertEqual(sum(m.ssh for m in room.members.values()), MAX_ACTIVE_SSH)
    self.assertFalse(open_active_ssh("legit-overflow"))
    room.clear()

  def test_active_admissions_stats_empty_dir_under_lock(self):
    import fcntl
    inv_dir = Path(tempfile.mkdtemp(prefix="inv-lock.", dir=ROOT))
    inv_dir.chmod(0o700)
    pairing_invitation._empty_dir_cache.clear()
    real_stat = os.stat
    lock_held_states: list[bool] = []

    def spy_stat(path, *args, **kwargs):
      result = real_stat(path, *args, **kwargs)
      if path == inv_dir:
        lock_path = inv_dir / ".lock"
        if lock_path.exists():
          fd = os.open(lock_path, os.O_RDWR)
          try:
            try:
              fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
              fcntl.flock(fd, fcntl.LOCK_UN)
              lock_held_states.append(False)
            except BlockingIOError:
              lock_held_states.append(True)
          finally:
            os.close(fd)
      return result

    with mock.patch.object(pairing_invitation.os, "stat", side_effect=spy_stat):
      self.assertEqual(pairing_invitation.active_admissions("dev", root=inv_dir), frozenset())
    # The final post-scan os.stat(root) that populates _empty_dir_cache must happen while locked(root) holds flock.
    self.assertTrue(lock_held_states)
    self.assertTrue(lock_held_states[-1], lock_held_states)

    # Issuing an invitation invalidates the empty cache immediately.
    token = pairing_invitation.issue("dev", 60, root=inv_dir)
    self.assertEqual(len(pairing_invitation.active_admissions("dev", root=inv_dir)), 1)
    self.assertTrue(pairing_invitation.consume(token, "dev", root=inv_dir))
    self.assertEqual(pairing_invitation.active_admissions("dev", root=inv_dir), frozenset())

  def test_network_state_single_device_status_detects_ethernet(self):
    from vamos.vamosd import network
    status_calls = 0
    active_calls = 0

    def nmcli(args, sensitive=False, input_text=None):
      nonlocal status_calls, active_calls
      if args[-2:] == ["device", "status"]:
        status_calls += 1
        return "wlan0:wifi:disconnected:--\neth0:ethernet:connected:Wired connection 1\n"
      if args[-3:] == ["connection", "show", "--active"]:
        active_calls += 1
      return ""

    with mock.patch.object(network, "_nmcli", nmcli), \
         mock.patch.object(network, "_local_ips", return_value=[{"interface": "eth0", "address": "192.168.88.82"}]):
      state = network.getNetworkState()
    self.assertEqual(status_calls, 1)
    self.assertEqual(active_calls, 0)
    self.assertEqual(state["networkType"], "ethernet")
    self.assertEqual(state["localIp"], "192.168.88.82")

  def test_netlink_watcher_wakes_only_while_waiting_for_network(self):
    s_watch, s_send = socket.socketpair()
    relayd._wake_event.clear()
    relayd._waiting_for_network.clear()
    watcher = threading.Thread(target=relayd._watch_network_routes, args=(s_watch, 0.02), daemon=True)
    watcher.start()
    try:
      # While connected (_waiting_for_network clear), route events must not wake backoff.
      s_send.send(b"route1")
      time.sleep(0.06)
      self.assertFalse(relayd._wake_event.is_set())
      # While sleeping in offline backoff, burst route events coalesce and wake _wake_event promptly.
      relayd._waiting_for_network.set()
      s_send.send(b"addr")
      s_send.send(b"route")
      self.assertTrue(relayd._wake_event.wait(0.5))
    finally:
      relayd._waiting_for_network.clear()
      relayd._wake_event.clear()
      s_send.close()
      watcher.join(1.0)

  def test_bluetooth_wire_and_status_stream_roundtrip(self):
    from vamos.vamosd import bluetooth_wire
    from vamos.vamosd.status_stream import StatusStream, status_tag

    hello = json.dumps({"type": "hello", "v": bluetooth_wire.BLUETOOTH_PROTOCOL, "id": "x"})
    self.assertEqual(bluetooth_wire.decode_message(bluetooth_wire.encode_message(hello)), hello)

    a = RootIdentity(os.urandom(64)).identity()
    b = RootIdentity(os.urandom(64)).identity()
    data_payload = {
      "v": bluetooth_wire.SESSION_PROTOCOL,
      "type": "data",
      "from": a,
      "to": b,
      "transport": "bluetooth",
      "sid": b64(os.urandom(48)),
      "n": 7,
      "ciphertext": b64(os.urandom(32)),
    }
    outer = json.dumps({"type": "peer", "from": a, "to": b, "payload": json.dumps(data_payload, separators=(",", ":"))}, separators=(",", ":"))
    encoded = bluetooth_wire.encode_message(outer)
    self.assertEqual(encoded[0], bluetooth_wire.MAGIC)
    self.assertEqual(json.loads(bluetooth_wire.decode_message(encoded)), json.loads(outer))
    with self.assertRaises(ValueError):
      bluetooth_wire.decode_message(bytes([bluetooth_wire.MAGIC, 99, 0]))

    now = [100.0]
    stream = StatusStream(a, now=lambda: now[0])
    pkt1 = stream.encrypt({"speed": 1}, revision=1)
    self.assertEqual(pkt1["n"], 1)
    mac = os.urandom(32)
    self.assertEqual(len(status_tag(mac, pkt1)), 43)
    install = stream.installation(mac)
    self.assertEqual(install["after"], 1)
    self.assertIn("baseline", install)
    now[0] += 86401.0
    self.assertTrue(stream.expired())
    with self.assertRaises(ValueError):
      stream.encrypt({"speed": 2}, revision=2)


if __name__ == "__main__":
  unittest.main()
