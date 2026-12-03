"""Limits shared by the emails people can ask for (verification codes,
password reset links), so asking again can't flood an inbox or buy more
guesses."""

from datetime import datetime, timedelta
from typing import Protocol

# A new email is only sent this long after the last one of its kind.
RESEND_AFTER = timedelta(seconds=60)
# Daily counts run in a window that restarts a day after it began.
DAILY_WINDOW = timedelta(days=1)


class TooManyTries(Exception):
    """A daily limit is reached: nothing more until `retry_at`."""

    def __init__(self, message: str, retry_at: datetime) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class Windowed(Protocol):
    window_started_at: datetime


def restart_day(row: Windowed, now: datetime, *counters: str) -> None:
    """Starts a new daily window on `row`, zeroing `counters`, if the last
    one is over."""
    if now - row.window_started_at >= DAILY_WINDOW:
        row.window_started_at = now
        for counter in counters:
            setattr(row, counter, 0)


def retry_at(row: Windowed) -> datetime:
    return row.window_started_at + DAILY_WINDOW
