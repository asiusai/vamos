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


def _thread(target, *args, name: str) -> threading.Thread:
  def run():
    try:
      target(*args)
    except Exception:
      log.exception("agent.thread_failed name=%s", name)
      raise
  thread = threading.Thread(target=run, daemon=True, name=name)
  thread.start()
  return thread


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
  program.peer_sender = send_peer
  program.on_change = _on_program_change
  try:
    sync_device_hostname(get_device_name())
  except Exception:
    log.exception("agent.hostname_failed")

  threads = [
    _thread(program.serve, stop, name="program"),
    _thread(relayd.run, name="relay"),
    _thread(leds.run, stop, name="leds"),
    _thread(speech.run, stop, name="speech"),
  ]

  async def bluetooth() -> None:
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
      loop.add_signal_handler(sig, done.set)
    await bluetoothd.run_bluez(done)

  log.event("agent.started")
  try:
    asyncio.run(bluetooth())
  finally:
    stop.set()
  # Any thread that ends early is a fault: runit restarts the agent.
  return 0 if all(thread.is_alive() for thread in threads[:1]) else 1


if __name__ == "__main__":
  sys.exit(main())
