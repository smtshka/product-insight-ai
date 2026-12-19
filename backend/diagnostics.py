"""Allowlisted events for the single-process public demo. Never format caller data."""
import json
import logging
from datetime import datetime, timezone
from threading import Lock
from time import monotonic

log = logging.getLogger(__name__)
_PHASES = {
    "startup_recovery_complete": "recovery",
    "startup_recovery_failed": "recovery",
    "startup_cleanup_complete": "cleanup",
    "startup_cleanup_failed": "cleanup",
    "queue_database_unavailable": "worker",
    "queue_internal_error": "worker",
    "request_database_unavailable": "http",
    "request_internal_error": "http",
}


class PublicEvents(logging.Filter):
    """Share one bounded throttle between workers, with no request or session IDs."""

    def __init__(self):
        super().__init__()
        self.last = {}
        self.lock = Lock()

    def filter(self, record):
        code = record.msg
        if type(code) is not str or code not in _PHASES or record.args:
            return False
        with self.lock:
            now = monotonic()
            if code in self.last and now - self.last[code] < 60:
                return False
            self.last[code] = now
        record.exc_info = record.exc_text = record.stack_info = None
        record.msg = json.dumps({
            "utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": code, "phase": _PHASES[code], "mode": "demo",
        }, separators=(",", ":"))
        return True


class _SafeStream(logging.StreamHandler):
    def handleError(self, record):
        # A broken stream must not print the active exception or traceback to stderr.
        pass


def configure(worker_logger, *, stream=None):
    # Only the public entry point installs this handler. Leave the root logger alone.
    handler = _SafeStream(stream)
    events = PublicEvents()
    log.setLevel(logging.INFO)
    for logger in (log, worker_logger):
        logger.addFilter(events)
        logger.addHandler(handler)
        logger.propagate = False
