"""Waitlist queues and the time-limited offer claim flow."""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from . import auth, waitlist

router = APIRouter(prefix="/api/waitlist", tags=["waitlist"])


class JoinRequest(BaseModel):
    show_id: int
    section_id: int


class ClaimRequest(BaseModel):
    token: str


@router.post("", status_code=status.HTTP_201_CREATED)
def join(
    payload: JoinRequest,
    user: dict = Depends(auth.require_role("customer")),
):
    """Join the queue for a sold-out seating section."""
    try:
        return waitlist.join(payload.show_id, payload.section_id, user["id"])
    except waitlist.WaitlistError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error))


@router.get("/mine")
def mine(user: dict = Depends(auth.require_role("customer"))):
    """Queues this customer is in, with live position and any open offer."""
    return {"entries": waitlist.my_entries(user["id"])}


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def leave(entry_id: int, user: dict = Depends(auth.require_role("customer"))):
    """Step out of a queue."""
    try:
        waitlist.leave(entry_id, user["id"])
    except waitlist.WaitlistError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error))
    return None


@router.get("/offers/{token}")
def offer(token: str):
    """
    Details behind a claim link.

    Readable without signing in so the claim page can show what is on offer
    before asking the customer to log in - landing on a bare sign-in wall with a
    five-minute timer running is a good way to lose the seat. Claiming still
    requires the right account.
    """
    details = waitlist.offer_details(token)
    if not details:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That offer link is not valid.")
    return details


@router.post("/offers/claim")
def claim(
    payload: ClaimRequest,
    user: dict = Depends(auth.require_role("customer")),
):
    """Accept an offered seat. Books it and emails the ticket."""
    try:
        return waitlist.claim_offer(payload.token, user)
    except waitlist.WaitlistError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error))
