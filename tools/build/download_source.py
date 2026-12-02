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


def repositories(root: Path) -> list[Path]:
  paths = subprocess.check_output(["git", "-C", str(root), "submodule", "foreach", "--quiet", "--recursive",
                                   'printf "%s\\0" "$PWD"'])
  return [root, *(Path(os.fsdecode(path)) for path in paths.split(b'\0') if path)]


def validate_checkout(root: Path) -> str:
  if (root / "prebuilt").exists() or (root / "build/startup-state.json").exists():
    raise ValueError("Factory images require unbuilt source")
  for name in ("SConstruct", "launch_openpilot.sh", "lfs.py", ".gitmodules"):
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
    subprocess.run(["git", "-C", str(repository), "lfs", "fsck"], check=True)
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
    subprocess.run([sys.executable, str(checkout / "lfs.py"), "pull"], cwd=checkout, check=True, env=environment)
    for dependency in repositories(checkout)[1:]:
      subprocess.run(["git", "-C", str(dependency), "lfs", "pull"], check=True, env=environment)
    commit = validate_checkout(checkout)
    # Keep each model once in the factory payload, including its LFS cache.
    for repository_path in repositories(checkout):
      files = json.loads(subprocess.check_output(["git", "-C", str(repository_path), "lfs", "ls-files", "--json"], text=True))
      store = Path(subprocess.check_output(["git", "-C", str(repository_path), "rev-parse", "--path-format=absolute",
                                           "--git-path", "lfs/objects"], text=True).strip())
      # Git LFS reports null for a repository without LFS files.
      for model in files["files"] or []:
        oid = model["oid"]
        if model["oid_type"] != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", oid):
          raise ValueError("Unexpected LFS object format")
        working = repository_path / model["name"]
        cached = store / oid[:2] / oid[2:4] / oid
        for path in (working, cached):
          with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != oid:
              raise ValueError(f"Invalid LFS file: {model['name']}")
        cached.unlink()
        os.link(working, cached)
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
