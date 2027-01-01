import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location("trim", Path(__file__).resolve().parents[1] / "userspace/trim.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class TrimTest(unittest.TestCase):
  def test_keeps_runtime_and_build_files_on_repeated_runs(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      site = root / "usr/local/venv/lib/python3.12/site-packages"
      keep = (
        site / "numpy/testing/__init__.py",
        site / "sympy/testing/__init__.py",
        site / "other/tests/runtime_data",
        site / "eigen/install/eigen3/Eigen/Core",
        site / "ffmpeg/install/bin/ffmpeg",
        site / "ffmpeg/install/bin/ffprobe",
        root / "usr/local/venv/bin/ffmpeg",
        root / "usr/local/venv/bin/ffprobe",
        site / "ffmpeg/install/lib/libavcodec.so.61",
        site / "ffmpeg/install/lib/libswscale.so.8",
        site / "ffmpeg/install/lib/libavfilter.so.10",
        site / "ffmpeg/install/lib/libpostproc.so.58",
        site / "ffmpeg/install/lib/libavdevice.so.61",
      )
      remove = (
        site / "numpy/tests/test_core.py",
        site / "numpy/f2py/f2py2e.py",
        site / "numpy/doc/constants.py",
        root / "usr/local/venv/bin/f2py",
        site / "sympy/core/tests/test_numbers.py",
        site / "sympy/benchmarks/bench_discrete_log.py",
        site / "eigen/install/eigen3/unsupported/Eigen/FFT",
        site / "gcc_arm_none_eabi/toolchain/lib/gcc/arm-none-eabi/13.2.1/include/arm_mve.h",
      )
      for path in (*keep, *remove, root / "ASIUS"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("preserve content")

      for _ in range(2):
        MODULE.trim(root, "unused-no-extension-in-fixture")
        for path in keep:
          self.assertEqual(path.read_text(), "preserve content")
        for path in remove:
          self.assertFalse(path.exists(), str(path))

  def test_strip_modes_preserve_glibc_symtab_and_strip_unneeded_on_venv_and_tinymesa(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      site = root / "usr/local/venv/lib/python3.12/site-packages"
      (root / "ASIUS").write_text("")
      venv_so = site / "pkg/ext.so"
      t_renderer = site / "acados/install/bin/t_renderer"
      tinymesa = root / "usr/lib/libtinymesa.so"
      glibc_so = root / "usr/lib/libc.so.6"
      linker_script = root / "usr/lib/libc.so"
      symlink_so = root / "usr/lib/libc.so.link"
      for path in (venv_so, t_renderer, tinymesa, glibc_so):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x7fELFdummy")
      linker_script.write_text("/* GNU ld script */\n")
      symlink_so.symlink_to("libc.so.6")

      calls = []
      with mock.patch.object(MODULE.subprocess, "run", side_effect=lambda cmd, check=True: calls.append(cmd)):
        MODULE.trim(root, "/usr/bin/llvm-strip")

      unneeded = [arg for cmd in calls if cmd[1] == "--strip-unneeded" for arg in cmd[2:]]
      debug_only = [arg for cmd in calls if cmd[1] == "--strip-debug" for arg in cmd[2:]]
      self.assertEqual(sorted(unneeded), sorted([str(venv_so), str(t_renderer), str(tinymesa)]))
      self.assertEqual(debug_only, [str(glibc_so)])

  def test_rejects_unmarked_root(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      site = root / "usr/local/venv/lib/python3.12/site-packages"
      site.mkdir(parents=True)
      with self.assertRaises(ValueError):
        MODULE.trim(root, "unused")


if __name__ == "__main__":
  unittest.main()
