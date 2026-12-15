"""VamOS device settings: one file per key.

Persistent keys live in /data/vamos/settings. Runtime keys live in /run/vamos/settings and end at reboot.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

DATA_ROOT = Path(os.environ.get("VAMOS_DATA", "/data/vamos"))
RUN_ROOT = Path(os.environ.get("VAMOS_AGENT_RUN", "/run/vamos/agent"))

# name: (type, default, runtime)
KEYS: dict[str, tuple[type, Any, bool]] = {
  "ApiEnabled": (bool, True, False),
  "ApiHost": (str, "https://api.asius.ai", False),
  "AppTerminalEnabled": (bool, False, True),
  "BluetoothPairingUntil": (int, None, True),
  "DeviceName": (str, None, False),
  "GithubSshKeys": (str, None, False),
  "GithubUsername": (str, None, False),
  "PhysicalPasswordLogin": (bool, True, False),
  "SshEnabled": (bool, False, False),
}


def _path(key: str) -> Path:
  if key not in KEYS:
    raise KeyError(f"Unknown setting {key}")
  return (RUN_ROOT if KEYS[key][2] else DATA_ROOT) / "settings" / key


def _encode(key: str, value: Any) -> bytes:
  kind = KEYS[key][0]
  if kind is bool:
    if not isinstance(value, bool):
      raise ValueError(f"{key} must be a boolean")
    return b"1" if value else b"0"
  if kind is int:
    if isinstance(value, bool) or not isinstance(value, int):
      raise ValueError(f"{key} must be an integer")
    return str(value).encode()
  if kind is str:
    if not isinstance(value, str):
      raise ValueError(f"{key} must be a string")
    return value.encode()
  return json.dumps(value, separators=(",", ":")).encode()


def _decode(key: str, raw: bytes) -> Any:
  kind = KEYS[key][0]
  if kind is bool:
    return raw[:1] == b"1"
  if kind is int:
    return int(raw.decode())
  if kind is str:
    return raw.decode()
  return json.loads(raw)


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
  try:
    with os.fdopen(fd, "wb") as output:
      os.fchmod(output.fileno(), mode)
      output.write(data)
      output.flush()
      os.fsync(output.fileno())
    os.replace(temporary, path)
  except BaseException:
    Path(temporary).unlink(missing_ok=True)
    raise


class Settings:
  """Small subset of the openpilot Params API, for code moved from openpilot."""

  def get(self, key: str, return_default: bool = False) -> Any:
    try:
      return _decode(key, _path(key).read_bytes())
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
      return KEYS[key][1] if return_default else None

  def get_bool(self, key: str) -> bool:
    return bool(self.get(key, return_default=True))

  def put(self, key: str, value: Any, block: bool = True) -> None:
    atomic_write(_path(key), _encode(key, value))

  def put_bool(self, key: str, value: bool, block: bool = True) -> None:
    self.put(key, bool(value))

  def remove(self, key: str) -> None:
    _path(key).unlink(missing_ok=True)

  def get_param_path(self, key: str) -> str:
    return str(_path(key))


def Params() -> Settings:  # noqa: N802  keeps moved call sites readable
  return Settings()
