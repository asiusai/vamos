import importlib.util
import tempfile
import unittest
from pathlib import Path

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
      )
      remove = (
        site / "numpy/tests/test_core.py",
        site / "sympy/core/tests/test_numbers.py",
      )
      for path in (*keep, *remove, root / "ASIUS"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("preserve content")

      for _ in range(2):
        MODULE.trim(root, "unused-no-extension-in-fixture")
        for path in keep:
          self.assertEqual(path.read_text(), "preserve content")
        for path in remove:
          self.assertFalse(path.exists())

  def test_rejects_unmarked_root(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      site = root / "usr/local/venv/lib/python3.12/site-packages"
      site.mkdir(parents=True)
      with self.assertRaises(ValueError):
        MODULE.trim(root, "unused")


if __name__ == "__main__":
  unittest.main()
