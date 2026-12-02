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


if __name__ == "__main__":
  unittest.main()
