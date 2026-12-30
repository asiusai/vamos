#!/usr/local/venv/bin/python3 -IS
"""Run the Python steps of runit stage 1 in one process.

Six separate Python starts took 1.0 s of a 1.4 s stage 1. Stage 1 starts this
helper once, writes one step name for each line, and reads one status line.
The helper loads the code of later steps while stage 1 does its shell work.
"""
import importlib
import os
import select
import sys

sys.path.insert(0, "/usr/lib")

# Step name, module, arguments. The order is the order of use in stage 1.
STEPS = {
  "watchdog": ("vamos.boot", ["early"]),
  "resources": ("vamos.resources", ["initialize"]),
  "clock": ("vamos.clock", ["restore"]),
  "boot-state": ("vamos.boot", ["stage1-state"]),
  "data-dirs": ("vamos.boot_setup", ["data-dirs"]),
  "password": ("vamos.boot_setup", ["password"]),
  "identity": ("vamos.identity", ["initialize"]),
  "login": ("vamos.physical_login", []),
  "hostname": ("vamos.boot_setup", ["hostname"]),
  "prepare-services": ("vamos.boot_setup", ["prepare-services"]),
}


def run_step(name: str, steps=STEPS) -> int:
  if name not in steps:
    print(f"vamos-stage1: unknown step {name!r}", file=sys.stderr)
    return 2
  module, arguments = steps[name]
  try:
    result = importlib.import_module(module).main(list(arguments))
    return result if isinstance(result, int) else 0
  except SystemExit as error:
    if error.code is None or isinstance(error.code, int):
      return error.code or 0
    print(f"vamos-stage1: {name}: {error.code}", file=sys.stderr)
    return 1
  except Exception:
    import traceback
    traceback.print_exc()
    return 1


def serve(commands: int, replies: int, steps=STEPS) -> None:
  pending = list(dict.fromkeys(module for module, _ in steps.values()))
  buffer = b""
  while True:
    # Load the code of the next steps while no step waits.
    while pending and b"\n" not in buffer and not select.select([commands], [], [], 0)[0]:
      try:
        importlib.import_module(pending.pop(0))
      except Exception:
        pass
    while b"\n" not in buffer:
      data = os.read(commands, 4096)
      if not data:
        return
      buffer += data
    line, buffer = buffer.split(b"\n", 1)
    name = line.decode("ascii", "replace").strip()
    if not name:
      continue
    code = run_step(name, steps)
    sys.stdout.flush()
    sys.stderr.flush()
    os.write(replies, b"ok\n" if code == 0 else f"fail {code}\n".encode())


def main() -> int:
  # Step output goes to the console. Only status lines use the reply pipe.
  replies = os.dup(1)
  os.set_inheritable(replies, False)
  os.dup2(2, 1)
  serve(0, replies)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
