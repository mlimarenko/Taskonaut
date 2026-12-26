"""Body-free startup and stall timings. No SQL, prompts, tokens or locals."""
import asyncio
from datetime import datetime, UTC
import logging
from pathlib import Path
import threading
import time
import traceback

from taskonaut.structured_logging import log_event

log = logging.getLogger('uvicorn.error.taskonaut.scheduling')
_database_warning_at = 0.0
_warning_lock = threading.Lock()


def record(event, **fields):
    log_event(event, str(fields.pop('message', event.replace('_', ' '))), **fields)


def elapsed_ms(started):
    return round(max(0, time.monotonic() - started) * 1000, 2)


def age_ms(stamp):
    try:
        return round(max(0, (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()) * 1000, 2)
    except (ValueError, TypeError):
        return None


def slow_database(started, *, backend, checkout_ms=None):
    global _database_warning_at
    duration = elapsed_ms(started)
    if duration < 100:
        return
    # Bound log volume across concurrent request threads. Stack summaries
    # contain code locations only; never format source lines or query values.
    with _warning_lock:
        current = time.monotonic()
        if current < _database_warning_at:
            return
        _database_warning_at = current + 10
    try:
        asyncio.get_running_loop()
        on_event_loop = True
    except RuntimeError:
        on_event_loop = False
    stack = [{'file': Path(frame.filename).name, 'function': frame.name, 'line': frame.lineno}
             for frame in traceback.extract_stack(limit=8)[:-1]]
    fields = {'backend': backend, 'duration_ms': duration, 'on_event_loop': on_event_loop, 'stack': stack}
    if backend == 'postgresql':
        # If context entry failed, the whole scope was spent acquiring the connection.
        fields['checkout_ms'] = duration if checkout_ms is None else checkout_ms
        fields['checkout_ok'] = checkout_ms is not None
    log_event('db.slow_query', 'slow database query', level='warn', **fields)


async def watch_event_loop(*, interval=1.0, threshold=0.5):
    while True:
        started, cpu = time.monotonic(), time.process_time()
        await asyncio.sleep(interval)
        elapsed = time.monotonic() - started
        if elapsed - interval >= threshold:
            log_event('event_loop_lag', 'event loop lag', level='warn', lag_ms=round((elapsed - interval) * 1000, 2),
                      interval_ms=round(elapsed * 1000, 2), process_cpu_ms=round((time.process_time() - cpu) * 1000, 2))
