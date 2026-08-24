"""Seat map, holds, and the live update stream."""

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import auth, seats
from .realtime import broker, format_sse

router = APIRouter(prefix="/api", tags=["seats"])

# Idle gap before the stream emits a comment line. Proxies and load balancers
# close connections they believe are dead, and a heartbeat is cheaper than
# relying on EventSource to notice and reconnect.
KEEPALIVE_SECONDS = 20


class HoldRequest(BaseModel):
    show_id: int
    seat_ids: list[int] = Field(min_length=1, max_length=seats.MAX_SEATS_PER_BOOKING)


@router.get("/shows/{show_id}/seatmap")
def get_seatmap(show_id: int, viewer: Optional[dict] = Depends(auth.optional_user)):
    """
    The seat grid for one show.

    Open to anyone: seat availability is public information, and requiring a
    login to look would mean a customer has to sign up before finding out
    whether the show they want has anything left.
    """
    data = seats.seat_map(show_id, viewer_id=viewer["id"] if viewer else None)
    if not data:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Show not found.")
    return data


@router.post("/holds", status_code=status.HTTP_201_CREATED)
def create_hold(
    payload: HoldRequest,
    user: dict = Depends(auth.require_role("customer")),
):
    """
    Hold seats for the length of the checkout window.

    409 is the interesting response: it means somebody else got there first.
    The body lists which seats went, so the frontend can grey exactly those and
    keep the rest of the customer's selection intact.
    """
    try:
        return seats.claim_seats(payload.show_id, user["id"], payload.seat_ids)
    except seats.SeatUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(error), "unavailable_seat_ids": error.seat_ids},
        )
    except ValueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error))


@router.get("/holds/{hold_group}")
def get_hold(hold_group: str, user: dict = Depends(auth.require_role("customer"))):
    """Checkout summary for a live hold. 410 once the window has closed."""
    details = seats.hold_details(hold_group, user["id"])
    if not details:
        # 410 Gone rather than 404: the hold genuinely existed and has now
        # lapsed, and the frontend shows a different message for each.
        raise HTTPException(
            status.HTTP_410_GONE, "Your seats were released. Please choose again."
        )
    return details


@router.delete("/holds/{hold_group}", status_code=status.HTTP_204_NO_CONTENT)
def delete_hold(hold_group: str, user: dict = Depends(auth.require_role("customer"))):
    """
    Release a hold immediately.

    Called when the customer backs out of checkout, and from the browser's
    pagehide handler so closing the tab returns the seats within a second
    instead of after the full TTL. That handler is best-effort - it will not fire
    if the tab crashes or the laptop lid closes - which is exactly why the TTL
    exists as the backstop rather than as the primary mechanism.
    """
    seats.release_hold(hold_group, user["id"])
    return None


@router.get("/shows/{show_id}/stream")
async def seat_stream(show_id: int, request: Request):
    """
    Server-Sent Events stream of seat status changes for one show.

    Unauthenticated, because EventSource cannot send an Authorization header and
    the payload is public seat status either way. The alternative - a token in
    the query string - would put credentials in every access log for no gain.

    Sends only the seats that changed. A browser that misses messages (asleep,
    throttled) re-syncs by fetching the full map again on focus.
    """
    queue = broker.subscribe(show_id)

    async def events():
        try:
            # Comment line first. It gets the response headers flushed
            # immediately, so EventSource fires onopen instead of sitting in
            # "connecting" until the first real event.
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    message = await asyncio.wait_for(
                        queue.get(), timeout=KEEPALIVE_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield format_sse(message)
        finally:
            # Runs on client disconnect and on server shutdown. Without it,
            # every closed tab would leave a queue in the broker forever.
            broker.unsubscribe(show_id, queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Tells nginx not to buffer the response, which would otherwise hold
            # events back until its buffer filled and make the seat map look
            # broken behind a reverse proxy.
            "X-Accel-Buffering": "no",
        },
    )
