import importlib.util
import os
from pathlib import Path
from unittest.mock import patch

import pytest

spec = importlib.util.spec_from_file_location('vamos_identity', Path(__file__).resolve().parents[1] / 'userspace/root/usr/lib/vamos/identity.py')
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


@pytest.fixture
def volume(tmp_path, monkeypatch):
  monkeypatch.setattr(identity, 'KEY', tmp_path / 'asius/identity.seed')
  monkeypatch.setattr(identity, 'MARKER', tmp_path / '.provisioned')
  monkeypatch.setattr(identity, 'CERTIFICATE', tmp_path / 'device-certificate')
  # Tests run as an ordinary user; production runs as root.
  monkeypatch.setattr(identity.os, 'chown', lambda *args: None)
  original_fchown = os.fchown
  monkeypatch.setattr(identity.os, 'fchown', lambda fd, uid, gid: original_fchown(fd, os.getuid(), os.getgid()))
  return tmp_path


def test_first_boot_and_repeat_preserve_the_identity(volume):
  first = identity.provision(os.getuid(), os.getgid())
  original = identity.KEY.read_bytes()
  second = identity.provision(os.getuid(), os.getgid())
  assert first == second
  assert len(original) == 104
  assert identity.KEY.read_bytes() == original
  assert identity.KEY.stat().st_mode & 0o7777 == 0o400
  assert identity.KEY.parent.stat().st_mode & 0o7777 == 0o700
  assert identity.key_access_ok(os.getuid(), os.getgid())


def test_wrong_key_access_is_detected_and_fixed(volume, monkeypatch):
  identity.provision(os.getuid(), os.getgid())
  identity.KEY.chmod(0o644)
  identity.KEY.parent.chmod(0o750)
  assert not identity.key_access_ok(os.getuid(), os.getgid())
  identity.fix_key_access(os.getuid(), os.getgid())
  assert identity.key_access_ok(os.getuid(), os.getgid())
  assert not identity.key_access_ok(os.getuid() + 1, os.getgid())


def test_missing_and_corrupt_identity_do_not_generate_replacements(volume):
  identity.provision(os.getuid(), os.getgid())
  identity.KEY.chmod(0o600)  # root writes the 0400 file in production
  identity.KEY.write_text('corrupt')
  with pytest.raises(ValueError):
    identity.provision(os.getuid(), os.getgid())
  identity.KEY.unlink()
  with pytest.raises(ValueError, match='missing'):
    identity.provision(os.getuid(), os.getgid())
  assert not identity.KEY.exists()


def test_entropy_failure_and_interrupted_provisioning(volume):
  with patch.object(identity, 'secure_key', side_effect=OSError('no entropy')):
    with pytest.raises(OSError):
      identity.provision(os.getuid(), os.getgid())
  assert not identity.KEY.exists()
  first = identity.provision(os.getuid(), os.getgid())
  identity.MARKER.unlink()
  assert identity.provision(os.getuid(), os.getgid()) == first


def test_explicit_replacement_and_import(volume):
  first = identity.provision(os.getuid(), os.getgid())
  replacement = identity.secure_key()
  identity.provision(os.getuid(), os.getgid(), replacement)
  assert identity.load_key(identity.KEY) == replacement
  assert first != replacement


def test_root_damage_and_invalid_import_are_rejected(volume):
  identity.provision(os.getuid(), os.getgid())
  identity.KEY.chmod(0o600)  # root writes the 0400 file in production
  original = identity.KEY.read_bytes()
  for offset in range(len(original)):
    damaged = bytearray(original)
    damaged[offset] ^= 1
    identity.KEY.write_bytes(damaged)
    with pytest.raises(ValueError):
      identity.load_key(identity.KEY)
  identity.KEY.write_bytes(original)
  for seed in [b'', b'\x00' * 32, b'\x00' * 65]:
    with pytest.raises(ValueError):
      identity.provision(os.getuid(), os.getgid(), seed)
    assert identity.KEY.read_bytes() == original


def test_symlink_is_rejected(volume):
  identity.KEY.parent.mkdir()
  identity.KEY.symlink_to(volume / 'other')
  with pytest.raises(ValueError, match='symlinks'):
    identity.provision(os.getuid(), os.getgid())


def test_empty_gpt_partition_metadata_is_not_a_filesystem(volume, monkeypatch):
  from types import SimpleNamespace
  device = volume / 'disk6'
  with device.open('wb') as stream:
    stream.truncate(identity.SIZE)
  mount = volume / 'mount'
  monkeypatch.setattr(identity, 'PERSIST', mount)
  monkeypatch.setattr(identity, 'identity_device', lambda: device)
  monkeypatch.setattr(identity.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(stdout='DEVNAME=/dev/sda6\nPART_ENTRY_NAME=persist\n'))
  commands = []
  monkeypatch.setattr(identity, 'command', lambda *args: commands.append(args))
  identity.mount_identity()
  assert commands[0][:2] == ('mkfs.ext4', '-F')
  assert commands[1][0] == 'mount'
  assert 'ro,nosuid,nodev,noexec' in commands[1]


def certificate(payload):
  import base64
  import json
  segment = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b'=').decode()
  return f'{segment}.c2lnbmF0dXJl'


def test_certificate_install_checks_identity_and_serial(volume):
  device = '7Ldm3H8sV1sBnqXx2qQyTBdgBDLnUC8d7rWgXo9wJbfD'
  good = certificate({'type': 'asius-device-certificate', 'v': 1, 'kid': '0' * 16, 'device': device, 'serial': '3615161049', 'iat': 1})
  with pytest.raises(ValueError, match='another device'):
    identity.install_certificate(good, 'Other' + device[5:], '3615161049')
  with pytest.raises(ValueError, match='another SoC serial'):
    identity.install_certificate(good, device, '1')
  for bad in ('', 'x', 'a.b.c', certificate({'type': 'other', 'v': 1}), 'A' * 9000 + '.b'):
    with pytest.raises(ValueError):
      identity.install_certificate(bad, device, '3615161049')
  assert not identity.CERTIFICATE.exists()
  identity.install_certificate(good, device, '3615161049')
  assert identity.CERTIFICATE.read_text() == good + '\n'
  assert identity.CERTIFICATE.stat().st_mode & 0o7777 == 0o444
