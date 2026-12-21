"""Remove a non-reserved stack entry in /data on behalf of vamosd (docs/vamosd.md).

Runs as root via /etc/sudoers.d/vamosd so installStack and uninstallStack can replace or remove
leftover stack folders owned by another user (such as pre-18.18 installs owned by vamos) inside
sticky /data. Never follows symlinks, never crosses filesystem boundaries, and rejects reserved
VamOS and user-data paths.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

DATA = Path("/data")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# Folders in /data that belong to VamOS, its services, or persistent user data.
RESERVED = frozenset({
  "bluetooth",
  "chrony",
  "etc",
  "github-runner",
  "gnss",
  "home",
  "launch.sh",
  "log",
  "lost+found",
  "media",
  "params",
  "persist",
  "safe_staging",
  "scons_cache",
  "ssh",
  "stats",
  "tmp",
  "vamos",
})


def is_valid_stack_name(name: str) -> bool:
  return bool(NAME.fullmatch(name)) and name not in RESERVED and not name.startswith("vamos-")


def _rmtree_one_fs(parent_fd: int, name: str, root_dev: int) -> None:
  fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
  try:
    if os.fstat(fd).st_dev != root_dev:
      raise RuntimeError(f"Refusing to cross filesystem boundary at {name!r}")
    with os.scandir(fd) as entries:
      children = [entry.name for entry in entries]
    for child in children:
      child_st = os.lstat(child, dir_fd=fd)
      if stat.S_ISDIR(child_st.st_mode) and not stat.S_ISLNK(child_st.st_mode):
        _rmtree_one_fs(fd, child, root_dev)
      else:
        os.unlink(child, dir_fd=fd)
  finally:
    os.close(fd)
  os.rmdir(name, dir_fd=parent_fd)


def remove_stack_entry(name: str, data: Path = DATA) -> bool:
  """Remove /data/<name> without following symlinks or crossing mounts. Returns True if removed."""
  if not is_valid_stack_name(name):
    raise ValueError(f"Refusing to remove reserved or invalid /data entry: {name!r}")
  data_fd = os.open(str(data), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
  try:
    data_dev = os.fstat(data_fd).st_dev
    try:
      st = os.lstat(name, dir_fd=data_fd)
    except FileNotFoundError:
      return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
      os.unlink(name, dir_fd=data_fd)
      return True
    if st.st_dev != data_dev:
      raise RuntimeError(f"/data/{name} is on a different filesystem")
    _rmtree_one_fs(data_fd, name, data_dev)
    return True
  finally:
    os.close(data_fd)


def main(argv: list[str] | None = None) -> int:
  args = sys.argv[1:] if argv is None else argv
  if len(args) != 1:
    print("usage: stack-remove <name>", file=sys.stderr)
    return 2
  try:
    remove_stack_entry(args[0])
  except Exception as error:
    print(f"stack-remove: {error}", file=sys.stderr)
    return 1
  return 0
