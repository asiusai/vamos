"""vamosd: app transports, pairing, device methods, button and LEDs, and the program socket."""
from __future__ import annotations

import asyncio
import signal
import sys
import threading

from vamos.vamosd import agent_tools, bluetoothd, leds, pairing_mode, relay, relayd, speech
from vamos.vamosd.device_name import get_device_name, sync_device_hostname
from vamos.vamosd.log import log
from vamos.vamosd.program import program


def send_peer(to: str, body: dict) -> None:
  engine = bluetoothd.active_engine
  if engine is not None and engine.post(to, body):
    return
  relay.send_peer_payload(to, body)


def _thread(target, *args, name: str, stop: threading.Event, on_exit) -> threading.Thread:
  def run():
    try:
      target(*args)
    except Exception:
      log.exception("agent.thread_failed name=%s", name)
    finally:
      if not stop.is_set():
        log.event("agent.thread_exited_early", name=name)
        on_exit()
  thread = threading.Thread(target=run, daemon=True, name=name)
  thread.start()
  return thread


def _can_run_commands(peer: str) -> bool:
  return bool((relayd.app_permissions(peer) or {}).get("write"))


def _on_program_change() -> None:
  if program.busy() is None:
    return
  pairing_mode.disable_pairing_mode()
  def close_terminals() -> None:
    relay.terminal_manager.close_all()
    agent_tools.commands.close_all()
    engine = bluetoothd.active_engine
    if engine is not None:
      engine.terminal_manager.close_all()
  threading.Thread(target=close_terminals, daemon=True, name="busy-cleanup").start()


def main() -> int:
  stop = threading.Event()
  thread_failed = threading.Event()
  wake_lock = threading.Lock()
  wake_ref: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

  def on_thread_exit() -> None:
    thread_failed.set()
    with wake_lock:
      ref = wake_ref[0] if wake_ref else None
    if ref is not None:
      loop, done = ref
      if not loop.is_closed():
        loop.call_soon_threadsafe(done.set)

  program.peer_sender = send_peer
  program.on_change = _on_program_change
  try:
    sync_device_hostname(get_device_name())
  except Exception:
    log.exception("agent.hostname_failed")

  _thread(program.serve, stop, name="program", stop=stop, on_exit=on_thread_exit)
  _thread(relayd.run, name="relay", stop=stop, on_exit=on_thread_exit)
  _thread(leds.run, stop, name="leds", stop=stop, on_exit=on_thread_exit)
  _thread(speech.run, stop, name="speech", stop=stop, on_exit=on_thread_exit)
  _thread(agent_tools.watch_commands, stop, _can_run_commands, name="commands", stop=stop, on_exit=on_thread_exit)

  async def bluetooth() -> None:
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    with wake_lock:
      wake_ref.append((loop, done))
    if thread_failed.is_set():
      done.set()
    for sig in (signal.SIGINT, signal.SIGTERM):
      loop.add_signal_handler(sig, done.set)
    try:
      await bluetoothd.run_bluez(done)
    finally:
      with wake_lock:
        wake_ref.clear()

  log.event("agent.started")
  try:
    asyncio.run(bluetooth())
  finally:
    stop.set()
    agent_tools.commands.close_all()
  # Any thread that ends early is a fault: runit restarts the agent.
  return 1 if thread_failed.is_set() else 0


if __name__ == "__main__":
  sys.exit(main())
