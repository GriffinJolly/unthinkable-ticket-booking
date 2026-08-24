# Design Write-up

Four mechanisms decide whether this system is correct under load: how a seat is held and
expired, how concurrent buyers produce one winner, how a cancelled seat finds the next
customer, and how a lapsed offer behaves. All four rest on one modelling decision.

## One table for every kind of unavailability

A seat is a row in `seats` belonging to a venue, and the same physical seat is sold again
for every show — so availability is a property of `(show, seat)`, which is why a `status`
column on `seats` cannot work.

Every way a `(show, seat)` pair can be unavailable is one row in `seat_claims`, in state
`held`, `offered`, or `booked`. Held and offered rows carry an `expires_at`; booked rows do
not, enforced by a `CHECK`. Collapsing all three into one table is what lets exclusivity be
a database constraint rather than application policy. Separate holds and bookings tables
cannot express "held OR booked" as one constraint, forcing the application to read both and
decide — the exact race we are asked to prevent.

## Seat hold and TTL expiry

Holding inserts `held` rows in one `BEGIN IMMEDIATE` transaction, expiring after the
configured TTL (default ten minutes). All requested seats insert or the transaction rolls
back, so nobody ends up holding three of the four seats they picked.

Expiry is a timestamp comparison, not an event: every read and write filters on
`expires_at > now`, so a hold dies on time whether or not a background job has run. That is
the load-bearing decision. Had expiry *happened* in a cron job, a stalled job would sell
nothing and a crashed one would sell everything twice. The sweeper here only deletes dead
rows and broadcasts the change so open seat maps update; stop it and holds still expire
correctly.

A fresh insert deletes expired rows in its own transaction, so a lapsed hold never blocks
the UNIQUE index against the next buyer.

## Preventing double-booking

```sql
CREATE UNIQUE INDEX idx_seat_claims_unique ON seat_claims (show_id, seat_id);
```

Two requests for one seat cannot both land a row: whichever `INSERT` reaches the index
second raises `IntegrityError` and is refused. There is no gap between checking and writing
because there is no check — the write is the check. The race is pushed down to the one
component that genuinely serialises writes, instead of trusting application code to hold a
lock it might drop.

`BEGIN IMMEDIATE` takes SQLite's write lock at transaction start rather than at first
write, closing the window where two transactions both read "free"; WAL keeps readers
non-blocking meanwhile. A test releases ten threads at one seat through a
`threading.Barrier` and asserts one winner and one row — without the barrier the threads run
sequentially and would pass against code with no locking at all. The index carries over to
PostgreSQL unchanged, so this is the portable core of the design, not a SQLite trick.

## Waitlist auto-assignment

Queues are per `(show, section)`, the unit a customer wants, and joining requires the
section to be sold out or the queue would never move. Position is derived by ordering on
`created_at`, never stored: a counter would need renumbering behind every departure, and an
interrupted renumber corrupts the queue.

Cancelling walks each freed seat down its queue. The claim is rewritten from `booked` to
`offered` — reserved *before* anyone is told — then the offer row and email follow, so an
offer is never a promise the system cannot keep. Surplus seats return to general sale;
surplus waiters keep their positions.

## Time-limited offers

An offer carries an unguessable token and a configurable expiry (`OFFER_TTL_SECONDS`,
default five minutes). Viewing needs no login — the token is the credential — so the claim
page shows the seat before a sign-in redirect eats the timer; claiming checks the account
matches, so forwarding the email transfers nothing.

Here holds and offers diverge. An expired hold frees its seat at once; an expired offer
does not, because the seat is owed to the queue. It stays reserved until the sweeper
re-offers it to the next entry, cascading one position per sweep until someone claims or
the queue empties, only then returning to open sale. Anyone who ignored an offer is marked
`expired` rather than `waiting`, so they are not handed the next seat too. The re-offer runs
outside the expiry transaction because SQLite cannot nest write transactions — which is why
the cascade advances one step per sweep.
