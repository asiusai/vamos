"""vamos-agent: program socket, busy lock, method routing, live state, and software install. Runs on the host."""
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

ROOT = Path(tempfile.mkdtemp(prefix="vamos-agent-test."))
os.environ["VAMOS_DATA"] = str(ROOT / "data")
os.environ["VAMOS_AGENT_RUN"] = str(ROOT / "run")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "userspace/root/usr/lib"))

from vamos.agent import leds, methods, software, speech  # noqa: E402
from vamos.agent.program import Program  # noqa: E402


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
    self.patch = mock.patch.multiple("vamos.agent.methods", program=self.bridge)
    self.patch.start()
    self.patches = [mock.patch("vamos.agent.software.program", self.bridge), mock.patch("vamos.agent.pairing_mode.program", self.bridge)]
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
    self.fake.send({"type": "hello", "name": "demo", "version": "1", "methods": ["startStream", "getParams"]})
    wait_for(lambda: self.bridge.provides("startStream"))
    reply = {}

    def call():
      reply.update(methods.route("app", "relay", {"jsonrpc": "2.0", "id": 9, "method": "startStream", "params": {"sdp": "x"}}))
    caller = threading.Thread(target=call)
    caller.start()
    message = self.fake.receive()
    self.assertEqual((message["type"], message["method"], message["sender"], message["params"]), ("call", "startStream", "app", {"sdp": "x"}))
    self.fake.send({"type": "result", "id": message["id"], "result": {"ok": True}})
    caller.join(3)
    self.assertEqual(reply["result"], {"ok": True})
    self.assertEqual(methods.getCapabilities()["program"]["methods"], ["getParams", "startStream"])

  def test_program_error_code(self):
    self.fake.send({"type": "hello", "name": "demo", "methods": ["boom"]})
    wait_for(lambda: self.bridge.provides("boom"))
    out = {}
    caller = threading.Thread(target=lambda: out.update(methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "boom"})))
    caller.start()
    message = self.fake.receive()
    self.fake.send({"type": "result", "id": message["id"], "error": {"code": -32050, "message": "nope"}})
    caller.join(3)
    self.assertEqual(out["error"], {"code": -32050, "message": "nope"})

  def test_busy_lock(self):
    self.fake.send({"type": "busy", "busy": True, "reason": "engaged"})
    wait_for(lambda: self.bridge.busy() == "engaged")
    self.assertEqual(self.bridge.busy_path.read_text(), "engaged")
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "getPairingUrl"})
    self.assertEqual(reply["error"], {"code": -32001, "message": "Device is busy: engaged"})
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 2, "method": "uninstallSoftware"})
    self.assertEqual(reply["error"]["code"], -32001)
    self.fake.close()
    wait_for(lambda: self.bridge.busy() is None and not self.bridge.busy_path.exists())

  def test_state_leds_and_params(self):
    self.fake.send({"type": "hello", "name": "demo", "methods": ["getParams"]})
    self.fake.send({"type": "state", "state": {"services": {"a": 1}, "params": {"IsMetric": True}}})
    self.fake.send({"type": "leds", "colors": [[255, 0, 0]] * 8})
    wait_for(lambda: self.bridge.leds() is not None and self.bridge.state())
    snapshot = methods.live_snapshot()
    self.assertEqual(snapshot["services"], {"a": 1})
    self.assertEqual(snapshot["program"]["name"], "demo")
    self.assertTrue(snapshot["params"]["IsMetric"])
    self.assertIn("SshEnabled", snapshot["params"])
    self.assertIsNone(snapshot["busy"])
    channels = leds.system_channels(10., 0., False, None, self.bridge.leds(), True)
    self.assertEqual(channels[2][:3], [255., 0., 0.])
    self.assertEqual(len(channels[2]) + len(channels[3]), 24)
    # Pairing overrides the program.
    self.assertNotEqual(leds.system_channels(10., 0., True, None, self.bridge.leds(), True), channels)

    out = {}
    caller = threading.Thread(target=lambda: out.update(methods.route("app", "relay", {"jsonrpc": "2.0", "id": 3, "method": "getParams",
                                                                                         "params": {"names": ["IsMetric", "SshEnabled"]}})))
    caller.start()
    message = self.fake.receive()
    while message.get("type") != "call":
      message = self.fake.receive()
    self.assertEqual(message["params"], {"names": ["IsMetric"]})
    self.fake.send({"type": "result", "id": message["id"], "result": {"IsMetric": True}})
    caller.join(3)
    self.assertEqual(out["result"], {"IsMetric": True, "SshEnabled": False})

  def test_button_events(self):
    self.fake.send({"type": "subscribe", "events": ["button"]})
    wait_for(lambda: "button" in (self.bridge.current().events if self.bridge.current() else ()))
    self.bridge.emit("button", {"action": "press", "started": 1.5})
    self.assertEqual(self.fake.receive(), {"type": "button", "action": "press", "started": 1.5})


class RouteTest(unittest.TestCase):
  def test_unknown_method(self):
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "getMessage", "params": {}})
    self.assertEqual(reply["error"]["code"], -32601)

  def test_save_params_blocks_unknown_agent_keys(self):
    reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "saveParams",
                                           "params": {"params_to_update": {"SshEnabled": True, "DeviceName": "x"}}})
    self.assertEqual(reply["result"], {"SshEnabled": "ok", "DeviceName": "error: blocked"})
    self.assertTrue(methods.Settings().get_bool("SshEnabled"))


class FramingTest(unittest.TestCase):
  def test_interleaved_messages_reassemble(self):
    from vamos.agent.bluetoothd import FrameAssembler, FrameError, encode_frames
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
  def test_proof_names_only_asius_terms(self):
    import base64
    import secrets
    from vamos.agent.pqc import RootIdentity
    key = RootIdentity(secrets.token_bytes(64))
    with mock.patch("vamos.agent.relayd.get_device_private_key", return_value=key), \
         mock.patch("vamos.agent.methods.get_device_identity", return_value=key.identity()):
      reply = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 1, "method": "getServiceRegistration",
                                             "params": {"challenge": "a" * 64, "terms": methods.SERVICE_TERMS}})
      body = reply["result"].split(".")[1]
      payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
      self.assertEqual({k: payload[k] for k in ("type", "aud", "device", "terms")},
                       {"type": "service-registration", "aud": "asius-services", "device": key.identity(), "terms": methods.SERVICE_TERMS})
      self.assertNotIn("openpilotTerms", payload)
      old = methods.route("app", "relay", {"jsonrpc": "2.0", "id": 2, "method": "getServiceRegistration", "params": {"challenge": "a" * 64, "terms": "2026-10-22"}})
      self.assertIn("terms changed", old["error"]["message"])


class SoftwareTest(unittest.TestCase):
  def setUp(self):
    self.data = Path(tempfile.mkdtemp(prefix="data.", dir=ROOT))
    self.patches = [
      mock.patch.object(software, "DATA", self.data),
      mock.patch.object(software, "LAUNCH", self.data / "launch.sh"),
      mock.patch.object(software, "SOFTWARE_PATH", self.data / "software.json"),
      mock.patch.object(software, "_normalize_url", lambda url: url),
      mock.patch.object(software, "_sv", lambda action: None),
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
      software.install(self.repository("tool", launch=False))
    self.assertEqual(list(self.data.iterdir()), [])
    self.assertEqual(software.state()["install"]["state"], "failed")

  def test_install_and_uninstall(self):
    record = software.install(self.repository("robot", launch=True), "main")
    self.assertEqual(record["path"], str(self.data / "robot"))
    self.assertEqual((self.data / "launch.sh").read_text(), "#!/bin/sh\necho started\n")
    self.assertTrue(os.access(self.data / "launch.sh", os.X_OK))
    self.assertEqual(software.installed()["branch"], "main")
    with self.assertRaisesRegex(RuntimeError, "already installed"):
      software.install(self.repository("other", launch=True))
    real_run = subprocess.run
    with mock.patch.object(software.subprocess, "run") as run:
      run.side_effect = lambda command, **kwargs: real_run(command[2:], check=True)
      self.assertEqual(software.uninstall()["removed"], str(self.data / "robot"))
    self.assertFalse((self.data / "robot").exists())
    self.assertFalse((self.data / "launch.sh").exists())
    self.assertIsNone(software.installed())

  def test_names(self):
    self.assertEqual(software.repo_name("https://github.com/asiusai/openpilot.git"), "openpilot")
    for name in ("https://x/vamos", "https://x/media", "https://x/.hidden"):
      with self.assertRaises(ValueError):
        software.repo_name(name)


class UrlTest(unittest.TestCase):
  def test_normalize(self):
    self.assertEqual(software._normalize_url("asiusai/robot"), "https://github.com/asiusai/robot")
    self.assertEqual(software._normalize_url("https://gitlab.com/a/b.git"), "https://gitlab.com/a/b.git")
    for bad in ("http://x/y", "file:///etc", "https://x/../y", "git@github.com:a/b", "https://x/y;rm"):
      with self.assertRaises(ValueError):
        software._normalize_url(bad)


if __name__ == "__main__":
  unittest.main()
