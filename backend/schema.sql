-- ---------------------------------------------------------------------------
-- Ticket Booking System - database schema
--
-- Two conventions used throughout, both chosen to remove whole classes of bug:
--
--   Timestamps are INTEGER Unix epoch seconds (UTC), not TEXT datetimes.
--   SQLite compares TEXT dates lexicographically, which happens to work for
--   ISO-8601 but silently breaks the moment a timezone suffix appears. Integer
--   comparison has no such trap, and "is this hold expired" is the hottest
--   comparison in the system.
--
--   Money is INTEGER minor units (paise), never REAL. 0.1 + 0.2 != 0.3 in
--   binary floating point, and a ticket total that is off by a paise is a
--   support ticket. Formatting to rupees happens once, in the UI.
-- ---------------------------------------------------------------------------

PRAGMA foreign_keys = ON;


CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    email         TEXT    NOT NULL,
    password_hash TEXT    NOT NULL,   -- pbkdf2_sha256$iterations$salt$hash
    full_name     TEXT    NOT NULL,
    role          TEXT    NOT NULL CHECK (role IN ('customer', 'organiser', 'admin')),
    created_at    INTEGER NOT NULL
);

-- Emails are compared case-insensitively at signup and login, so the uniqueness
-- guarantee has to be case-insensitive too. Without COLLATE NOCASE here,
-- "Ravi@x.com" and "ravi@x.com" would be two accounts that both believe they
-- own the same address.
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users (email COLLATE NOCASE);


-- --------------------------------------------------------------------------
-- Venue layout. Owned by admin, reused across many shows.
--
-- A venue has sections (Premium / Standard), and a section owns a rectangular
-- block of seats. Seats are stored as real rows rather than being derived from
-- (row_count x seats_per_row) at read time, because real venues have gaps:
-- aisles, wheelchair spaces, a pillar in row F. Materialising seats means the
-- layout can grow holes later without touching any booking logic.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS venues (
    id         INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL,
    city       TEXT    NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sections (
    id            INTEGER PRIMARY KEY,
    venue_id      INTEGER NOT NULL REFERENCES venues (id) ON DELETE CASCADE,
    name          TEXT    NOT NULL,   -- shown to customers, e.g. "Premium"
    display_order INTEGER NOT NULL    -- 0 is nearest the stage/screen
);

CREATE TABLE IF NOT EXISTS seats (
    id          INTEGER PRIMARY KEY,
    section_id  INTEGER NOT NULL REFERENCES sections (id) ON DELETE CASCADE,
    row_label   TEXT    NOT NULL,     -- "A", "B", ...
    seat_number INTEGER NOT NULL      -- 1-based, left to right
);

-- One seat per (section, row, number). Guards against a double-run of the
-- layout builder quietly duplicating every seat in the venue.
CREATE UNIQUE INDEX IF NOT EXISTS idx_seats_position
    ON seats (section_id, row_label, seat_number);


-- --------------------------------------------------------------------------
-- Shows and pricing.
--
-- Price lives on (show, section) rather than on the seat, because pricing is a
-- property of the sale and the layout is a property of the building. The same
-- Premium seat is priced differently for a Tuesday matinee and a Saturday
-- concert, and repricing must never require touching seat rows.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS shows (
    id           INTEGER PRIMARY KEY,
    organiser_id INTEGER NOT NULL REFERENCES users (id),
    venue_id     INTEGER NOT NULL REFERENCES venues (id),
    title        TEXT    NOT NULL,
    kind         TEXT    NOT NULL CHECK (kind IN ('movie', 'concert')),
    description  TEXT    NOT NULL DEFAULT '',
    starts_at    INTEGER NOT NULL,
    created_at   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shows_starts_at ON shows (starts_at);

CREATE TABLE IF NOT EXISTS show_prices (
    show_id     INTEGER NOT NULL REFERENCES shows (id) ON DELETE CASCADE,
    section_id  INTEGER NOT NULL REFERENCES sections (id) ON DELETE CASCADE,
    price_minor INTEGER NOT NULL CHECK (price_minor >= 0),
    PRIMARY KEY (show_id, section_id)
);


-- --------------------------------------------------------------------------
-- Bookings.
--
-- `reference` is the human-facing code (TKT-4F2A9C) and is what the QR encodes.
-- It is random rather than sequential: a sequential reference would let anyone
-- holding one ticket enumerate every other booking at the gate.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS bookings (
    id           INTEGER PRIMARY KEY,
    reference    TEXT    NOT NULL UNIQUE,
    show_id      INTEGER NOT NULL REFERENCES shows (id),
    user_id      INTEGER NOT NULL REFERENCES users (id),
    total_minor  INTEGER NOT NULL,
    state        TEXT    NOT NULL CHECK (state IN ('confirmed', 'cancelled')),
    created_at   INTEGER NOT NULL,
    cancelled_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings (user_id, created_at DESC);


-- ###########################################################################
-- seat_claims - the heart of the system
--
-- Every way a seat can be unavailable is ONE row in ONE table:
--
--   held    a customer has it in checkout, expires at `expires_at`
--   offered a cancelled seat is reserved for a waitlisted customer,
--           expires at `expires_at`
--   booked  paid for, `expires_at` is NULL (never expires)
--
-- The alternative most implementations reach for is a `status` column on the
-- seat itself, or separate holds/bookings tables. Both are worse:
--
--   A status column on `seats` cannot work at all, because a seat belongs to a
--   venue and is sold many times over for many shows. Status is a property of
--   (seat, show), not of the seat.
--
--   Separate holds and bookings tables cannot express "held OR booked" as a
--   single database constraint. Exclusivity would have to be enforced by
--   application code reading both tables and deciding - which is exactly the
--   read-then-write race the spec asks us to prevent. Two requests can both
--   read "free" before either writes.
--
-- Collapsing all three states into one row makes the rule enforceable by the
-- database itself:
-- ###########################################################################

CREATE TABLE IF NOT EXISTS seat_claims (
    id         INTEGER PRIMARY KEY,
    show_id    INTEGER NOT NULL REFERENCES shows (id)   ON DELETE CASCADE,
    seat_id    INTEGER NOT NULL REFERENCES seats (id)   ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users (id),
    state      TEXT    NOT NULL CHECK (state IN ('held', 'offered', 'booked')),
    expires_at INTEGER,          -- NULL only when state = 'booked'
    booking_id INTEGER REFERENCES bookings (id) ON DELETE CASCADE,
    hold_group TEXT,             -- groups the seats of one checkout session
    created_at INTEGER NOT NULL,

    -- A booked claim must not carry an expiry, and a pending one must.
    -- Cheap invariant, catches a whole family of "seat silently expired after
    -- payment" bugs at the point of write instead of at the gate.
    CHECK ((state = 'booked' AND expires_at IS NULL)
        OR (state IN ('held', 'offered') AND expires_at IS NOT NULL))
);

-- ***********************************************************************
-- THE exclusivity invariant.
--
-- One claim per seat per show, enforced by the storage engine. Two concurrent
-- requests for seat 42 cannot both end up with a row here: whichever INSERT
-- reaches the index second raises IntegrityError and is rejected. There is no
-- window between the check and the write, because there is no check - the
-- write itself is the check.
--
-- The one wrinkle this creates: an EXPIRED hold still occupies the slot until
-- something removes it. That is handled by deleting expired rows inside the
-- same transaction as the insert (see seats.py -> claim_seats), never by
-- relying on the background sweeper. The sweeper is for notifying clients;
-- correctness does not depend on it having run.
-- ***********************************************************************
CREATE UNIQUE INDEX IF NOT EXISTS idx_seat_claims_unique
    ON seat_claims (show_id, seat_id);

CREATE INDEX IF NOT EXISTS idx_seat_claims_expiry ON seat_claims (expires_at);
CREATE INDEX IF NOT EXISTS idx_seat_claims_booking ON seat_claims (booking_id);


-- --------------------------------------------------------------------------
-- Waitlist.
--
-- Queue position is not stored as a number. It is derived by ordering on
-- created_at (id breaks ties). A stored position column would need every row
-- behind a departure to be renumbered, and any interrupted renumber leaves the
-- queue corrupted - two people at position 4, or a gap that skips someone.
-- Ordering by insertion time cannot drift out of sync because there is nothing
-- to keep in sync.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS waitlist_entries (
    id         INTEGER PRIMARY KEY,
    show_id    INTEGER NOT NULL REFERENCES shows (id)    ON DELETE CASCADE,
    section_id INTEGER NOT NULL REFERENCES sections (id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users (id),
    state      TEXT    NOT NULL CHECK (state IN ('waiting', 'offered', 'converted', 'expired', 'left')),
    created_at INTEGER NOT NULL
);

-- A customer joins a given queue once. Without this, refreshing the join page
-- would stack duplicate entries and let one person occupy the front of the
-- queue several times over.
CREATE UNIQUE INDEX IF NOT EXISTS idx_waitlist_once
    ON waitlist_entries (show_id, section_id, user_id);

CREATE INDEX IF NOT EXISTS idx_waitlist_queue
    ON waitlist_entries (show_id, section_id, state, created_at);


-- A time-limited offer of one freed seat to one waitlisted customer.
-- The seat itself is protected by a matching seat_claims row in state
-- 'offered', so an offer is never a promise the system cannot keep - the seat
-- is already reserved when the email goes out.
CREATE TABLE IF NOT EXISTS waitlist_offers (
    id         INTEGER PRIMARY KEY,
    entry_id   INTEGER NOT NULL REFERENCES waitlist_entries (id) ON DELETE CASCADE,
    show_id    INTEGER NOT NULL REFERENCES shows (id) ON DELETE CASCADE,
    seat_id    INTEGER NOT NULL REFERENCES seats (id) ON DELETE CASCADE,
    token      TEXT    NOT NULL UNIQUE,   -- goes in the claim link, unguessable
    state      TEXT    NOT NULL CHECK (state IN ('pending', 'claimed', 'expired')),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_offers_pending ON waitlist_offers (state, expires_at);
