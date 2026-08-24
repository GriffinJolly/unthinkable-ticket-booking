"""Checkout, booking history, cancellation, ticket QR, and gate check-in."""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import auth, bookings, tickets

router = APIRouter(prefix="/api", tags=["bookings"])


class CheckoutRequest(BaseModel):
    hold_group: str = Field(min_length=1, max_length=64)


class CheckInRequest(BaseModel):
    payload: str = Field(min_length=1, max_length=200)


@router.post("/bookings", status_code=status.HTTP_201_CREATED)
def create_booking(
    payload: CheckoutRequest,
    user: dict = Depends(auth.require_role("customer")),
):
    """
    Confirm a held selection, issue the ticket, and email the QR.

    In a real deployment a payment authorisation would run immediately before
    this call and its identifier would be stored on the booking. There is no
    payment step in this build; the brief does not ask for one.
    """
    try:
        return bookings.confirm_booking(payload.hold_group, user)
    except bookings.BookingError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error))


@router.get("/bookings")
def my_bookings(user: dict = Depends(auth.require_role("customer"))):
    """Booking history, newest first."""
    return {"bookings": bookings.list_bookings(user["id"])}


@router.post("/bookings/{booking_id}/cancel")
def cancel(booking_id: int, user: dict = Depends(auth.require_role("customer"))):
    """
    Cancel a booking.

    The response reports how many of the freed seats went straight to waitlisted
    customers, which is what lets the UI say "2 seats released, 1 offered to
    someone waiting" instead of a bare confirmation.
    """
    try:
        return bookings.cancel_booking(booking_id, user)
    except bookings.BookingError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error))


@router.get("/bookings/{booking_id}/qr.png")
def booking_qr(booking_id: int, user: dict = Depends(auth.require_role("customer"))):
    """
    The ticket QR as a PNG, for showing on screen instead of digging through
    email. Scoped to the owner, so booking ids cannot be walked to harvest
    other people's tickets.
    """
    booking = bookings.get_booking(booking_id, user["id"])
    if not booking:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Booking not found.")
    if booking["state"] != "confirmed":
        raise HTTPException(status.HTTP_410_GONE, "This booking was cancelled.")

    return Response(
        content=tickets.qr_png(booking["reference"]),
        media_type="image/png",
        # private: a shared cache must not store one customer's ticket and serve
        # it to the next person who asks for the same URL.
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.post("/tickets/check-in")
def check_in(payload: CheckInRequest):
    """
    Validate a scanned QR payload.

    Left unauthenticated so a gate scanner needs no account, which is the
    realistic deployment. It leaks whether a reference is valid, so a production
    version would put it behind a venue-staff role - noted in the README.
    """
    return bookings.check_in(payload.payload)
