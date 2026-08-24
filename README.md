# Ticket Booking System

A seat-level booking platform for movies and concerts. Customers pick seats from a live
seat map, hold them for the length of a checkout window, and get a QR ticket by email.
When a show sells out they can queue on a waitlist, and when somebody cancels, the freed
seat is offered to the next person in line on a timer — if they let it lapse it moves to
the person behind them rather than going back on open sale.

Python 3.11+ on the back end, vanilla JavaScript on the front end, SQLite for storage.
Five runtime dependencies in total.

## Contents

- [Running it](#running-it)
- [Demo accounts and the sixty-second tour](#demo-accounts-and-the-sixty-second-tour)
- [Configuration](#configuration)
- [How seat holds work](#how-seat-holds-work)
- [How the waitlist works](#how-the-waitlist-works)
- [API reference](#api-reference)
- [Database schema](#database-schema)
- [Layout of the code](#layout-of-the-code)
- [Tests](#tests)
- [Deploying](#deploying)
- [Known limitations](#known-limitations)

## Running it

From the project root. These are written for Windows PowerShell; on macOS or Linux the
only change is `.venv\Scripts\activate` becoming `source .venv/bin/activate`.

```powershell
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt

copy .env.example .env      # optional - see Configuration below
python seed.py --reset      # builds the demo database
python -m uvicorn backend.main:app --reload
```

Then open <http://127.0.0.1:8000>.

The app runs with no `.env` at all — every setting has a working default — so if you just
want to see it move, skip the copy step. The seed script prints the demo logins when it
finishes.

Interactive API docs are at `/docs`, generated from the route signatures.

Two things worth knowing about the layout. The frontend is served by the same Uvicorn
process as the API, mounted at `/`, so there is no second server and no CORS
configuration to get wrong. And `python seed.py` without `--reset` leaves an existing
database alone, so you can re-run it safely.

## Demo accounts and the sixty-second tour

Every seeded account uses the password `password123`.

| Email | Role | What they can do |
| --- | --- | --- |
| `admin@tickets.dev` | admin | Create venues and seat layouts |
| `organiser@tickets.dev` | organiser | List shows, set per-section prices, view revenue |
| `ravi@example.com` | customer | Starts out holding a sold-out booking |
| `priya@example.com` | customer | — |
| `arjun@example.com` | customer | — |

The seed deliberately leaves the database in a state where the waitlist can be
demonstrated without any setup. *Tumbbad (10th Anniversary)* at the Studio Theatre has a
Front Circle of exactly four seats, and all four are already booked by Ravi — booked
through the real `claim_seats` → `confirm_booking` path, not by inserting rows, so the
seeded state is a state the application could actually have reached.

So the full cancellation-to-reallocation flow takes about a minute:

1. Sign in as Priya, open that show, and join the Front Circle waitlist. It is sold out,
   so joining is allowed.
2. Sign in as Ravi and cancel his booking from *My bookings*.
3. Look in `outbox/`. Priya has an offer email with a claim link and a five-minute timer.
4. Open the link, sign in as Priya, and claim. A ticket email with a QR lands in the same
   folder.

To watch a hold expire instead of a waitlist offer, set `HOLD_TTL_SECONDS=30` in `.env`
and restart. Select seats, go to checkout, and leave it alone — the seat map greys the
seats back in without a refresh, because the release is pushed over the event stream.

## Configuration

Everything is read from the environment, with `.env` loaded at import if present.
`.env.example` documents each key inline; the ones that matter most:

| Key | Default | Notes |
| --- | --- | --- |
| `DB_PATH` | `booking.db` | SQLite file, relative to the project root |
| `JWT_SECRET` | `dev-secret-change-me` | **Change before exposing to a network.** Also signs QR payloads, so changing it invalidates issued tickets |
| `HOLD_TTL_SECONDS` | `600` | Checkout window. Drop to `30` for a watchable demo |
| `OFFER_TTL_SECONDS` | `300` | How long a waitlisted customer has to claim a freed seat |
| `SWEEP_INTERVAL_SECONDS` | `5` | Housekeeping cadence. Affects how quickly other screens update, not correctness |
| `MAIL_MODE` | `file` | `file` writes complete `.eml` files to `OUTBOX_DIR`; `smtp` sends for real |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | Used to build claim links inside emails. Must be an origin the customer's browser can reach |
| `DISPLAY_UTC_OFFSET_MINUTES` | `330` | Fixed offset for dates shown in email. 330 is IST |

`MAIL_MODE=file` is the default because it makes every email flow inspectable with no
credentials and no third-party account. The `.eml` files it writes are real multipart
messages — the QR is attached under the content ID the HTML `<img>` points at, so they
render properly if you open one in a mail client. The QR is also dropped beside it as a
loose `.png` so you can scan it straight off disk.

`.env` itself is gitignored and is not part of this submission, per the brief. Copy the
example.

## How seat holds work

A seat is not a thing with a status. It is a row in `seats` that belongs to a venue, and
the same physical seat is sold many times over for many shows — so availability is a
property of `(show, seat)`, not of the seat.

Every way a `(show, seat)` pair can be unavailable is one row in `seat_claims`:

| State | Meaning | `expires_at` |
| --- | --- | --- |
| `held` | In someone's checkout right now | Set |
| `offered` | Freed by a cancellation, reserved for a waitlisted customer | Set |
| `booked` | Paid for | `NULL` |

A `CHECK` constraint ties those together: a booked claim must not carry an expiry, and a
pending one must. That is a cheap invariant which rules out a whole family of "seat
silently expired after payment" bugs at the point of write.

Collapsing all three states into one table is what allows the exclusivity rule to be a
database constraint rather than a policy the application tries to follow:

```sql
CREATE UNIQUE INDEX idx_seat_claims_unique ON seat_claims (show_id, seat_id);
```

Two concurrent requests for the same seat cannot both end up with a row. Whichever
`INSERT` reaches the index second raises `IntegrityError` and is refused. There is no
window between checking and writing because there is no check — the write *is* the check.
`claim_seats` inserts all requested seats inside a single `BEGIN IMMEDIATE` transaction,
so a partly-taken selection rolls back whole; you never get three of the four seats you
asked for.

Expiry is a timestamp comparison, not an event. Every read and every write filters on
`expires_at > now`, so a hold is dead the instant its TTL passes, whether or not any
background job has noticed. Expired rows are deleted inside the same transaction as a new
insert, which is what keeps the UNIQUE index from being blocked by a corpse.

That leaves the background sweeper (in `backend/main.py`) with two jobs, neither of which
is correctness: delete expired rows so the table does not grow without bound, and
broadcast the change so open seat maps grey the seat back in. If you stop the sweeper,
holds still expire on time. This is the distinction the design turns on, and it is worth
stating plainly because most implementations get it the other way round — if expiry
*happens* in a cron job, then a stalled cron job silently sells nothing and a crashed one
silently sells everything twice.

One asymmetry: an expired **hold** frees its seat immediately, but an expired **offer**
does not. The seat is still owed to the queue, so it stays unavailable until the sweeper
can hand it to the next person rather than to whoever happens to refresh first. Keeping
that consistent across the seat map, the browse counts and the claim path is the fiddliest
part of the codebase.

Seat maps update over Server-Sent Events (`GET /api/shows/{id}/stream`). SSE rather than
WebSockets because the traffic is entirely server-to-client; a duplex protocol would be
extra machinery for nothing. Only changed seats are sent, and a client that misses
messages re-syncs by refetching the full map on window focus. Closing the checkout tab
fires a `pagehide` handler that releases the hold within a second — best-effort, with the
TTL as the real backstop.

## How the waitlist works

Queues are per `(show, section)`, because "a seat in Premium" is the unit a customer
actually wants; a queue for the whole venue would offer someone a back-row seat they
never asked for. Joining requires the section to be genuinely sold out — a queue for a
section still selling would never move, and the customer would sit waiting for an email
about a seat visible on screen.

Position is derived, never stored: entries are ordered by `created_at` with `id` breaking
ties. A stored position column would need every row behind a departure renumbered, and an
interrupted renumber leaves two people at position 4 or a gap that skips someone. There
is nothing to keep in sync if there is no number.

When a booking is cancelled, each freed seat is walked through the queue in order:

1. The seat's `seat_claims` row is rewritten from `booked` to `offered`, with an expiry of
   `OFFER_TTL_SECONDS`. The seat is reserved *before* anyone is told about it, so an offer
   is never a promise the system cannot keep.
2. A `waitlist_offers` row is created with a 24-byte URL-safe token, and the entry moves
   to `offered`.
3. An email goes out with a claim link containing that token.

If there are more freed seats than people waiting, the leftovers go back on general sale.
If there are more people than seats, the rest keep their positions and wait.

Claiming (`POST /api/waitlist/offers/claim`) promotes the `offered` claim to `booked`,
issues a real booking with a reference and a QR, and marks the entry `converted`. The
token is the credential for *viewing* an offer — `GET /api/waitlist/offers/{token}` needs
no login, so the claim page can show what is on offer before asking for a sign-in, rather
than burning offer time on a redirect. Claiming itself checks that the signed-in account
is the one the offer was made to, so forwarding the email does not transfer the seat.

If the offer lapses, the sweeper's `expire_stale_offers` marks the offer `expired`, marks
the entry `expired` too, and re-offers the seat to the next waiting entry — cascading down
the queue one position per sweep until either somebody claims it or the queue is
exhausted, at which point the seat finally returns to general sale. The person who ignored
an offer does not go back to `waiting`, so they are not handed the very next seat as well.

The re-offer deliberately happens *outside* the expiry transaction, because SQLite cannot
nest write transactions. That is why the cascade advances one position per sweep rather
than draining the queue in a single pass.

A customer cannot leave a queue while an offer is outstanding. Deleting the entry would
orphan the reserved seat: the expiry cascade would have nothing to advance from, and the
seat would sit locked until someone noticed.

## API reference

All request and response bodies are JSON unless noted. Authenticated endpoints take
`Authorization: Bearer <token>`, returned by register and login. Roles are enforced per
route — admin is not a superuser here, it is simply the role that owns venues.

### Auth

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/auth/register` | — | Create an account (`customer` or `organiser`) and return a token. 409 if the email exists |
| POST | `/api/auth/login` | — | Exchange credentials for a token. 401 on failure |
| GET | `/api/auth/me` | any | Restore a session from a stored token |

`admin` is absent from the registration roles on purpose — self-service admin signup would
let anyone create venues. The demo admin comes from `seed.py`.

### Browsing

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/shows` | — | Upcoming shows plus the city list. Optional `kind`, `city`, `search`, `include_past`, combining with AND |
| GET | `/api/shows/{show_id}/seatmap` | optional | Full seat grid with per-seat status. Signing in additionally marks which held seats are yours |
| GET | `/api/shows/{show_id}/stream` | — | SSE stream of seat status changes |
| GET | `/api/venues` | — | Venues with section sizes |

The seat map is public: requiring a login to look would mean signing up before finding out
whether a show has anything left.

### Holds and checkout

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/holds` | customer | Hold up to 8 seats. **409** means someone got there first, and the body lists `unavailable_seat_ids` so the UI can grey exactly those |
| GET | `/api/holds/{hold_group}` | customer | Checkout summary with `seconds_remaining`. **410** once the window closes |
| DELETE | `/api/holds/{hold_group}` | customer | Release immediately |
| POST | `/api/bookings` | customer | Confirm a hold, issue the ticket, email the QR |

There is no payment step. The brief does not ask for one; in a real deployment an
authorisation would run immediately before `POST /api/bookings` and its identifier would
be stored on the booking.

### Bookings and tickets

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/bookings` | customer | Booking history, newest first |
| POST | `/api/bookings/{id}/cancel` | customer | Cancel. Reports `seats_released` and `seats_offered_to_waitlist` |
| GET | `/api/bookings/{id}/qr.png` | customer | Ticket QR as a PNG, scoped to the owner |
| POST | `/api/tickets/check-in` | — | Validate a scanned QR payload |

### Waitlist

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/waitlist` | customer | Join a sold-out section's queue |
| GET | `/api/waitlist/mine` | customer | Queues joined, with live position and any open offer |
| DELETE | `/api/waitlist/{entry_id}` | customer | Leave a queue. Refused while an offer is open |
| GET | `/api/waitlist/offers/{token}` | — | Offer details behind a claim link |
| POST | `/api/waitlist/offers/claim` | customer | Accept an offered seat |

### Organiser and admin

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/venues` | admin | Create a venue and materialise its seats |
| POST | `/api/shows` | organiser | List a show with per-section pricing |
| GET | `/api/organiser/shows` | organiser | Own shows, past included |
| GET | `/api/organiser/shows/{id}/report` | organiser | Bookings, revenue, refunds, per-section fill |
| GET | `/api/health` | — | Liveness, and the configured timers |

The report returns 404 rather than 403 for another organiser's show. A 403 would confirm
the show exists, letting anyone enumerate the catalogue by id.

Money is integer minor units (paise) everywhere in the API — `price_minor`,
`total_minor`, `revenue_minor`. Formatting to rupees happens once, in the UI. Floats are
not used for money at any point, because `0.1 + 0.2 != 0.3` and a total that is off by a
paise is a support ticket. Timestamps are integer Unix epoch seconds, UTC.

## Database schema

Nine tables. `backend/schema.sql` carries the full commentary; this is the shape.

```
users ─────────┬──< shows >──┬── venues ──< sections ──< seats
               │             │                  │          │
               │             └──< show_prices >─┘          │
               │                                           │
               ├──< bookings >───< seat_claims >───────────┘
               │                       ▲
               └──< waitlist_entries ──┴──< waitlist_offers
```

| Table | Holds |
| --- | --- |
| `users` | Accounts. `role` is one of customer / organiser / admin. Unique index on email is `COLLATE NOCASE`, so `Ravi@x.com` and `ravi@x.com` cannot become two accounts |
| `venues`, `sections`, `seats` | Physical layout, owned by admin, reused across shows. `sections.display_order` is 0 nearest the stage |
| `shows` | A movie or concert at a venue, at a time, listed by an organiser |
| `show_prices` | Price per `(show, section)` |
| `bookings` | `reference` (`TKT-4F2A9C`) is the human-facing code and what the QR encodes |
| `seat_claims` | The exclusivity table described above. One row per `(show, seat)`, enforced by a UNIQUE index |
| `waitlist_entries` | Queue membership. Position derived from `created_at`, not stored |
| `waitlist_offers` | One time-limited offer of one seat to one customer, with its token |

Seats are materialised as real rows rather than derived from `rows × seats_per_row`,
because real venues have gaps — aisles, wheelchair spaces, a pillar in row F. Storing them
means the layout can grow holes later without touching any booking logic.

Prices live on `(show, section)` rather than on the seat, because pricing is a property of
the sale and the layout is a property of the building. The same Premium seat is priced
differently for a Tuesday matinee and a Saturday concert, and repricing must never require
touching seat rows.

References are random, not sequential. A sequential reference would let anyone holding one
ticket enumerate every other booking at the gate. The alphabet excludes I, O, 0 and 1 so
references survive being read aloud.

## Layout of the code

```
backend/
  main.py            app wiring, background sweeper, static hosting
  config.py          environment reading, with a hand-rolled .env parser
  database.py        connection handling, WAL, BEGIN IMMEDIATE transactions
  schema.sql         tables, indexes, and the reasoning behind them
  auth.py            PBKDF2 password hashing, JWT issue/verify, role guards
  catalogue.py       venues, shows, browsing, organiser reports
  seats.py           seat map, holds, expiry, the concurrency-critical path
  bookings.py        checkout, cancellation, gate check-in
  waitlist.py        queues, offers, the expiry cascade
  tickets.py         HMAC-signed QR payloads and PNG rendering
  mailer.py          SMTP or .eml-to-disk, with the QR inlined
  realtime.py        SSE broker
  routes_*.py        HTTP layer: validation, status codes, role checks
frontend/
  index.html         single page, hash-routed
  app.js             views and rendering
  api.js             fetch wrapper and token handling
  claim.html/.js     standalone waitlist claim page
  styles.css
tests/               stdlib unittest, no external test dependencies
seed.py              demo data
```

The split between `routes_*.py` and the modules they call is deliberate. Route files do
validation, status codes and role checks; the modules underneath know nothing about HTTP
and raise domain exceptions (`SeatUnavailable`, `BookingError`, `WaitlistError`) that the
route layer translates. That is what lets the tests drive real booking flows without a web
server, and it is why `seed.py` can sell out a show through the same code path a customer
would.

Passwords use PBKDF2-HMAC-SHA256 from the standard library at 240,000 iterations. The
stored format is `pbkdf2_sha256$iterations$salt$hash`, with the cost inline so it can be
raised later without invalidating existing hashes. A memory-hard function (argon2, scrypt)
would be the better choice and is what I would use with a free hand — this stays on the
stdlib because the brief asks for minimal dependencies, and PBKDF2 at a high iteration
count is the strongest thing `hashlib` offers.

QR payloads are `TKT1|<reference>|<12-hex-HMAC>`, signed with `JWT_SECRET`. Signing means
a forged code is rejected arithmetically, before any database lookup — you cannot probe for
valid references by spamming the gate. Both the signature and the password comparison use
`hmac.compare_digest` rather than `==`, so neither leaks information through timing.

## Tests

```powershell
python -m unittest discover -v
```

Roughly seventy tests across five files, using the standard library's `unittest` — no
pytest, no `httpx`, nothing added to `requirements.txt`. The brief asks for minimal
dependencies, and testing the service layer directly rather than through FastAPI's
`TestClient` keeps that promise while exercising the same functions the routes call.

Each test gets a fresh database in a temp directory. `tests/base.py` sets the environment
at module scope, before anything imports `backend.config`, because config reads
`os.environ` at import time — doing it in `setUp` would be too late and the tests would
quietly write to a real `booking.db`.

Two techniques in there are worth pointing out, since they are the difference between
tests that prove something and tests that look like they do.

The concurrency test puts ten threads behind a `threading.Barrier` and releases them at
once on a single seat, then asserts exactly one winner, nine `SeatUnavailable`, zero
unexpected exceptions, and exactly one row in `seat_claims`. Without the barrier the first
thread reliably finishes before the last is scheduled, and the test would pass just as
happily against a codebase with no locking at all.

TTL tests backdate `expires_at` rather than sleeping or patching the clock. Backdating the
data means the assertion runs through the same `expires_at` comparison production uses; a
patched time source would prove only that the mock works. One expiry test also deliberately
never calls the sweeper, to demonstrate that a hold expires without it.

## Deploying

The app is a single Uvicorn process with a file-backed database, so anywhere that runs
Python will host it:

```
Build:  pip install -r requirements.txt
Start:  python -m uvicorn backend.main:app --host 0.0.0.0 --port $PORT
```

Set `JWT_SECRET` to something random, and set `PUBLIC_BASE_URL` to the deployed origin or
the claim links in emails will point at `127.0.0.1`. For emails to actually arrive, set
`MAIL_MODE=smtp` and fill in the SMTP block; Mailtrap's sandbox is the easiest option for a
demo since it catches everything and nothing reaches real inboxes.

One caveat that matters more than it looks: on a host with an ephemeral filesystem, put
`DB_PATH` on a mounted disk. Free tiers on Render and Railway wipe the container
filesystem on redeploy, which would take the database and the outbox with it.

Because SQLite has a single writer, run **one** worker. Multiple Uvicorn workers against
the same file will produce `database is locked` under contention, and each worker would
also run its own sweeper and its own SSE broker — so a seat change in one worker would not
reach clients connected to another. Scaling past one process means moving to PostgreSQL,
where the `seat_claims` UNIQUE index carries over unchanged (see `DESIGN.md`).

## Known limitations

Written out plainly, because most of these are deliberate scope decisions rather than
things I did not get to, and the difference matters.

**A QR is a static bearer token.** It encodes a signed reference, so it cannot be forged —
but the same ticket passes the gate repeatedly, and `check-in` does not record that a
scan happened. Single-use admission needs a `scans` table and a uniqueness constraint on
`(booking, seat)`; a screenshot-resistant version needs rotating time-based codes.

**`POST /api/tickets/check-in` is unauthenticated.** That is the realistic deployment — a
gate scanner with no account — but it leaks whether a reference is valid to anyone who can
reach the endpoint. Production would put it behind a venue-staff role.

**No payment step**, as noted above.

**Email is fire-and-forget.** There is no retry queue and no delivery tracking, so a
dropped SMTP connection loses that email silently. For ticket emails that is an
inconvenience; for a waitlist offer it is worse, because the customer's timer runs down on
an email they never saw. A real build needs a queue with retries, and offers should
probably not start their clock until delivery is confirmed.

**JWTs live in `localStorage`.** Any XSS becomes account takeover. httpOnly cookies plus
CSRF tokens would be stronger; the tradeoff was taken knowingly, and the frontend builds
DOM through an `el()` helper with no `innerHTML` anywhere to keep the XSS surface small.
There is also no refresh-token rotation and no server-side revocation — a leaked token is
valid until it expires.

**Times use a fixed UTC offset, not a named timezone.** `DISPLAY_UTC_OFFSET_MINUTES=330`
is correct for IST, which does not observe DST, but a venue in a DST-observing region will
read an hour out for part of the year. Fixing it properly means `zoneinfo` and a timezone
per venue.

**Expired offers depend on the sweeper.** Holds do not — they expire by timestamp
comparison regardless. But a seat whose offer has lapsed stays reserved until the sweeper
re-homes it, so if the sweeper dies, those seats stay locked. That asymmetry is
intentional (the seat is owed to the queue, not to whoever refreshes first), but it does
mean the sweeper is load-bearing for one path.

**The waitlist cascade advances one position per sweep**, because the re-offer has to
happen outside the expiry transaction. With a 5-second sweep and a long queue of people
all ignoring their offers, a seat takes a while to find a taker.

**SQLite's single writer is the throughput ceiling.** Fine for this; WAL keeps readers from
blocking, and every write transaction is short. But it is one writer at a time, and the
seat-map query is not paginated, so a 5,000-seat stadium would send a large JSON payload.

**Hold release on tab close is best-effort.** The `pagehide` handler will not fire if the
tab crashes or the laptop lid closes. The TTL is the actual guarantee.

**No rate limiting** on login or registration, and no email verification, so addresses are
unconfirmed. Both belong at the edge (or in a middleware) rather than in this codebase, but
their absence is worth naming.
