import hashlib
import importlib.util
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("download_source", Path(__file__).parent / "build/download_source.py")
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)


class DownloadSourceTests(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name)
    self.source = self.root / "source"
    subprocess.run(["git", "init", "-q", "-b", "master", str(self.source)], check=True)
    self.git("config", "user.name", "Source test")
    self.git("config", "user.email", "source-test@example.invalid")
    self.git("lfs", "install", "--local")
    self.git("lfs", "track", "*.bin")
    (self.source / "model.bin").write_bytes(bytes(range(256)) * 8)
    (self.source / "skipped.bin").write_bytes(b"a model that a Dragon does not use" * 64)
    (self.source / "SConstruct").write_text("# source build\n")
    (self.source / "launch_openpilot.sh").write_text("#!/bin/sh\n")
    # openpilot's LFS client and its device selection, with stock Git LFS underneath
    (self.source / "lfs.py").write_text(
      'import subprocess, sys\n'
      'if sys.argv[1:] == ["ls-files"]:\n'
      '  for line in subprocess.check_output(["git", "lfs", "ls-files", "--long"], text=True).splitlines():\n'
      '    oid, _, name = line.split(" ", 2)\n'
      '    print(oid, name)\n'
      '  sys.exit()\n'
      'subprocess.run(["git", "lfs", "install", "--local"], check=True)\n'
      'if sys.argv[1:] == ["pull"]: subprocess.run(["git", "lfs", "pull"], check=True)\n')
    (self.source / "tools").mkdir()
    (self.source / "tools/lfs.sh").write_text('#!/bin/sh\ncd "$(dirname "$0")/.."\n'
                                            '[ "$LFS_DEVICE" = asius ] && git config --local lfs.fetchexclude skipped.bin\nexec python3 lfs.py "$@"\n')
    (self.source / "tools/lfs.sh").chmod(0o755)
    self.git("add", ".")
    self.git("commit", "-qm", "Source")
    dependency = self.root / "dependency"
    subprocess.run(["git", "clone", "-q", str(self.source), str(dependency)], check=True)
    self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", dependency.as_uri(), "dependency")
    self.git("commit", "-qam", "Pin dependency")
    self.commit = subprocess.check_output(["git", "-C", str(self.source), "rev-parse", "HEAD"], text=True).strip()
    self.output = self.root / "output/source.tar.xz"
    self.environment = patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"})
    self.environment.start()
    self.addCleanup(self.environment.stop)

  def git(self, *arguments):
    return subprocess.run(["git", "-C", str(self.source), *arguments], check=True)

  def test_roundtrip_keeps_source_pins_and_one_valid_lfs_copy(self):
    source.fetch_source(self.output, self.source.as_uri())
    restored = self.root / "restored"
    restored.mkdir()
    with tarfile.open(self.output) as archive:
      archive.extractall(restored, filter="fully_trusted")
    self.assertEqual(source.validate_checkout(restored), self.commit)
    branch = subprocess.check_output(["git", "-C", str(restored), "branch", "--show-current"], text=True).strip()
    self.assertEqual(branch, "master")
    for path in (restored, restored / "dependency"):
      shallow = subprocess.check_output(["git", "-C", str(path), "rev-parse", "--is-shallow-repository"], text=True).strip()
      self.assertEqual(shallow, "true")
      oid = subprocess.check_output(["git", "-C", str(path), "lfs", "ls-files", "--long"], text=True).split()[0]
      store = Path(subprocess.check_output(["git", "-C", str(path), "rev-parse", "--path-format=absolute",
                                           "--git-path", "lfs/objects"], text=True).strip())
      cached = store / oid[:2] / oid[2:4] / oid
      self.assertTrue((path / "model.bin").samefile(cached))
    # A Dragon skips this file: it stays a pointer, without an object in the payload
    self.assertTrue((restored / "skipped.bin").read_bytes().startswith(source.POINTER))
    oid = hashlib.sha256((self.source / "skipped.bin").read_bytes()).hexdigest()
    self.assertFalse(list(restored.glob(f".git/lfs/objects/*/*/{oid}")))

  def test_factory_reset_preserves_current_commit_and_branch(self):
    self.git("update-ref", "refs/remotes/origin/master", self.commit)
    self.git("checkout", "-qb", "experiment")
    (self.source / "private.txt").write_text("local experiment")
    self.git("add", "private.txt")
    self.git("commit", "-qm", "Experiment")
    (self.source / "launch_openpilot.sh").write_text("local edit")
    (self.source / "untracked").touch()
    (self.source / "dependency/SConstruct").write_text("changed submodule")
    self.git("config", "example.access", "local setting")

    self.git("remote", "add", "origin", "https://github.com/asiusai/openpilot.git")
    self.git("branch", "--set-upstream-to", "origin/master")
    current = subprocess.check_output(["git", "-C", self.source, "rev-parse", "HEAD"], text=True).strip()
    helper = Path(__file__).parents[1] / "userspace/root/usr/lib/vamos/reset_checkout.py"
    for branch in ("experiment", ""):
      with self.subTest(branch=branch):
        if not branch:
          self.git("checkout", "--detach")
        restored = self.root / (branch or "detached")
        subprocess.run(["python3", "-I", helper, self.source, restored], check=True)

        def read(*args):
          return subprocess.check_output(["git", "-C", restored, *args], text=True).strip()

        self.assertEqual(read("rev-parse", "HEAD"), current)
        self.assertEqual(read("rev-parse", "HEAD^"), self.commit)
        self.assertEqual(read("branch", "--show-current"), branch)
        if branch:
          self.assertEqual(read("rev-parse", "@{upstream}"), self.commit)
        self.assertEqual(read("status", "--porcelain", "--ignore-submodules=none"), "")
        self.assertEqual((restored / "private.txt").read_text(), "local experiment")
        self.assertEqual((restored / "launch_openpilot.sh").read_text(), "#!/bin/sh\n")
        self.assertFalse((restored / "untracked").exists())
        self.assertNotEqual(subprocess.run(["git", "-C", restored, "config", "--get", "example.access"]).returncode, 0)
        for repo in [restored, restored / "dependency"]:
          self.assertEqual((repo / "model.bin").read_bytes(), bytes(range(256)) * 8)

  def test_dependency_without_lfs_files_is_packaged(self):
    plain = self.root / "plain"
    subprocess.run(["git", "init", "-q", "-b", "master", str(plain)], check=True)
    (plain / "README").write_text("no LFS files\n")
    subprocess.run(["git", "-C", str(plain), "add", "."], check=True)
    subprocess.run(["git", "-C", str(plain), "-c", "user.name=Source test", "-c", "user.email=source-test@example.invalid",
                    "commit", "-qm", "Plain"], check=True)
    self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", plain.as_uri(), "plain")
    self.git("commit", "-qam", "Pin plain dependency")
    source.fetch_source(self.output, self.source.as_uri())
    self.assertTrue(self.output.is_file())

  def test_compiled_marker_cannot_replace_existing_archive(self):
    (self.source / "prebuilt").touch()
    self.git("add", "prebuilt")
    self.git("commit", "-qm", "Compiled marker")
    self.output.parent.mkdir()
    self.output.write_bytes(b"previous-good-archive")
    with self.assertRaisesRegex(ValueError, "unbuilt source"):
      source.fetch_source(self.output, self.source.as_uri())
    self.assertEqual(self.output.read_bytes(), b"previous-good-archive")

  def test_missing_submodule_is_rejected(self):
    self.git("submodule", "deinit", "-f", "--all")
    with self.assertRaisesRegex(ValueError, "pinned commits"):
      source.validate_checkout(self.source)


if __name__ == "__main__":
  unittest.main()
