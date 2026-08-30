"""Shared `jarvis.brain` logger — human-tailable ERROR log for conversational-brain
failures. Mirrors core/guardrails.py::_make_logger so brain errors follow the same
convention as the guardrails audit log. Used by core/jarvis.py (the except) and
core/api_error_monitor.py (the api_errors summary) — kept in its own tiny module so
the lightweight monitor need not import the heavy brain."""
import logging
from logging.handlers import RotatingFileHandler

from config.config import LOGS_DIR


def get_brain_logger() -> logging.Logger:
    log = logging.getLogger("jarvis.brain")
    if log.handlers:
        return log
    log.setLevel(logging.ERROR)
    log.propagate = False
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(
            LOGS_DIR / "brain.log", maxBytes=1_000_000, backupCount=3,
        )
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    except Exception:
        log.addHandler(logging.NullHandler())
    return log
