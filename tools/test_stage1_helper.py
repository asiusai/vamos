import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "userspace/root/usr/lib/vamos/stage1.py"
spec = importlib.util.spec_from_file_location("stage1_helper", HELPER)
stage1 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage1)


class Stage1HelperTests(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    package = Path(self.temporary.name) / "fakesteps"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "good.py").write_text("calls = []\ndef main(argv):\n  calls.append(argv)\n  print('step output')\n  return 0\n")
    (package / "bad.py").write_text("def main(argv):\n  return 3\n")
    (package / "exits.py").write_text("def main(argv):\n  raise SystemExit('message for the console')\n")
    (package / "raises.py").write_text("def main(argv):\n  raise RuntimeError('broken step')\n")
    (package / "none.py").write_text("def main(argv):\n  return None\n")
    sys.path.insert(0, self.temporary.name)
    self.addCleanup(sys.path.remove, self.temporary.name)
    self.addCleanup(lambda: [sys.modules.pop(name) for name in list(sys.modules) if name.startswith("fakesteps")])
    self.steps = {"good": ("fakesteps.good", ["a", "b"]), "bad": ("fakesteps.bad", []), "exits": ("fakesteps.exits", []),
                  "raises": ("fakesteps.raises", []), "none": ("fakesteps.none", []), "missing": ("fakesteps.absent", [])}

  def test_steps_report_their_result(self):
    results = {name: stage1.run_step(name, self.steps) for name in (*self.steps, "unknown")}
    self.assertEqual(results, {"good": 0, "bad": 3, "exits": 1, "raises": 1, "none": 0, "missing": 1, "unknown": 2})
    self.assertEqual(sys.modules["fakesteps.good"].calls, [["a", "b"]])

  def test_serves_one_status_line_for_each_step_until_the_input_closes(self):
    command_read, command_write = os.pipe()
    reply_read, reply_write = os.pipe()
    os.write(command_write, b"good\n\nbad\nunknown\ngood\n")
    os.close(command_write)
    stage1.serve(command_read, reply_write, self.steps)
    os.close(reply_write)
    self.assertEqual(os.read(reply_read, 4096), b"ok\nfail 3\nfail 2\nok\n")
    self.assertEqual(len(sys.modules["fakesteps.good"].calls), 2)

  def test_a_step_that_cannot_load_does_not_stop_the_helper(self):
    command_read, command_write = os.pipe()
    reply_read, reply_write = os.pipe()
    os.write(command_write, b"missing\ngood\n")
    os.close(command_write)
    stage1.serve(command_read, reply_write, self.steps)
    self.assertEqual(os.read(reply_read, 4096), b"fail 1\nok\n")

  def test_shell_protocol_keeps_step_output_off_the_reply_pipe(self):
    # The same calls as runit stage 1: a coprocess, one line out, one line back.
    script = textwrap.dedent(f"""
      coproc STAGE1 {{ exec {sys.executable} -c 'import sys; sys.path.insert(0, "{self.temporary.name}")
      import importlib.util
      spec = importlib.util.spec_from_file_location("stage1_helper", "{HELPER}")
      helper = importlib.util.module_from_spec(spec); spec.loader.exec_module(helper)
      helper.STEPS.clear(); helper.STEPS.update({{"good": ("fakesteps.good", []), "bad": ("fakesteps.bad", [])}})
      raise SystemExit(helper.main())'; }}
      step() {{ echo "$1" >&"${{STAGE1[1]}}" && read -r reply <&"${{STAGE1[0]}}" && [ "$reply" = ok ]; }}
      step good && echo good-passed
      step bad || echo bad-failed
      step good && echo good-again
      exec {{STAGE1[1]}}>&-
      wait "$STAGE1_PID"; echo "helper-exit $?"
    """)
    run = subprocess.run(["bash", "--posix", "-c", script], capture_output=True, text=True, timeout=30)
    self.assertEqual(run.stdout.split(), ["good-passed", "bad-failed", "good-again", "helper-exit", "0"], run.stderr)
    self.assertEqual(run.stderr.count("step output"), 2)

  def test_real_steps_name_modules_with_a_main_function(self):
    library = ROOT / "userspace/root/usr/lib/vamos"
    for module, _ in stage1.STEPS.values():
      source = (library / (module.split(".")[1] + ".py")).read_text()
      self.assertRegex(source, r"(?m)^def main\(argv")

  def test_stack_overlay_closes_descriptors_on_error_and_exit(self):
    from unittest import mock

    overlay_spec = importlib.util.spec_from_file_location("vamos_stack_overlay", ROOT / "userspace/root/usr/lib/vamos/stack_overlay.py")
    overlay = importlib.util.module_from_spec(overlay_spec)
    overlay_spec.loader.exec_module(overlay)

    root = Path(self.temporary.name) / "overlay-data"
    for rel in ("safe_staging/upper", "safe_staging/metadata", "safe_staging/merged", "openpilot"):
      (root / rel).mkdir(parents=True)

    uid = os.getuid()
    closed = []
    real_close = os.close

    def track_close(fd: int) -> None:
      closed.append(fd)
      real_close(fd)

    with mock.patch.object(overlay.pwd, "getpwnam", return_value=mock.Mock(pw_uid=uid)), \
         mock.patch.object(overlay, "_open", side_effect=lambda parent, name, _uid, path=True: os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=parent)), \
         mock.patch.object(overlay, "_fs_type", return_value=0), \
         mock.patch.object(overlay._libc, "mount", return_value=-1), \
         mock.patch.object(overlay.os, "close", side_effect=track_close):
      with overlay.Staging(str(root)) as staging:
        with self.assertRaises(overlay.OverlayError):
          staging.mount("openpilot")
    # 1 mounted() fd + 4 mount() fds (lower/upper/work/merged) + 2 Staging fds (data/staging) = 7 closes
    self.assertEqual(len(closed), 7)

  def test_boot_setup_preserves_vscode_server_while_cleaning_data_tmp(self):
    from unittest import mock

    setup_spec = importlib.util.spec_from_file_location("vamos_boot_setup", ROOT / "userspace/root/usr/lib/vamos/boot_setup.py")
    boot_setup = importlib.util.module_from_spec(setup_spec)
    setup_spec.loader.exec_module(boot_setup)

    base = Path(self.temporary.name) / "fs"
    data = base / "data"
    home = base / "home/vamos"
    (data / "tmp/vscode-server/bin").mkdir(parents=True)
    keep = data / "tmp/vscode-server/bin/server"
    keep.write_text("ok")
    junk = data / "tmp/stale-file"
    junk.write_text("bye")
    (data / "tmp/stale-dir").mkdir()
    (data / "tmp/stale-dir/a").write_text("bye")
    home.mkdir(parents=True)
    marker = base / "run/stack-prepared"
    marker.parent.mkdir(parents=True)

    uid, gid = os.getuid(), os.getgid()
    fake_pw = mock.Mock(pw_uid=uid)
    fake_gr = mock.Mock(gr_gid=gid)
    orig_path = boot_setup.Path

    def mapped_path(arg):
      if arg == "/data":
        return data
      if arg == "/home/vamos":
        return home
      return orig_path(arg)

    with mock.patch.object(boot_setup, "Path", side_effect=mapped_path), \
         mock.patch.object(boot_setup, "UID_MIGRATED_STAMP", data / "vamos/.uid-migrated"), \
         mock.patch.object(boot_setup, "STACK_PREPARED_MARKER", marker), \
         mock.patch.object(boot_setup.pwd, "getpwnam", return_value=fake_pw), \
         mock.patch.object(boot_setup.grp, "getgrnam", return_value=fake_gr), \
         mock.patch.object(boot_setup.os, "chown"), \
         mock.patch.object(boot_setup.os, "lchown"), \
         mock.patch.object(boot_setup.os, "chmod"), \
         mock.patch.object(boot_setup.os.path, "ismount", return_value=False):
      boot_setup.data_dirs()

    self.assertTrue(keep.is_file())
    self.assertFalse(junk.exists())
    self.assertFalse((data / "tmp/stale-dir").exists())
    self.assertEqual(os.readlink(home / ".vscode-server"), "/data/tmp/vscode-server")


if __name__ == "__main__":
  unittest.main()
