"""Update staging overlay of the installed stack (docs/runtime.md).

The installed stack stages its own update in an OverlayFS view of its folder: lower /data/<stack>, upper
/data/safe_staging/upper, work /data/safe_staging/metadata, view /data/safe_staging/merged. Only root can
mount. User vamos owns all of these paths; this helper opens each path once without following links,
checks the owner, and then mounts, unmounts, and removes only through the opened descriptors
(/proc/self/fd), never through path names.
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
STACK_USER = "vamos"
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
    raise OverlayError(f"{name} does not belong to user {STACK_USER}")
  return fd


def _fs_type(fd: int) -> int:
  # struct statfs starts with the 64-bit f_type on 64-bit Linux.
  buffer = ctypes.create_string_buffer(256)
  _check(_libc.fstatfs(fd, buffer), "fstatfs")
  return int.from_bytes(buffer.raw[:8], sys.byteorder)


class Staging:
  def __init__(self, data: str = DATA):
    self.uid = pwd.getpwnam(STACK_USER).pw_uid
    self.data: int | None = _open(None, data, 0)
    self.staging: int | None = None
    try:
      self.staging = _open(self.data, STAGING, self.uid)
    except BaseException:
      self.close()
      raise

  def close(self) -> None:
    for attr in ("staging", "data"):
      fd = getattr(self, attr, None)
      if fd is not None:
        setattr(self, attr, None)
        try:
          os.close(fd)
        except OSError:
          pass

  def __enter__(self) -> Staging:
    return self

  def __exit__(self, *args) -> None:
    self.close()

  def mounted(self) -> bool:
    merged = _open(self.staging, "merged", self.uid)
    try:
      return _fs_type(merged) == OVERLAY_MAGIC
    finally:
      os.close(merged)

  def mount(self, folder: str) -> None:
    if not NAME.fullmatch(folder) or folder == STAGING:
      raise OverlayError(f"invalid stack folder {folder!r}")
    if self.mounted():
      raise OverlayError("the staging overlay is already mounted")
    lower = upper = work = merged = None
    try:
      lower = _open(self.data, folder, self.uid)
      upper = _open(self.staging, "upper", self.uid)
      work = _open(self.staging, "metadata", self.uid)
      merged = _open(self.staging, "merged", self.uid)
      options = f"lowerdir=/proc/self/fd/{lower},upperdir=/proc/self/fd/{upper},workdir=/proc/self/fd/{work}"
      _check(_libc.mount(b"none", f"/proc/self/fd/{merged}".encode(), b"overlay", ctypes.c_ulong(0), options.encode()), "mount")
      # OverlayFS creates its work folder for root with mode 0. The program removes the staging folder later.
      work_dir = _open(work, ".", None, path=False)
      try:
        inner = os.open("work", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=work_dir)
        try:
          os.fchmod(inner, 0o755)
        finally:
          os.close(inner)
      finally:
        os.close(work_dir)
    finally:
      for fd in (merged, work, upper, lower):
        if fd is not None:
          os.close(fd)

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
  parser = argparse.ArgumentParser(prog="vamos-stack-overlay", description=__doc__.splitlines()[0])
  commands = parser.add_subparsers(dest="command", required=True)
  commands.add_parser("mount").add_argument("folder", help="folder of the installed stack in /data")
  commands.add_parser("unmount")
  commands.add_parser("clean")
  args = parser.parse_args(argv)
  try:
    with Staging() as staging:
      if args.command == "mount":
        staging.mount(args.folder)
      elif args.command == "unmount":
        staging.unmount()
      else:
        staging.clean()
  except OverlayError as error:
    print(f"vamos-stack-overlay: {error}", file=sys.stderr)
    return 1
  return 0
