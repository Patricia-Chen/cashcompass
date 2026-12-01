"""Structured-ish logging. One format, request ids, no PII in the message."""
from __future__ import annotations

import logging
import sys

FORMAT = "%(asctime)s %(levelname)-7s %(name)s %(message)s"
_DATEFMT = "%H:%M:%S"


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper() if level.upper() in logging._nameToLevel else logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(FORMAT, datefmt=_DATEFMT))
    root.handlers = [handler]
    # Third-party libraries are noisy at INFO and irrelevant to a product trace.
    for noisy in ("httpx", "httpcore", "litellm", "apscheduler", "urllib3", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)