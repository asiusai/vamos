#!/usr/bin/env python3
"""Trim the staged image after its final dependency installation."""
import argparse
import shutil
import subprocess
from pathlib import Path


def _is_elf(path: Path) -> bool:
  if not path.is_file() or path.is_symlink():
    return False
  with path.open("rb") as stream:
    return stream.read(4) == b"\x7fELF"


def _strip_batch(strip: str, flag: str, paths: list[str]) -> None:
  for start in range(0, len(paths), 64):
    subprocess.run([strip, flag, *paths[start:start + 64]], check=True)


def _remove(path: Path) -> None:
  if path.is_symlink() or path.is_file():
    path.unlink(missing_ok=True)
  elif path.is_dir():
    shutil.rmtree(path)


def trim(root: Path, strip: str) -> None:
  site = root / "usr/local/venv/lib/python3.12/site-packages"
  if not site.is_dir() or not (root / "ASIUS").is_file():
    raise ValueError("expected a staged Asius root filesystem")

  # Keep this allowlist small. Keep numpy.testing, sympy.testing and build tools.
  for package in ("sympy", "numpy", "matplotlib", "mpmath", "setuptools"):
    for path in sorted((site / package).rglob("*"), key=lambda p: len(p.parts)):
      if path.name in ("test", "tests") and path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)

  # Remove unused venv build leftovers.
  for leftover in (
    site / "eigen/install/eigen3/unsupported",
    site / "eigen/install/eigen3/test",
    site / "numpy/f2py",
    site / "numpy/doc",
    root / "usr/local/venv/bin/f2py",
    site / "sympy/benchmarks",
  ):
    _remove(leftover)

  arm_gcc = site / "gcc_arm_none_eabi"
  if arm_gcc.is_dir():
    for header in arm_gcc.rglob("arm_mve.h"):
      _remove(header)

  # Strip unneeded symbols + DWARF from Python venv shared libs, t_renderer, and libtinymesa.so.
  # Use LLVM strip so patched layouts stay intact; skip symlinks and linker scripts.
  unneeded_elfs = []
  for path in sorted(site.rglob("*.so*")):
    if path.suffix != ".so" and ".so." not in path.name:
      continue
    if _is_elf(path):
      unneeded_elfs.append(str(path))
  for extra in (site / "acados/install/bin/t_renderer", root / "usr/lib/libtinymesa.so"):
    if _is_elf(extra):
      unneeded_elfs.append(str(extra))
  _strip_batch(strip, "--strip-unneeded", unneeded_elfs)

  # Strip DWARF .debug_* from Void glibc/system shared libs while preserving .symtab for gdb.
  usr_lib = root / "usr/lib"
  if usr_lib.is_dir():
    tinymesa = usr_lib / "libtinymesa.so"
    debug_elfs = []
    for path in sorted(usr_lib.iterdir()):
      if path == tinymesa:
        continue
      if path.suffix != ".so" and ".so." not in path.name:
        continue
      if _is_elf(path):
        debug_elfs.append(str(path))
    _strip_batch(strip, "--strip-debug", debug_elfs)


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("root", type=Path)
  parser.add_argument("--strip", default="llvm-strip")
  args = parser.parse_args()
  trim(args.root.resolve(), args.strip)
