from pathlib import Path
import threading

from vamos.vamosd.pqc import BASE58, ROOT_FILE_BYTES, RootIdentity

IDENTITY_HASH_BYTES = 32
IDENTITY_LEN = 44
PRIVATE_KEY_PATH = Path("/persist/asius/identity.seed")
_KEY_CACHE_LOCK = threading.Lock()
_KEY_CACHE: tuple[tuple[Path, int, int, int], RootIdentity] | None = None


def private_key_path() -> Path:
  return PRIVATE_KEY_PATH


def base58_decode(value: str) -> int:
  decoded = 0
  for char in value:
    decoded *= 58
    decoded += BASE58.index(char)
  return decoded


def identity_to_bytes(value: str) -> bytes:
  if len(value) != IDENTITY_LEN or not all(char in BASE58 for char in value):
    raise ValueError("invalid identity")

  decoded = base58_decode(value)
  if decoded >= 1 << (IDENTITY_HASH_BYTES * 8):
    raise ValueError("invalid identity")
  return decoded.to_bytes(IDENTITY_HASH_BYTES, "big")


def is_identity(value: str | None) -> bool:
  if value is None:
    return False
  try:
    identity_to_bytes(value)
    return True
  except Exception:
    return False


def get_device_private_key() -> RootIdentity:
  global _KEY_CACHE
  path = private_key_path()
  st = path.stat()
  stamp = (path, st.st_ino, st.st_mtime_ns, st.st_size)
  with _KEY_CACHE_LOCK:
    cached = _KEY_CACHE
    if cached is not None and cached[0] == stamp:
      return cached[1]
  with path.open('rb') as source:
    identity = RootIdentity.from_file_bytes(source.read(ROOT_FILE_BYTES + 1))
  with _KEY_CACHE_LOCK:
    _KEY_CACHE = (stamp, identity)
  return identity


def get_device_identity() -> str:
  # vamos-identity provisions the identity at boot. Never create a key here.
  return get_device_private_key().identity()
