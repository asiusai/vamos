"""The device type that the agent reports to apps: "asius-" and the model from /usr/bin/device-type (for example asius-v0)."""
import functools
import subprocess


@functools.cache
def device_type() -> str:
  try:
    model = subprocess.run(["device-type"], capture_output=True, text=True, timeout=5, check=True).stdout.strip()
  except (OSError, subprocess.SubprocessError):
    model = ""
  return f"asius-{model or 'unknown'}"
