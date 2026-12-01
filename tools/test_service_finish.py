"""Exercise restart backoff and deliberate stops with a real runsv supervisor."""
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HELPER = Path(os.environ.get('VAMOS_FINISH_HELPER',
              str(Path(__file__).resolve().parents[1] / 'userspace/root/usr/lib/vamos/service-finish')))


@unittest.skipUnless(shutil.which('runsv') and shutil.which('sv'), 'requires runit')
class TestServiceFinish(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.service = Path(self.temp.name)
    (self.service / 'run').write_text('''#!/usr/bin/python3
import time
from pathlib import Path
with open('starts', 'a') as f:
  f.write(str(time.monotonic()) + '\\n')
if Path('fail').exists():
  raise SystemExit(1)
while True:
  time.sleep(60)
''')
    (self.service / 'finish').write_text('#!/bin/sh\nexec ' + shlex.quote(str(HELPER)) + '\n')
    for name in ('run', 'finish'):
      (self.service / name).chmod(0o755)
    self.supervisor = subprocess.Popen(['runsv', str(self.service)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    self.wait_for(lambda: len(self.starts()) == 1)
    # Avoid runsv's own one-second minimum service runtime in stop assertions.
    time.sleep(1.05)

  def tearDown(self):
    self.command('exit')
    try:
      self.supervisor.wait(timeout=8)
    finally:
      if self.supervisor.poll() is None:
        self.supervisor.kill()
        self.supervisor.wait()
      self.temp.cleanup()

  def command(self, command):
    return subprocess.run(['sv', command, str(self.service)], capture_output=True, text=True)

  def starts(self):
    path = self.service / 'starts'
    return [float(x) for x in path.read_text().splitlines()] if path.exists() else []

  def wait_for(self, condition, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      if condition():
        return
      time.sleep(0.02)
    self.fail('supervisor did not reach expected state')

  def status(self):
    return self.command('status').stdout

  def test_requested_stop_has_no_restart_delay(self):
    start = time.monotonic()
    self.command('down')
    self.wait_for(lambda: self.status().startswith('down:'), timeout=2)
    self.assertLess(time.monotonic() - start, 1.5)
    self.assertEqual(len(self.starts()), 1)

  def test_supervisor_exit_has_no_restart_delay(self):
    start = time.monotonic()
    self.command('exit')
    self.supervisor.wait(timeout=2)
    self.assertLess(time.monotonic() - start, 1.5)

  def test_unexpected_exit_keeps_five_second_backoff(self):
    start = time.monotonic()
    # term keeps the requested state up, unlike down or exit.
    self.command('term')
    self.wait_for(lambda: len(self.starts()) == 2)
    self.assertGreaterEqual(self.starts()[1] - start, 5)

  def test_stop_cancels_an_existing_backoff(self):
    self.command('term')
    self.wait_for(lambda: self.status().startswith('finish:'))
    time.sleep(0.2)
    start = time.monotonic()
    self.command('down')
    self.wait_for(lambda: self.status().startswith('down:'), timeout=2)
    self.assertLess(time.monotonic() - start, 1.5)
    self.assertEqual(len(self.starts()), 1)

  def test_repeated_failures_keep_backoff(self):
    (self.service / 'fail').touch()
    self.command('term')
    self.wait_for(lambda: len(self.starts()) == 3, timeout=14)
    starts = self.starts()
    self.assertGreaterEqual(starts[2] - starts[1], 5)


if __name__ == '__main__':
  unittest.main()
