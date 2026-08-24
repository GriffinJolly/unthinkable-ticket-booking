"""
Server-Sent Events channel for live seat-map updates.

Why SSE and not WebSockets: the traffic is entirely one-directional. The server
tells browsers "seat 42 is now held"; browsers never push anything back over the
same channel, they call the REST API. SSE is a plain HTTP response, so it needs
no extra dependency, no protocol upgrade, no heartbeat protocol of its own, and
EventSource reconnects automatically when the connection drops. A WebSocket
would be strictly more machinery for strictly less.

The awkward part this file exists to solve: the code that changes seat state is
synchronous (SQLite), so FastAPI runs it in a worker thread. asyncio queues are
not thread-safe, so a broadcast from that thread cannot simply put_nowait onto
the subscriber queues - it has to be handed to the event loop first, which is
what call_soon_threadsafe does.
"""

import asyncio
import json
import logging
from typing import Dict, Set

log = logging.getLogger(__name__)

# Bounded so that one browser tab that stopped reading (laptop asleep, tab
# throttled) cannot grow a queue until the process runs out of memory. When it
# fills, updates for that subscriber are dropped, and it recovers on its next
# full seat-map fetch. Losing an update is acceptable; leaking memory is not.
QUEUE_LIMIT = 64


class SeatEventBroker:
    """Fan-out of seat updates to the browsers watching each show."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: Dict[int, Set[asyncio.Queue]] = {}

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the loop so worker threads know where to hand work off."""
        self._loop = loop

    def subscribe(self, show_id: int) -> asyncio.Queue:
        """Register a new listener for one show. Called from the loop thread."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self._subscribers.setdefault(show_id, set()).add(queue)
        return queue

    def unsubscribe(self, show_id: int, queue: asyncio.Queue) -> None:
        """Drop a listener, and the show's bucket once it is empty."""
        listeners = self._subscribers.get(show_id)
        if not listeners:
            return
        listeners.discard(queue)
        if not listeners:
            self._subscribers.pop(show_id, None)

    def publish(self, show_id: int, seats: list[dict]) -> None:
        """
        Announce seat status changes. Safe to call from any thread.

        `seats` is a list of {"seat_id": int, "status": str}. Only the seats that
        actually changed are sent, so a browser watching a 400-seat auditorium
        receives a two-item message when someone holds two seats, not a fresh
        copy of the whole map.
        """
        if not seats:
            return

        loop = self._loop
        if loop is None or loop.is_closed():
            # Happens in unit tests, which exercise the seat logic without a
            # running server. Not an error: nobody is listening.
            return

        message = {"type": "seats", "show_id": show_id, "seats": seats}
        try:
            loop.call_soon_threadsafe(self._fan_out, show_id, message)
        except RuntimeError:
            # Loop shut down between the check and the call.
            pass

    def _fan_out(self, show_id: int, message: dict) -> None:
        """Runs on the loop thread, so touching the queues here is safe."""
        for queue in list(self._subscribers.get(show_id, ())):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                log.debug("dropped seat update for a slow subscriber on show %s", show_id)


broker = SeatEventBroker()


def format_sse(payload: dict) -> str:
    """Frame a payload as one SSE message."""
    return "data: {}\n\n".format(json.dumps(payload))
