"""
SQLite access: connections, schema setup, and the write-transaction helper that
the concurrency guarantee depends on.

Design notes worth knowing before reading further:

  One connection per operation, not one global connection. SQLite connections
  are cheap to open (microseconds against a local file) and sharing one across
  threads means serialising every read behind every write. FastAPI runs sync
  endpoints in a thread pool, so a shared connection would also need
  check_same_thread=False, which trades a clear error for a silent data race.

  WAL journal mode, set once at startup. In the default rollback journal a
  writer blocks all readers. Under WAL, readers see a consistent snapshot while
  a write is in flight - which is what makes the seat map stay responsive while
  people are booking. This is the single highest-value line in the file.
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import config

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def connect() -> sqlite3.Connection:
    """Open a connection with the settings the rest of the code assumes."""
    connection = sqlite3.connect(
        config.DB_PATH,
        # If another connection holds the write lock, wait this long before
        # giving up. Without it, a concurrent booking raises "database is
        # locked" instead of simply queueing for a few milliseconds.
        timeout=15.0,
        # isolation_level=None turns OFF the sqlite3 module's implicit
        # transaction management. That sounds like giving something up; it is
        # the opposite. By default the driver silently opens a DEFERRED
        # transaction before the first write, and DEFERRED acquires a read lock
        # first and tries to upgrade it to a write lock later. Two connections
        # that both read and then both try to upgrade cannot both succeed, and
        # neither can wait, because each already holds a read snapshot the other
        # is blocking - one of them dies with SQLITE_BUSY no matter how long the
        # timeout is. Managing transactions explicitly lets us say BEGIN
        # IMMEDIATE and take the write lock up front, turning that deadlock into
        # an orderly queue. See write_transaction below.
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    # Foreign keys are OFF by default in SQLite, per connection, for backwards
    # compatibility reasons that stopped being relevant a long time ago.
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def read_connection():
    """A plain connection for reads. No transaction, no locking."""
    connection = connect()
    try:
        yield connection
    finally:
        connection.close()


@contextmanager
def write_transaction():
    """
    A serialised write transaction.

    BEGIN IMMEDIATE takes SQLite's write lock at the start of the transaction
    rather than on first write. Every writer therefore queues instead of
    racing, and any two transactions that touch the same seat are strictly
    ordered. Combined with the UNIQUE index on (show_id, seat_id), that is the
    whole concurrency story: the loser of the race gets an IntegrityError, which
    the seat layer turns into a clean 409 rather than a double booking.

    Usage:
        with write_transaction() as conn:
            conn.execute(...)
        # committed here; any exception rolls the whole thing back
    """
    connection = connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except BaseException:
            # Rollback can itself fail if the transaction is already gone.
            # Losing the original exception to a rollback error would hide the
            # actual problem, so this one is deliberately swallowed.
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        connection.execute("COMMIT")
    finally:
        connection.close()


def init_db() -> None:
    """Create the schema if it is not there. Safe to call on every startup."""
    db_file = Path(config.DB_PATH)
    if db_file.parent and not db_file.parent.exists():
        db_file.parent.mkdir(parents=True, exist_ok=True)

    connection = connect()
    try:
        # Persistent database property, so setting it once is enough - but it
        # is set on every startup because a fresh deploy has a fresh file.
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    finally:
        connection.close()


def placeholders(count: int) -> str:
    """
    Build "?,?,?" for an IN clause of `count` items.

    Exists so that seat id lists stay parameterised. Interpolating ids into SQL
    would work here (they are ints from a validated payload) but it is the habit
    that leads to injection elsewhere, so the codebase does not have it.
    """
    return ",".join("?" * count)
