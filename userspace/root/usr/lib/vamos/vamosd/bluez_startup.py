"""Startup gating for asynchronous BlueZ D-Bus activation."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


async def wait_for_owned_adapter(
    has_owner: Callable[[], Awaitable[bool]],
    find_adapter: Callable[[], Awaitable[str]],
    changed: asyncio.Event,
    stop: asyncio.Event,
    retry_seconds: float,
    retry_exceptions: tuple[type[BaseException], ...],
) -> str | None:
  """Do not query BlueZ until its D-Bus name has an owner."""
  while not stop.is_set():
    changed.clear()
    try:
      if await has_owner():
        try:
          return await find_adapter()
        except retry_exceptions:
          pass
    except retry_exceptions:
      pass

    stop_task = asyncio.create_task(stop.wait())
    changed_task = asyncio.create_task(changed.wait())
    try:
      await asyncio.wait((stop_task, changed_task), timeout=retry_seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
      for task in (stop_task, changed_task):
        if not task.done():
          task.cancel()
          try:
            await task
          except asyncio.CancelledError:
            pass
  return None
