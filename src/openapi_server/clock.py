"""The one place the server asks for the current time.

Every time-dependent rule (hold expiry, "showing has started", JWT expiry) reads
`now()` and passes it to SQL as a parameter, instead of using Postgres `now()`.
That keeps the database and the app on the same clock, and lets the tests
control time with freezegun.
"""

from datetime import datetime, timezone


def now() -> datetime:
    return datetime.now(timezone.utc)
