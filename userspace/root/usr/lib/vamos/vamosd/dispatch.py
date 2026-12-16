"""The agent's app method table and shared argument checks."""
import math
from typing import Any

from vamos.vamosd.rpc import Dispatcher

dispatcher = Dispatcher()


def _string(value: Any) -> bool:
  return isinstance(value, str)


def _json_value(value: Any) -> bool:
  if value is None or isinstance(value, (str, bool, int)):
    return True
  if isinstance(value, float):
    return math.isfinite(value)
  if isinstance(value, list):
    return all(_json_value(item) for item in value)
  return isinstance(value, dict) and all(isinstance(key, str) and _json_value(item) for key, item in value.items())
