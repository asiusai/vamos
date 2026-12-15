#!/usr/bin/env python3
"""Trim the staged image after its final dependency installation."""
import argparse
import shutil
import subprocess
from pathlib import Path


def trim(root: Path, strip: str) -> None:
  site = root / "usr/local/venv/lib/python3.12/site-packages"
  if not site.is_dir() or not (root / "ASIUS").is_file():
    raise ValueError("expected a staged Asius root filesystem")

  # Keep this allowlist small. Keep numpy.testing, sympy.testing and build tools.
  for package in ("sympy", "numpy", "matplotlib", "mpmath", "setuptools"):
    for path in sorted((site / package).rglob("*"), key=lambda p: len(p.parts)):
      if path.name in ("test", "tests") and path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)

  # Strip debug info from all ELF shared libraries in the Python environment
  # (av, casadi, PIL, Crypto, capnp, zstandard, etc. ship DWARF debug info).
  # Use LLVM strip so patched layouts stay intact; skip symlinks and linker scripts.
  elf_libs = []
  for path in sorted(site.rglob("*.so*")):
    if not path.is_file() or path.is_symlink():
      continue
    if path.suffix != ".so" and ".so." not in path.name:
      continue
    with path.open("rb") as stream:
      if stream.read(4) == b"\x7fELF":
        elf_libs.append(str(path))
  for start in range(0, len(elf_libs), 64):
    subprocess.run([strip, "--strip-debug", *elf_libs[start:start + 64]], check=True)


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("root", type=Path)
  parser.add_argument("--strip", default="llvm-strip")
  args = parser.parse_args()
  trim(args.root.resolve(), args.strip)
