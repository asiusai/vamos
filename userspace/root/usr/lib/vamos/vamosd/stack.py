"""Install and remove the user's stack. The stack starts from /data/launch.sh (service stack)."""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from vamos.stack_remove import is_valid_stack_name
from vamos.vamosd.log import log
from vamos.vamosd.program import program

DATA = Path("/data")
LAUNCH = DATA / "launch.sh"
CLONE_TIMEOUT_S = 30 * 60
# Stack files belong to the owner (vamos): vamosd creates and removes them as vamos (/etc/sudoers.d/vamosd).
AS_STACK = ["sudo", "-n", "-H", "-u", "vamos"]
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")

_lock = threading.Lock()
_install: dict[str, Any] = {"state": "idle"}


def _normalize_url(url: str) -> str:
  url = url.strip()
  if re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}", url):
    return f"https://github.com/{url}"
  if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?/[A-Za-z0-9._~/-]+", url) or ".." in url:
    raise ValueError("Use an https:// Git repository URL or owner/repository")
  return url


def repo_name(url: str) -> str:
  name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
  if not is_valid_stack_name(name):
    raise ValueError(f"The repository name {name!r} cannot be used as a folder in /data")
  return name


def _ls_remote(url: str, *args: str, refs: tuple[str, ...] = ()) -> str:
  result = _as_stack("env", "GIT_TERMINAL_PROMPT=0", "git", "ls-remote", *args, "--", url, *refs, timeout=30)
  if result.returncode != 0:
    raise RuntimeError("Cannot read the repository: " + (result.stderr.strip().splitlines() or ["unknown error"])[-1][:300])
  return result.stdout


def branches(url: str) -> dict[str, Any]:
  """The branches of a repository, default branch first. Works with any Git host through the device's network."""
  url = _normalize_url(url)
  repo_name(url)
  default = None
  names_set: set[str] = set()
  for line in _ls_remote(url, "--symref", refs=("HEAD", "refs/heads/*")).splitlines():
    if default is None and line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
      default = line[len("ref: refs/heads/"):-len("\tHEAD")]
    elif "\trefs/heads/" in line:
      names_set.add(line.split("\trefs/heads/", 1)[1])
  names = sorted(names_set, key=str.lower)
  if default in names:
    names.remove(default)
    names.insert(0, default)
  return {"url": url, "default": default, "branches": names[:500]}


def _git_info(path: Path) -> tuple[str | None, str | None]:
  """Read origin URL and current branch directly from .git metadata without spawning git."""
  branch = None
  url = None
  try:
    head = (path / ".git" / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    if head.startswith("ref: refs/heads/"):
      branch = head[len("ref: refs/heads/"):].strip() or None
  except OSError:
    pass
  try:
    in_origin = False
    for raw in (path / ".git" / "config").read_text(encoding="utf-8", errors="replace").splitlines():
      line = raw.strip()
      if not line or line.startswith(("#", ";")):
        continue
      if line.startswith("[") and line.endswith("]"):
        in_origin = line == '[remote "origin"]'
        continue
      if in_origin and "=" in line:
        key, value = line.split("=", 1)
        if key.strip().lower() == "url":
          url = value.strip() or None
          break
  except OSError:
    pass
  return url, branch


def _autolink_single_stack() -> None:
  """If /data/launch.sh is absent and one stack folder in /data has launch.sh, link it automatically."""
  with _lock:
    if _install.get("state") in ("installing", "uninstalling"):
      return
  if LAUNCH.exists() or not DATA.is_dir():
    return
  try:
    entries = list(DATA.iterdir())
  except OSError:
    return
  candidates: list[Path] = []
  for entry in entries:
    try:
      if entry.is_symlink() or not entry.is_dir() or not is_valid_stack_name(entry.name):
        continue
      script = entry / "launch.sh"
      if script.is_file() and not script.is_symlink():
        candidates.append(entry)
    except OSError:
      continue
  if len(candidates) != 1:
    return
  target = candidates[0]
  _as_stack("chmod", "0755", "--", str(target / "launch.sh"))
  _as_stack("ln", "-sfn", "--", f"{target.name}/launch.sh", str(LAUNCH))


def _resolve_launch_target() -> Path | None:
  if not LAUNCH.exists():
    return None
  try:
    resolved = LAUNCH.resolve(strict=True)
  except OSError:
    return None
  if not resolved.is_file():
    return None
  return resolved.parent


_installed_cache: tuple[Any, dict[str, Any]] | None = None


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
  try:
    st = path.stat()
    return (st.st_ino, st.st_mtime_ns, st.st_size)
  except OSError:
    return None


def installed() -> dict[str, Any] | None:
  global _installed_cache
  if not LAUNCH.exists():
    _installed_cache = None
    _autolink_single_stack()
  try:
    launch_st = LAUNCH.lstat()
  except OSError:
    _installed_cache = None
    return None
  stack_dir = _resolve_launch_target()
  if stack_dir is None:
    _installed_cache = None
    return None
  sig = (
    str(LAUNCH),
    launch_st.st_ino,
    launch_st.st_mtime_ns,
    str(stack_dir),
    _stat_sig(stack_dir / ".git" / "HEAD") if stack_dir != DATA else None,
    _stat_sig(stack_dir / ".git" / "config") if stack_dir != DATA else None,
  )
  cached = _installed_cache
  if cached is not None and cached[0] == sig:
    return dict(cached[1])
  url, branch = _git_info(stack_dir) if stack_dir != DATA else (None, None)
  record: dict[str, Any] = {"url": url, "branch": branch, "path": str(stack_dir), "installedAt": int(launch_st.st_mtime)}
  _installed_cache = (sig, record)
  return dict(record)


def install_state() -> dict[str, Any]:
  with _lock:
    return dict(_install)


def state() -> dict[str, Any]:
  return {"installed": installed(), "install": install_state()}


def _sv(action: str) -> None:
  subprocess.run(["sudo", "-n", "sv", action, "stack"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def _as_stack(*command: str, timeout: float = 600) -> subprocess.CompletedProcess:
  return subprocess.run([*AS_STACK, *command], capture_output=True, text=True, timeout=timeout)


def _remove(*paths: Path) -> None:
  result = _as_stack("rm", "-rf", "--one-file-system", "--", *map(str, paths))
  if result.returncode != 0:
    raise RuntimeError("Cannot remove the stack files: " + result.stderr.strip()[-300:])


def _as_root_remove(name: str) -> subprocess.CompletedProcess:
  return subprocess.run(["sudo", "-n", "/usr/lib/vamos/stack-remove", name], capture_output=True, text=True, timeout=600)


def _remove_stack_dir(path: Path) -> None:
  if not path.exists() and not path.is_symlink():
    return
  result = _as_stack("rm", "-rf", "--one-file-system", "--", str(path))
  if result.returncode == 0 and not path.exists() and not path.is_symlink():
    return
  if path.parent == DATA and is_valid_stack_name(path.name):
    fallback = _as_root_remove(path.name)
    if fallback.returncode == 0 and not path.exists() and not path.is_symlink():
      return
    raise RuntimeError("Cannot remove the old stack folder: " + (fallback.stderr.strip() or result.stderr.strip())[-300:])
  raise RuntimeError("Cannot remove the stack files: " + result.stderr.strip()[-300:])


def _set_install(**values: Any) -> None:
  with _lock:
    _install.clear()
    _install.update(values)


def install(url: str, branch: str | None = None) -> dict[str, Any]:
  program.require_idle()
  url = _normalize_url(url)
  branch = (branch or "").strip() or None
  if branch is not None and (not BRANCH.fullmatch(branch) or ".." in branch):
    raise ValueError("Invalid branch name")
  name = repo_name(url)
  if LAUNCH.exists():
    raise RuntimeError("A stack is already installed. Uninstall it first.")
  with _lock:
    if _install.get("state") == "installing":
      raise RuntimeError("An installation is already running")
    _install.clear()
    _install.update({"state": "installing", "url": url, "branch": branch, "startedAt": int(time.time())})  # noqa: TID251
  target = DATA / name
  staging = DATA / f".install-{name}"
  try:
    _remove(staging)
    command = ["env", "GIT_TERMINAL_PROMPT=0", "git", "clone", "--depth", "1", "--recurse-submodules", "--shallow-submodules"]
    if branch is not None:
      command += ["--branch", branch]
    result = _as_stack(*command, "--", url, str(staging), timeout=CLONE_TIMEOUT_S)
    if result.returncode != 0:
      raise RuntimeError("git clone failed: " + (result.stderr.strip().splitlines() or ["unknown error"])[-1][:300])
    launch = staging / "launch.sh"
    if not launch.is_file() or launch.is_symlink():
      raise RuntimeError("The repository has no launch.sh in its root folder")
    if target.exists() or target.is_symlink():
      log.event("agent.stack.removing_existing", path=str(target))
      _remove_stack_dir(target)
    for step in (
      ("mv", "-T", "--", str(staging), str(target)),
      ("chmod", "0755", "--", str(target / "launch.sh")),
      ("ln", "-sfn", "--", f"{name}/launch.sh", str(LAUNCH)),
    ):
      result = _as_stack(*step)
      if result.returncode != 0:
        raise RuntimeError("Cannot install the stack: " + result.stderr.strip()[-300:])
    git_url, git_branch = _git_info(target)
    record = {
      "url": git_url or url,
      "branch": git_branch or branch,
      "path": str(target),
      "installedAt": int(LAUNCH.lstat().st_mtime),
    }
    _set_install(state="installed", url=record["url"], branch=record["branch"])
    log.event("agent.stack.installed", url=record["url"], branch=record["branch"], path=str(target))
    leds = sys.modules.get("vamos.vamosd.leds")
    if leds is not None:
      leds.notify()
    _sv("up")
    return record
  except Exception as e:
    try:
      _remove(staging)
    except Exception:
      log.exception("agent.stack.cleanup_failed")
    _set_install(state="failed", url=url, branch=branch, error=str(e))
    log.event("agent.stack.install_failed", url=url, error=str(e))
    raise


def uninstall() -> dict[str, Any]:
  program.require_idle()
  target = _resolve_launch_target()
  with _lock:
    if _install.get("state") in ("installing", "uninstalling"):
      raise RuntimeError("A stack change is already running")
    _install.clear()
    _install.update({"state": "uninstalling"})
  try:
    _sv("down")
    _remove(LAUNCH)
    removed = None
    if target is not None and target.parent == DATA and is_valid_stack_name(target.name) and (target.exists() or target.is_symlink()):
      _remove_stack_dir(target)
      removed = str(target)
    if LAUNCH.exists() or LAUNCH.is_symlink():
      _remove(LAUNCH)
    _set_install(state="idle")
    leds = sys.modules.get("vamos.vamosd.leds")
    if leds is not None:
      leds.notify()
    _sv("up")
    log.event("agent.stack.uninstalled", path=removed)
    return {"removed": removed}
  except Exception:
    _set_install(state="idle")
    raise
