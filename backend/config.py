"""
Settings, read once from the environment at import time.

Every value has a working default so the app starts with no .env at all - a
reviewer can clone and run. Defaults are development-safe, not production-safe;
JWT_SECRET is the one that genuinely must be overridden when deployed, and
main.py logs a warning if it has not been.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """
    Read .env into os.environ, without the python-dotenv dependency.

    The submission guidelines ask for minimal dependencies, and this is about
    fifteen lines of parsing. Real environment variables always win over the
    file, which is what lets a hosting provider's dashboard override .env.
    """
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return

    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv()


def _int(name: str, default: int) -> int:
    """Read an int from the environment, falling back if it is missing or junk."""
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _path(name: str, default: str) -> str:
    """
    Read a filesystem path, anchoring a relative one to the project root.

    Applying BASE_DIR only to the defaults would not be enough. .env.example
    ships DB_PATH=booking.db, and a bare relative path resolves against whatever
    directory the process was started in - so launching uvicorn from a
    subdirectory would quietly create a second, empty database beside the
    seeded one and leave you wondering where the demo data went. Anchoring here
    makes the setting mean the same thing wherever the app is launched from.

    Absolute paths are passed through untouched, which is what a deployment with
    a mounted disk will supply.
    """
    value = os.environ.get(name, default)
    return value if os.path.isabs(value) else str(BASE_DIR / value)


# --- Storage ---------------------------------------------------------------
DB_PATH = _path("DB_PATH", "booking.db")

# --- Auth ------------------------------------------------------------------
JWT_SECRET = os.environ.get("JWT_SECRET", "dev-secret-change-me")
JWT_TTL_HOURS = _int("JWT_TTL_HOURS", 12)

# --- Timers ----------------------------------------------------------------
# How long a customer keeps seats while checking out. The spec's example is
# 10 minutes; the default here is 10 minutes but the demo seed and the tests
# both override it, because nobody wants to wait 10 real minutes to watch an
# expiry work.
HOLD_TTL_SECONDS = _int("HOLD_TTL_SECONDS", 600)

# How long a waitlisted customer has to claim a seat freed by a cancellation.
# Deliberately shorter than a hold: the seat is dead inventory while it waits,
# and there may be a queue of people behind this one who would take it.
OFFER_TTL_SECONDS = _int("OFFER_TTL_SECONDS", 300)

# How often the background sweeper looks for expired holds and offers.
# This is a latency knob, not a correctness knob - expiry is decided by
# comparing expires_at, so a slow sweep delays the seat-map update and the
# waitlist promotion, but can never let an expired hold block a booking.
SWEEP_INTERVAL_SECONDS = _int("SWEEP_INTERVAL_SECONDS", 5)

# --- Email -----------------------------------------------------------------
# "smtp" sends for real; "file" writes a complete .eml to outbox/.
# Defaulting to file mode means every flow in the app is demonstrable with zero
# credentials, which matters because a reviewer will not have SMTP set up.
MAIL_MODE = os.environ.get("MAIL_MODE", "file").lower()
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = _int("SMTP_PORT", 587)
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
MAIL_FROM = os.environ.get("MAIL_FROM", "tickets@example.com")
OUTBOX_DIR = _path("OUTBOX_DIR", "outbox")

# Base URL used to build the waitlist claim link inside emails. In file mode
# the link still works - it points at wherever the app is running.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000")

# --- Display ---------------------------------------------------------------
# Minutes east of UTC, used only when formatting dates for humans in emails.
# Stored as an offset rather than a zone name because zoneinfo needs the tzdata
# package on Windows, and this project is meant to install with nothing extra.
# 330 = IST. Consequence: a venue in a DST-observing region reads an hour out
# for part of the year. Noted in the README's limitations.
DISPLAY_UTC_OFFSET_MINUTES = _int("DISPLAY_UTC_OFFSET_MINUTES", 330)
