"""Rebuild the installed checkout from local Git and LFS objects, without network access."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def git(repo, *args):
  return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


POINTER = b"version https://git-lfs.github.com/spec/v1\n"


def is_pointer(path):
  with path.open("rb") as stream:
    return stream.read(len(POINTER)) == POINTER


def lfs_files(dest, root):
  """(SHA-256, path) of each LFS file. openpilot lists its files with its own client lfs.py, a dependency with stock Git LFS."""
  if root:
    lines = subprocess.check_output([sys.executable, "-I", "lfs.py", "ls-files"], cwd=dest, text=True).splitlines()
    return [tuple(line.split(" ", 1)) for line in lines]
  return [(entry["oid"], entry["name"]) for entry in json.loads(git(dest, "lfs", "ls-files", "--json"))["files"] or []]


def restore(source, dest, revision, url, *, root=False):
  dest.mkdir(parents=True, exist_ok=True)
  git(dest, "init", "--quiet")
  if not root:
    git(dest, "lfs", "install", "--local", "--skip-repo")
  git(dest, "remote", "add", "origin", url)
  branch = git(source, "branch", "--show-current") if root else ""
  upstream = git(source, "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}") if branch else ""
  refs = [revision]
  # Keep the actual tracking tip, including when local commits are ahead.
  track_origin = upstream.startswith("refs/remotes/origin/") and subprocess.run(
    ["git", "-C", source, "show-ref", "--verify", "--quiet", upstream]).returncode == 0
  if track_origin:
    refs.append(f"{upstream}:{upstream}")
  depth = [] if root else ["--depth=1"]
  git(dest, "fetch", "--quiet", "--no-tags", "--update-shallow", "--no-recurse-submodules", *depth, source.as_uri(), *refs)
  if branch:
    git(dest, "checkout", "--quiet", "-B", branch, revision)
    if track_origin:
      git(dest, "branch", "--set-upstream-to", upstream.removeprefix("refs/remotes/"), branch)
  else:
    git(dest, "checkout", "--quiet", "--detach", revision)

  # Only keep model objects referenced by the clean checkout. openpilot's tools/lfs.sh leaves the files that a Dragon does not use as pointers:
  # they have no object, and stay pointers.
  store = Path(git(source, "rev-parse", "--path-format=absolute", "--git-path", "lfs/objects"))
  for oid, name in lfs_files(dest, root):
    if not re.fullmatch(r"[a-f0-9]{64}", oid):
      raise ValueError("Invalid LFS object ID")
    obj = Path(oid[:2], oid[2:4], oid)
    cached = dest / ".git/lfs/objects" / obj
    if not cached.exists() and (store / obj).exists():
      cached.parent.mkdir(parents=True, exist_ok=True)
      os.link(store / obj, cached)
    elif not cached.exists() and not (root and is_pointer(source / name)):
      raise FileNotFoundError(f"No LFS object for {name}")
  if root:
    subprocess.run(["tools/lfs.sh", "pull"], cwd=dest, check=True)       # from the linked objects, without network access
  else:
    git(dest, "lfs", "fsck")
    git(dest, "lfs", "checkout")

  git(dest, "submodule", "init")
  # Git resolves relative submodule URLs against the factory remote.
  modules = {}
  if (dest / ".gitmodules").is_file():
    for field in git(dest, "config", "-z", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$").split("\0"):
      if field:
        key, path = field.split("\n", 1)
        modules[path] = key.removesuffix(".path") + ".url"
  for record in git(dest, "ls-files", "--stage", "-z").split("\0"):
    if record.startswith("160000 "):
      header, path = record.split("\t", 1)
      restore(source / path, dest / path, header.split()[1], git(dest, "config", modules[path]))
  git(dest, "submodule", "absorbgitdirs")
  if root:
    if not (dest / "launch_openpilot.sh").is_file():
      raise ValueError("Factory checkout has no launcher")
    subprocess.run([sys.executable, "-I", "lfs.py", "install"], cwd=dest, check=True)
    if git(source, "rev-parse", "HEAD") != revision or git(source, "branch", "--show-current") != branch:
      raise RuntimeError("The installed checkout changed during reset preparation")


if __name__ == "__main__":
  # System and user Git configuration can contain custom filters and credentials.
  os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_LFS_SKIP_SMUDGE="1", GIT_ALLOW_PROTOCOL="file")
  source = Path(sys.argv[1])
  restore(source, Path(sys.argv[2]), git(source, "rev-parse", "HEAD"), "https://github.com/asiusai/openpilot.git", root=True)
