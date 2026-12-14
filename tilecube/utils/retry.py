"""Retry with exponential backoff."""
from __future__ import annotations

import logging
import time
from functools import wraps

log = logging.getLogger("tilecube")


def retry(times: int = 4, delay: float = 5.0, backoff: float = 2.0, exceptions: tuple = (Exception,)):
    """Retry a function with exponential backoff on the given exceptions."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            wait = delay
            for attempt in range(1, times + 1):
                try:
                    return fn(*args, **kwargs)
                except exceptions as exc:
                    if attempt == times:
                        raise
                    log.warning("%s failed (attempt %d/%d): %s — retrying in %.0fs", fn.__name__, attempt, times, exc, wait)
                    time.sleep(wait)
                    wait *= backoff
        return wrapper
    return deco
