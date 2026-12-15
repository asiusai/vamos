"""Agent log: one line per event on stderr. runit sends it to the service log."""
import json
import logging
import sys

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
_logger = logging.getLogger("vamos-agent")


class _Log:
  def event(self, event: str, /, **fields) -> None:
    _logger.info("%s %s", event, json.dumps(fields, default=str, separators=(",", ":")))

  def info(self, message: str, *args) -> None:
    _logger.info(message, *args)

  def warning(self, message: str, *args) -> None:
    _logger.warning(message, *args)

  def error(self, message: str, *args) -> None:
    _logger.error(message, *args)

  def exception(self, message: str, *args) -> None:
    _logger.exception(message, *args)

  def debug(self, message: str, *args) -> None:
    _logger.debug(message, *args)

  def bind(self, **fields) -> None:
    pass


cloudlog = _Log()
