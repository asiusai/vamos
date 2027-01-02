"""CLI helper for VamOS `powerd` (`/run/vamos/powerd.sock`)."""
import argparse
import json
import socket
import struct
import sys

POWERD_SOCK = "/run/vamos/powerd.sock"
OP_GET_STATE = 0x0001
OP_SET_PROFILE = 0x0002
PROFILE_MAP = {"on": 0, "idle": 0, "off": 1, "active": 1, "full": 2, "build": 2}
STATE_STRUCT = struct.Struct("<Q8f2ffffIIH7B23s4s")
assert STATE_STRUCT.size == 104


def _rpc(opcode: int, payload: bytes = b"") -> bytes:
  with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(2.0)
    s.connect(POWERD_SOCK)
    s.sendall(struct.pack("<IHH", len(payload), opcode, 0) + payload)
    hdr = b""
    while len(hdr) < 8:
      chunk = s.recv(8 - len(hdr))
      if not chunk:
        raise RuntimeError("powerd closed connection")
      hdr += chunk
    length, _, _ = struct.unpack("<IHH", hdr)
    out = b""
    while len(out) < length:
      chunk = s.recv(length - len(out))
      if not chunk:
        raise RuntimeError("powerd truncated reply")
      out += chunk
    return out


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  cmds = parser.add_subparsers(dest="command", required=True)
  p = cmds.add_parser("power-save", help="Select powerd CPU/power profile")
  p.add_argument("state", choices=tuple(PROFILE_MAP))
  cmds.add_parser("status", help="Print powerd thermal, voltage, and fan snapshot")
  args = parser.parse_args()
  if args.command == "power-save":
    _rpc(OP_SET_PROFILE, bytes([PROFILE_MAP[args.state]]))
    return 0
  raw = _rpc(OP_GET_STATE)
  fields = STATE_STRUCT.unpack(raw[:STATE_STRUCT.size])
  serial_len = min(fields[23], 23)
  serial = fields[24][:serial_len].decode("ascii", "replace")
  print(json.dumps({
    "maxTempC": round(fields[13], 2),
    "voltageMv": fields[14],
    "currentMa": fields[15],
    "fanRpm": fields[16],
    "fanPct": fields[17],
    "thermalStatus": fields[18],
    "ignition": bool(fields[19]),
    "profile": fields[20],
    "sshActive": bool(fields[21]),
    "busy": bool(fields[22]),
    "serial": serial,
  }))
  return 0


if __name__ == "__main__":
  sys.exit(main())
