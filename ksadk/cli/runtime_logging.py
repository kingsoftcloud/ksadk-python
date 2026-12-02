"""Defaults for CLI-hosted business logs, without claiming the root handler."""

from __future__ import annotations

import logging
import os


class _RuntimeFallback(logging.StreamHandler):
    """Used by logging only when no logger in the propagation chain has a handler."""


def configure_runtime_logging() -> None:
    root = logging.getLogger()
    # Leave configured applications alone, including a custom/disabled lastResort.
    # Keeping root.handlers empty lets an agent's later basicConfig take ownership.
    if root.handlers or logging.lastResort is not logging._defaultLastResort:
        return
    value = os.getenv("LOG_LEVEL", "").strip().upper() or "INFO"
    level = logging.getLevelNamesMapping().get(value)
    invalid = level is None
    if invalid:
        level = logging.INFO
    handler = _RuntimeFallback()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.lastResort = handler
    if root.level == logging.WARNING:
        root.setLevel(level)
    if invalid:
        logging.getLogger(__name__).warning("Invalid LOG_LEVEL; using INFO")
