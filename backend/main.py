"""
Application entry point: wiring, the background sweeper, and static hosting.

    python -m uvicorn backend.main:app --reload
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import (
    auth,
    config,
    database,
    routes_auth,
    routes_bookings,
    routes_catalogue,
    routes_seats,
    routes_waitlist,
    seats,
    waitlist,
)
from .realtime import broker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("tickets")

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


async def sweeper() -> None:
    """
    Periodically release expired holds and move stale waitlist offers along.

    Two things to notice about this loop.

    First, it is not what makes holds expire. Expiry is a comparison against
    expires_at that every read and every write already performs, so a hold is
    dead on time whether or not this has run. What the sweep adds is the DELETE
    (so the table does not fill with corpses) and the broadcast (so open seat
    maps grey the seat back in without a refresh). Waitlist offers are the one
    exception - those seats are deliberately left reserved until this loop can
    hand them to the next person in the queue rather than to whoever refreshes
    first.

    Second, the try/except is doing real work. Without it, one unexpected
    exception kills the task, asyncio logs it to nobody in particular, and the
    app keeps serving traffic with expiry quietly switched off. Failing loudly
    every five seconds is much easier to notice than failing silently once.
    """
    log.info("sweeper running every %ss", config.SWEEP_INTERVAL_SECONDS)
    while True:
        try:
            # to_thread because both calls are blocking SQLite work. Running
            # them directly on the event loop would stall every in-flight
            # request for the duration of the sweep.
            released = await asyncio.to_thread(seats.sweep_expired_holds)
            expired = await asyncio.to_thread(waitlist.expire_stale_offers)
            if released:
                log.info("released %s expired held seat(s)", len(released))
            if expired:
                log.info("expired %s waitlist offer(s), passed to next in line", expired)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("sweep failed; continuing")

        await asyncio.sleep(config.SWEEP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()

    # The broker needs a handle on the running loop so that seat changes made in
    # worker threads can be marshalled back onto it. This is the only place the
    # loop is available, which is why it happens here rather than at import.
    broker.bind_loop(asyncio.get_running_loop())

    warning = auth.warn_if_default_secret()
    if warning:
        log.warning(warning)
    log.info(
        "hold TTL %ss, waitlist offer TTL %ss, mail mode %r",
        config.HOLD_TTL_SECONDS,
        config.OFFER_TTL_SECONDS,
        config.MAIL_MODE,
    )
    if config.MAIL_MODE != "smtp":
        log.info("emails will be written to %s", config.OUTBOX_DIR)

    task = asyncio.create_task(sweeper())
    try:
        yield
    finally:
        task.cancel()
        # Await the cancellation so shutdown does not race the sweeper
        # mid-transaction.
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Ticket Booking System",
    version="1.0.0",
    description=(
        "Seat booking for movies and concerts, with expiring holds, "
        "concurrency-safe seat allocation, a waitlist that reallocates "
        "cancelled seats automatically, and QR tickets by email."
    ),
    lifespan=lifespan,
)

app.include_router(routes_auth.router)
app.include_router(routes_catalogue.router)
app.include_router(routes_seats.router)
app.include_router(routes_bookings.router)
app.include_router(routes_waitlist.router)


@app.get("/api/health", tags=["meta"])
def health():
    """Liveness check, and a quick look at the timers a reviewer will want."""
    return {
        "status": "ok",
        "hold_ttl_seconds": config.HOLD_TTL_SECONDS,
        "offer_ttl_seconds": config.OFFER_TTL_SECONDS,
        "sweep_interval_seconds": config.SWEEP_INTERVAL_SECONDS,
        "mail_mode": config.MAIL_MODE,
    }


# Mounted last, and at the root, on purpose. Starlette matches routes in
# registration order, so every /api path above is checked first and this only
# catches what is left. Mounting it first would swallow the entire API.
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
else:
    log.warning("no frontend directory at %s; serving API only", FRONTEND_DIR)
