#!/usr/bin/env python3
"""Fetch verified openpilot source and pinned submodules for factory images."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "https://github.com/asiusai/openpilot.git"
POINTER = b"version https://git-lfs.github.com/spec/v1\n"


def repositories(root: Path) -> list[Path]:
  paths = subprocess.check_output(["git", "-C", str(root), "submodule", "foreach", "--quiet", "--recursive",
                                   'printf "%s\\0" "$PWD"'])
  return [root, *(Path(os.fsdecode(path)) for path in paths.split(b'\0') if path)]


def lfs_files(repository: Path, root: Path) -> list[tuple[str, str]]:
  """(SHA-256, path) of each LFS file. openpilot lists its files with its own client lfs.py, a dependency with stock Git LFS."""
  if repository == root:
    lines = subprocess.check_output([sys.executable, "-I", "lfs.py", "ls-files"], cwd=repository, text=True).splitlines()
    files = [(oid, name) for oid, name in (line.split(" ", 1) for line in lines)]
  else:
    listed = json.loads(subprocess.check_output(["git", "-C", str(repository), "lfs", "ls-files", "--json"], text=True))
    # Git LFS reports null for a repository without LFS files.
    if any(model["oid_type"] != "sha256" for model in listed["files"] or []):
      raise ValueError("Unexpected LFS object format")
    files = [(model["oid"], model["name"]) for model in listed["files"] or []]
  if not all(re.fullmatch(r"[0-9a-f]{64}", oid) for oid, _ in files):
    raise ValueError("Unexpected LFS object format")
  return files


def lfs_store(repository: Path) -> Path:
  return Path(subprocess.check_output(["git", "-C", str(repository), "rev-parse", "--path-format=absolute", "--git-path", "lfs/objects"], text=True).strip())


def skipped(path: Path) -> bool:
  """openpilot's tools/lfs.sh leaves the files that a Dragon does not use as LFS pointers"""
  with path.open("rb") as stream:
    return stream.read(len(POINTER)) == POINTER


def check_file(path: Path, oid: str, name: str) -> None:
  with path.open("rb") as stream:
    if hashlib.file_digest(stream, "sha256").hexdigest() != oid:
      raise ValueError(f"Invalid LFS file: {name}")


def validate_checkout(root: Path) -> str:
  if (root / "prebuilt").exists() or (root / "build/startup-state.json").exists():
    raise ValueError("Factory images require unbuilt source")
  for name in ("SConstruct", "launch_openpilot.sh", "lfs.py", "tools/lfs.sh", ".gitmodules"):
    if not (root / name).is_file():
      raise ValueError(f"Missing source file: {name}")
  for name in ("openpilot/system/camerad/camerad", "openpilot/system/loggerd/loggerd", "openpilot/selfdrive/pandad/pandad"):
    if (root / name).exists():
      raise ValueError("Factory images must build native programs on the device")
  if subprocess.check_output(["git", "-C", str(root), "branch", "--show-current"], text=True).strip() != "master":
    raise ValueError("Factory images require master source")
  status = subprocess.check_output(["git", "-C", str(root), "submodule", "status", "--recursive"], text=True)
  if not status or any(not line.startswith(" ") for line in status.splitlines()):
    raise ValueError("Source submodules must match their pinned commits")
  for repository in repositories(root):
    subprocess.run(["git", "-C", str(repository), "fsck", "--full"], check=True)
    store = lfs_store(repository)
    for oid, name in lfs_files(repository, root):
      if repository == root and skipped(repository / name):
        continue
      for path in (repository / name, store / oid[:2] / oid[2:4] / oid):
        check_file(path, oid, name)
  if subprocess.check_output(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"]):
    raise ValueError("The source checkout must be clean")
  return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


def fetch_source(output: Path, repository: str = REPOSITORY) -> None:
  output.parent.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
    staging = Path(temporary)
    checkout = staging / "checkout"
    environment = dict(os.environ)
    environment["GIT_LFS_SKIP_SMUDGE"] = "1"
    subprocess.run(["git", "clone", "--depth=1", "--single-branch", "--branch=master", "--recurse-submodules", "--shallow-submodules",
                    repository, str(checkout)], check=True, env=environment)
    environment.pop("GIT_LFS_SKIP_SMUDGE")
    # openpilot's own LFS client, with the files of a Dragon
    subprocess.run([str(checkout / "tools/lfs.sh"), "pull"], cwd=checkout, check=True, env={**environment, "LFS_DEVICE": "asius"})
    for dependency in repositories(checkout)[1:]:
      subprocess.run(["git", "-C", str(dependency), "lfs", "pull"], check=True, env=environment)
    # Keep each model once in the factory payload, including its LFS cache.
    for repository_path in repositories(checkout):
      store = lfs_store(repository_path)
      for oid, name in lfs_files(repository_path, checkout):
        working, cached = repository_path / name, store / oid[:2] / oid[2:4] / oid
        if repository_path == checkout and skipped(working):
          continue
        check_file(working, oid, name)
        if cached.exists():
          check_file(cached, oid, name)
          cached.unlink()
        cached.parent.mkdir(parents=True, exist_ok=True)
        os.link(working, cached)
    commit = validate_checkout(checkout)
    archive = staging / "openpilot.tar.xz"
    subprocess.run(["tar", "--sort=name", "-cJf", str(archive), "-C", str(checkout), "."],
                   check=True, env={**environment, "XZ_OPT": "-1 -T0 --block-size=16MiB"})
    archive.replace(output)
    print(f"Packaged openpilot source {commit}")


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--output", type=Path, default=ROOT / "build/openpilot/openpilot-source.tar.xz")
  parser.add_argument("--validate-checkout", type=Path, help="Verify an extracted source archive without downloading")
  args = parser.parse_args()
  if args.validate_checkout:
    print("Verified openpilot source " + validate_checkout(args.validate_checkout.resolve()))
  else:
    fetch_source(args.output.resolve())


if __name__ == "__main__":
  main()
