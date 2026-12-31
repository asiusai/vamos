"""In-process stage 1 setup tasks to avoid dozens of shell and Python forks at boot."""
from __future__ import annotations

import fcntl
import grp
import os
import pwd
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path


SHADOW = Path("/etc/shadow")
SAVED_SHADOW = Path("/data/vamos/etc/shadow")
PASSWORD_LOCK = Path("/run/vamos-password.lock")
DEVICE_NAME_FILE = Path("/data/vamos/settings/DeviceName")
HOSTNAME_PROC = Path("/proc/sys/kernel/hostname")
UID_MIGRATED_STAMP = Path("/data/vamos/.uid-migrated")
RUNSVDIR_DEFAULT = Path("/etc/runit/runsvdir/default")
RUNIT_SERVICE_DIR = Path("/run/runit/service")
SERVICES_PREPARED_MARKER = Path("/run/vamos-services-prepared")
STACK_PREPARED_MARKER = Path("/run/vamos-stack-prepared")

RESERVED_STACK_DIRS = frozenset({
  "vamos", "ssh", "tmp", "media", "params", "log", "stats",
  "gnss", "persist", "safe_staging", "scons_cache", "github-runner", "lost+found",
})


def _ensure_dir(path: Path, uid: int, gid: int, mode: int) -> None:
  try:
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode):
      path.mkdir(parents=True, exist_ok=True)
      st = path.lstat()
  except FileNotFoundError:
    path.mkdir(parents=True, exist_ok=True)
    st = path.lstat()
  if st.st_uid != uid or st.st_gid != gid:
    os.chown(path, uid, gid)
  if stat.S_IMODE(st.st_mode) != mode:
    os.chmod(path, mode)


def data_dirs() -> None:
  """Prepare /data and /data/vamos scaffolding, auto-link stack, and migrate legacy UID 1010 once."""
  vamos_pw = pwd.getpwnam("vamos")
  vamosd_pw = pwd.getpwnam("vamosd")
  chrony_pw = pwd.getpwnam("chrony")
  vamos_gid = grp.getgrnam("vamos").gr_gid
  vamosd_gid = grp.getgrnam("vamosd").gr_gid
  chrony_gid = grp.getgrnam("chrony").gr_gid

  data = Path("/data")
  _ensure_dir(data, 0, vamos_gid, 0o1775)
  _ensure_dir(data / "ssh", vamos_pw.pw_uid, vamos_gid, 0o700)
  vamos_root = data / "vamos"
  _ensure_dir(vamos_root, 0, vamosd_gid, 0o1775)

  entries = (
    ("root", 0, 0, 0o700),
    ("etc", 0, 0, 0o755),
    ("etc/NetworkManager/system-connections", 0, 0, 0o700),
    ("etc/ssh", 0, 0, 0o700),
    ("bluetooth", 0, 0, 0o700),
    ("chrony", chrony_pw.pw_uid, chrony_gid, 0o750),
    ("update", 0, 0, 0o755),
    ("boot", 0, 0, 0o755),
    ("boot-firmware", 0, 0, 0o700),
    ("clock", 0, 0, 0o755),
    ("hypervisor", 0, 0, 0o755),
    ("wifi", 0, 0, 0o700),
    ("settings", vamosd_pw.pw_uid, vamos_gid, 0o2750),
  )
  for rel, uid, gid, mode in entries:
    _ensure_dir(vamos_root / rel, uid, gid, mode)

  settings_dir = vamos_root / "settings"
  for dirpath, dirnames, filenames in os.walk(settings_dir):
    for name in (*dirnames, *filenames):
      p = Path(dirpath) / name
      st = p.lstat()
      if st.st_uid != vamosd_pw.pw_uid or st.st_gid != vamos_gid:
        os.lchown(p, vamosd_pw.pw_uid, vamos_gid)
      if not stat.S_ISLNK(st.st_mode):
        cur = stat.S_IMODE(st.st_mode)
        want = 0o2750 if stat.S_ISDIR(st.st_mode) else (cur & 0o750) | 0o640
        if cur != want:
          os.chmod(p, want)

  auth_apps = vamos_root / "authorized-apps.json"
  try:
    st = auth_apps.lstat()
    if stat.S_ISREG(st.st_mode):
      if st.st_uid != vamosd_pw.pw_uid or st.st_gid != vamos_gid:
        os.chown(auth_apps, vamosd_pw.pw_uid, vamos_gid)
      if stat.S_IMODE(st.st_mode) != 0o644:
        os.chmod(auth_apps, 0o644)
  except FileNotFoundError:
    pass

  # Legacy stack.json migration
  stack_json = vamos_root / "stack.json"
  launch = data / "launch.sh"
  if launch.is_file() and not launch.is_symlink() and stack_json.is_file():
    m = re.search(r'"path"\s*:\s*"([^"]*)"', stack_json.read_text(errors="replace"))
    if m and m.group(1).startswith("/data/"):
      legacy_name = m.group(1)[len("/data/"):]
      target = data / legacy_name / "launch.sh"
      if legacy_name and "/" not in legacy_name and target.is_file():
        os.chmod(target, 0o755)
        launch.unlink(missing_ok=True)
        os.symlink(f"{legacy_name}/launch.sh", launch)
        os.lchown(launch, vamos_pw.pw_uid, vamos_gid)
  stack_json.unlink(missing_ok=True)

  # Auto-link /data/launch.sh if absent and one stack folder has launch.sh
  if not launch.exists() and not launch.is_symlink():
    candidates = []
    for child in data.iterdir():
      if child.name in RESERVED_STACK_DIRS or child.is_symlink() or not child.is_dir():
        continue
      cand = child / "launch.sh"
      if cand.is_file() and not cand.is_symlink():
        candidates.append(child.name)
    if len(candidates) == 1:
      name = candidates[0]
      os.chmod(data / name / "launch.sh", 0o755)
      os.symlink(f"{name}/launch.sh", launch)
      os.lchown(launch, vamos_pw.pw_uid, vamos_gid)

  # One-time legacy UID 1010 migration check (stamp avoids walking /data every boot)
  if os.path.ismount(data) and not UID_MIGRATED_STAMP.exists():
    found_1010 = False
    for entry in data.iterdir():
      try:
        st = entry.lstat()
        if st.st_uid == 1010 or st.st_gid == 1010:
          found_1010 = True
          break
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
          for sub in entry.iterdir():
            sst = sub.lstat()
            if sst.st_uid == 1010 or sst.st_gid == 1010:
              found_1010 = True
              break
      except OSError:
        continue
      if found_1010:
        break
    if found_1010:
      print("=> Migrating legacy UID 1010 files on /data to vamos", flush=True)
      for dirpath, dirnames, filenames in os.walk(data):
        for name in (*dirnames, *filenames):
          p = Path(dirpath) / name
          try:
            st = p.lstat()
            if st.st_uid == 1010 or st.st_gid == 1010:
              os.lchown(p, vamos_pw.pw_uid, vamos_gid)
          except OSError:
            pass
    try:
      UID_MIGRATED_STAMP.touch(mode=0o644)
    except OSError:
      pass

  # Pre-prepare /data/tmp and remote editor symlinks for service stack on first boot.
  reset_file = data / "__system_reset__"
  reset_active = False
  try:
    st = reset_file.lstat()
    reset_active = stat.S_ISREG(st.st_mode) and st.st_uid == 0
  except FileNotFoundError:
    pass
  home_vamos = Path("/home/vamos")
  if not reset_active and home_vamos.is_dir():
    tmp_dir = data / "tmp"
    if tmp_dir.is_symlink() or (tmp_dir.exists() and not tmp_dir.is_dir()):
      tmp_dir.unlink()
    elif tmp_dir.is_dir():
      for child in tmp_dir.iterdir():
        if child.name == "vscode-server" and child.is_dir() and not child.is_symlink():
          continue
        if child.is_dir() and not child.is_symlink():
          shutil.rmtree(child, ignore_errors=True)
        else:
          try:
            child.unlink()
          except OSError:
            pass
    _ensure_dir(tmp_dir, 0, 0, 0o1777)
    _ensure_dir(tmp_dir / "vscode-server", vamos_pw.pw_uid, vamos_gid, 0o700)
    for name in (".vscode-server", ".cursor-server", ".windsurf-server"):
      link = home_vamos / name
      if link.is_symlink() and os.readlink(link) == "/data/tmp/vscode-server":
        st = link.lstat()
        if st.st_uid != vamos_pw.pw_uid or st.st_gid != vamos_gid:
          os.lchown(link, vamos_pw.pw_uid, vamos_gid)
        continue
      if link.exists() or link.is_symlink():
        if link.is_dir() and not link.is_symlink():
          shutil.rmtree(link, ignore_errors=True)
        else:
          link.unlink()
      os.symlink("/data/tmp/vscode-server", link)
      os.lchown(link, vamos_pw.pw_uid, vamos_gid)
    STACK_PREPARED_MARKER.touch()


def _shadow_entry(text: str) -> str:
  matches = [line for line in text.splitlines() if line.startswith("vamos:")]
  if len(matches) != 1 or len(matches[0].split(":")) != 9 or not matches[0].split(":")[1]:
    raise ValueError("Invalid vamos password record")
  return matches[0]


def _atomic_write_0600(path: Path, text: str) -> None:
  fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
  try:
    with os.fdopen(fd, "w") as output:
      os.fchmod(output.fileno(), 0o600)
      output.write(text)
      output.flush()
      os.fsync(output.fileno())
    os.replace(name, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
      os.fsync(directory)
    finally:
      os.close(directory)
  finally:
    if os.path.exists(name):
      os.unlink(name)


def restore_password() -> None:
  """Same logic as /usr/lib/vamos/persist-password restore, without a Python fork."""
  SAVED_SHADOW.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  with PASSWORD_LOCK.open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    current = SHADOW.read_text()
    current_entry = _shadow_entry(current)
    if SAVED_SHADOW.exists():
      saved = SAVED_SHADOW.read_text()
      saved_entry = _shadow_entry(saved)
      if saved != saved_entry + "\n":
        raise ValueError("Invalid saved password record")
      if saved_entry != current_entry:
        _atomic_write_0600(
          SHADOW,
          "\n".join(saved_entry if line == current_entry else line for line in current.splitlines()) + "\n",
        )
    else:
      _atomic_write_0600(SAVED_SHADOW, current_entry + "\n")


def normalize_hostname(device_name: str) -> str:
  # Match /usr/lib/vamos/set-hostname.sh identically (ASCII lowercase, non-alnum -> '-').
  lowered = device_name.lower()
  out = []
  last_dash = False
  for ch in lowered:
    if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
      out.append(ch)
      last_dash = False
    elif not last_dash:
      out.append("-")
      last_dash = True
  host = "".join(out).strip("-")[:63].rstrip("-")
  return host or "asius-v0"


def set_hostname() -> None:
  try:
    raw = DEVICE_NAME_FILE.read_text(encoding="utf-8", errors="replace")
  except OSError:
    raw = ""
  host = normalize_hostname(raw)
  print(f"hostname: '{host}'", flush=True)
  HOSTNAME_PROC.write_text(host + "\n")


def prepare_services() -> None:
  """Populate /run/runit/service and wrap run scripts inside stage1.py so stage 2 needs no Python start."""
  from vamos import resources

  reset_file = Path("/data/__system_reset__")
  reset_active = False
  try:
    st = reset_file.lstat()
    reset_active = stat.S_ISREG(st.st_mode) and st.st_uid == 0
  except FileNotFoundError:
    pass

  RUNIT_SERVICE_DIR.mkdir(parents=True, exist_ok=True)
  services: list[Path] = []
  for entry in sorted(RUNSVDIR_DEFAULT.iterdir()):
    if not entry.is_symlink():
      continue
    name = entry.name
    if reset_active and not name.startswith("agetty-"):
      continue
    if name == "agetty-ttyAMA0":
      try:
        if not stat.S_ISCHR(Path("/dev/ttyAMA0").stat().st_mode):
          continue
      except FileNotFoundError:
        continue
    elif name == "agetty-ttyMSM0":
      try:
        if not stat.S_ISCHR(Path("/dev/ttyMSM0").stat().st_mode):
          continue
      except FileNotFoundError:
        continue
    services.append(entry)

  # Remove any stale copies if stage 1/2 is re-run
  for svc in services:
    dst = RUNIT_SERVICE_DIR / svc.name
    if dst.exists() or dst.is_symlink():
      shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(svc.resolve(), dst, symlinks=True)

  if not os.access("/data/launch.sh", os.X_OK):
    shutil.rmtree(RUNIT_SERVICE_DIR / "power_monitor", ignore_errors=True)

  if Path("/data/github-runner/.runner").is_file():
    (RUNIT_SERVICE_DIR / "github-runner/down").unlink(missing_ok=True)

  resources.prepare(RUNIT_SERVICE_DIR)
  os.utime(RUNIT_SERVICE_DIR, (1, 1))
  SERVICES_PREPARED_MARKER.touch()


def main(argv=None) -> int:
  args = list(sys.argv[1:] if argv is None else argv)
  if not args:
    return 2
  for step in args:
    if step == "data-dirs":
      data_dirs()
    elif step == "password":
      restore_password()
    elif step == "hostname":
      set_hostname()
    elif step == "prepare-services":
      prepare_services()
    else:
      print(f"vamos-boot-setup: unknown step {step!r}", file=sys.stderr)
      return 2
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
