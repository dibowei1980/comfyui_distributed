import logging
import sys

from shared.logging.json_formatter import JsonLogFormatter


def init_logging(level: str, service: str, env: str) -> None:
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(level.upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter(service=service, env=env))
    root_logger.addHandler(handler)
