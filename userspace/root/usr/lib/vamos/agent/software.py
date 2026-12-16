"""Install and remove the user's program. The program starts from /data/launch.sh (service main)."""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from vamos.agent.log import log
from vamos.agent.program import program
from vamos.agent.settings import DATA_ROOT, atomic_write

DATA = Path("/data")
LAUNCH = DATA / "launch.sh"
SOFTWARE_PATH = DATA_ROOT / "software.json"
CLONE_TIMEOUT_S = 30 * 60
# The program owns its files: the agent creates and removes them as user program (/etc/sudoers.d/vamos-agent).
AS_PROGRAM = ["sudo", "-n", "-H", "-u", "program"]
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
# Folders in /data that belong to VamOS or its services.
RESERVED = {"vamos", "media", "tmp", "etc", "tailscale", "vamos-update", "persist", "lost+found", "params", "home", "launch.sh"}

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
  if not NAME.fullmatch(name) or name in RESERVED or name.startswith("."):
    raise ValueError(f"The repository name {name!r} cannot be used as a folder in /data")
  return name


def _ls_remote(url: str, *args: str) -> str:
  result = subprocess.run(["git", "ls-remote", *args, "--", url], capture_output=True, text=True, timeout=30,
                          env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
  if result.returncode != 0:
    raise RuntimeError("Cannot read the repository: " + (result.stderr.strip().splitlines() or ["unknown error"])[-1][:300])
  return result.stdout


def branches(url: str) -> dict[str, Any]:
  """The branches of a repository, default branch first. Works with any Git host through the device's network."""
  url = _normalize_url(url)
  repo_name(url)
  default = None
  for line in _ls_remote(url, "--symref").splitlines():
    if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
      default = line[len("ref: refs/heads/"):-len("\tHEAD")]
      break
  names = sorted({line.split("\trefs/heads/", 1)[1] for line in _ls_remote(url, "--heads").splitlines() if "\trefs/heads/" in line}, key=str.lower)
  if default in names:
    names.remove(default)
    names.insert(0, default)
  return {"url": url, "default": default, "branches": names[:500]}


def installed() -> dict[str, Any] | None:
  try:
    value = json.loads(SOFTWARE_PATH.read_text())
    return value if isinstance(value, dict) else None
  except (FileNotFoundError, ValueError):
    return None


def state() -> dict[str, Any]:
  with _lock:
    return {"installed": installed(), "install": dict(_install)}


def _sv(action: str) -> None:
  subprocess.run(["sudo", "-n", "sv", action, "main"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def _as_program(*command: str, timeout: float = 600) -> subprocess.CompletedProcess:
  return subprocess.run([*AS_PROGRAM, *command], capture_output=True, text=True, timeout=timeout)


def _remove(*paths: Path) -> None:
  result = _as_program("rm", "-rf", "--one-file-system", "--", *map(str, paths))
  if result.returncode != 0:
    raise RuntimeError("Cannot remove the program files: " + result.stderr.strip()[-300:])


def _set_install(**values: Any) -> None:
  with _lock:
    _install.clear()
    _install.update(values)


def install(url: str, branch: str | None = None) -> dict[str, Any]:
  url = _normalize_url(url)
  branch = (branch or "").strip() or None
  if branch is not None and (not BRANCH.fullmatch(branch) or ".." in branch):
    raise ValueError("Invalid branch name")
  name = repo_name(url)
  if installed() is not None or LAUNCH.exists():
    raise RuntimeError("Software is already installed. Uninstall it first.")
  with _lock:
    if _install.get("state") == "installing":
      raise RuntimeError("An installation is already running")
    _install.clear()
    _install.update({"state": "installing", "url": url, "branch": branch, "startedAt": int(time.time())})  # noqa: TID251
  target = DATA / name
  staging = DATA / f".install-{name}"
  try:
    if target.exists():
      raise RuntimeError(f"/data/{name} already exists. Remove it or uninstall the old software first.")
    _remove(staging)
    command = ["env", "GIT_TERMINAL_PROMPT=0", "git", "clone", "--depth", "1", "--recurse-submodules", "--shallow-submodules"]
    if branch is not None:
      command += ["--branch", branch]
    result = _as_program(*command, "--", url, str(staging), timeout=CLONE_TIMEOUT_S)
    if result.returncode != 0:
      raise RuntimeError("git clone failed: " + (result.stderr.strip().splitlines() or ["unknown error"])[-1][:300])
    launch = staging / "launch.sh"
    if not launch.is_file() or launch.is_symlink():
      raise RuntimeError("The repository has no launch.sh in its root folder")
    for step in (("mv", "-T", "--", str(staging), str(target)), ("install", "-m", "0755", "--", str(target / "launch.sh"), str(LAUNCH))):
      result = _as_program(*step)
      if result.returncode != 0:
        raise RuntimeError("Cannot install the program: " + result.stderr.strip()[-300:])
    record = {"url": url, "branch": branch, "path": str(target), "installedAt": int(time.time())}  # noqa: TID251
    atomic_write(SOFTWARE_PATH, json.dumps(record).encode(), 0o644)
    _set_install(state="installed", url=url, branch=branch)
    log.event("agent.software.installed", url=url, branch=branch, path=str(target))
    _sv("up")
    return record
  except Exception as e:
    try:
      _remove(staging)
    except Exception:
      log.exception("agent.software.cleanup_failed")
    _set_install(state="failed", url=url, branch=branch, error=str(e))
    log.event("agent.software.install_failed", url=url, error=str(e))
    raise


def uninstall() -> dict[str, Any]:
  program.require_idle()
  record = installed()
  _sv("down")
  _remove(LAUNCH)
  removed = None
  if record is not None:
    path = Path(str(record.get("path", "")))
    if path.parent == DATA and NAME.fullmatch(path.name) and path.name not in RESERVED and path.is_dir():
      _remove(path)
      removed = str(path)
  SOFTWARE_PATH.unlink(missing_ok=True)
  _set_install(state="idle")
  _sv("up")
  log.event("agent.software.uninstalled", path=removed)
  return {"removed": removed}
