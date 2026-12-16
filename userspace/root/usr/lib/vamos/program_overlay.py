"""Update staging overlay of the installed program (docs/runtime.md, "Program helpers").

A program stages its own update in an OverlayFS view of its folder: lower /data/<program>, upper
/data/safe_staging/upper, work /data/safe_staging/metadata, view /data/safe_staging/merged. Only root can
mount. The program user owns all of these paths, so it can rename them or put links there at any time.
This helper opens each path once, never follows a link, checks the owner, and then mounts, unmounts, and
removes only through the opened descriptors (/proc/self/fd), never through path names.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import pwd
import re
import shutil
import sys

DATA = "/data"
STAGING = "safe_staging"
PROGRAM_USER = "program"
OVERLAY_MAGIC = 0x794C7630
MNT_DETACH = 2
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

_libc = ctypes.CDLL(None, use_errno=True)


class OverlayError(Exception):
  pass


def _check(result: int, action: str) -> None:
  if result != 0:
    error = ctypes.get_errno()
    raise OverlayError(f"{action}: {os.strerror(error)}")


def _open(parent: int | None, name: str, uid: int | None, *, path: bool = True) -> int:
  flags = (os.O_PATH if path else os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
  try:
    fd = os.open(name, flags, dir_fd=parent)
  except OSError as error:
    raise OverlayError(f"{name}: {error.strerror}") from None
  if uid is not None and os.fstat(fd).st_uid != uid:
    os.close(fd)
    raise OverlayError(f"{name} does not belong to user {PROGRAM_USER}")
  return fd


def _fs_type(fd: int) -> int:
  # struct statfs starts with the 64-bit f_type on 64-bit Linux.
  buffer = ctypes.create_string_buffer(256)
  _check(_libc.fstatfs(fd, buffer), "fstatfs")
  return int.from_bytes(buffer.raw[:8], sys.byteorder)


class Staging:
  def __init__(self, data: str = DATA):
    self.uid = pwd.getpwnam(PROGRAM_USER).pw_uid
    self.data = _open(None, data, 0)
    self.staging = _open(self.data, STAGING, self.uid)

  def mounted(self) -> bool:
    merged = _open(self.staging, "merged", self.uid)
    try:
      return _fs_type(merged) == OVERLAY_MAGIC
    finally:
      os.close(merged)

  def mount(self, program: str) -> None:
    if not NAME.fullmatch(program) or program == STAGING:
      raise OverlayError(f"invalid program folder {program!r}")
    if self.mounted():
      raise OverlayError("the staging overlay is already mounted")
    lower = _open(self.data, program, self.uid)
    upper = _open(self.staging, "upper", self.uid)
    work = _open(self.staging, "metadata", self.uid)
    merged = _open(self.staging, "merged", self.uid)
    options = f"lowerdir=/proc/self/fd/{lower},upperdir=/proc/self/fd/{upper},workdir=/proc/self/fd/{work}"
    _check(_libc.mount(b"none", f"/proc/self/fd/{merged}".encode(), b"overlay", ctypes.c_ulong(0), options.encode()), "mount")
    # OverlayFS creates its work folder for root with mode 0. The program removes the staging folder later.
    work_dir = _open(work, ".", None, path=False)
    try:
      inner = os.open("work", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=work_dir)
      os.fchmod(inner, 0o755)
      os.close(inner)
    finally:
      os.close(work_dir)

  def unmount(self) -> None:
    merged = _open(self.staging, "merged", self.uid)
    try:
      if _fs_type(merged) != OVERLAY_MAGIC:
        return
      _check(_libc.umount2(f"/proc/self/fd/{merged}".encode(), MNT_DETACH), "umount")
    finally:
      os.close(merged)

  def clean(self) -> None:
    """Remove the root-owned OverlayFS work folder, so the program can delete the staging folder."""
    if self.mounted():
      raise OverlayError("unmount the staging overlay first")
    metadata = _open(self.staging, "metadata", self.uid, path=False)
    try:
      shutil.rmtree("work", dir_fd=metadata)
    except FileNotFoundError:
      pass
    finally:
      os.close(metadata)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(prog="vamos-program-overlay", description=__doc__.splitlines()[0])
  commands = parser.add_subparsers(dest="command", required=True)
  commands.add_parser("mount").add_argument("program", help="folder of the installed program in /data")
  commands.add_parser("unmount")
  commands.add_parser("clean")
  args = parser.parse_args(argv)
  try:
    staging = Staging()
    if args.command == "mount":
      staging.mount(args.program)
    elif args.command == "unmount":
      staging.unmount()
    else:
      staging.clean()
  except OverlayError as error:
    print(f"vamos-program-overlay: {error}", file=sys.stderr)
    return 1
  return 0
