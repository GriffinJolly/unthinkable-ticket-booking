"""Venue management (admin), show listings (organiser), and public browsing."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from . import auth, catalogue

router = APIRouter(prefix="/api", tags=["catalogue"])


class SectionSpec(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    rows: int = Field(ge=1, le=60)
    seats_per_row: int = Field(ge=1, le=60)


class VenueRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    city: str = Field(min_length=1, max_length=80)
    # Ordered nearest-the-stage first; the frontend draws them in this order.
    sections: list[SectionSpec] = Field(min_length=1, max_length=8)


class ShowRequest(BaseModel):
    venue_id: int
    title: str = Field(min_length=1, max_length=160)
    kind: str = Field(pattern="^(movie|concert)$")
    description: str = Field(default="", max_length=1000)
    starts_at: int                        # Unix epoch seconds
    prices: dict[str, int]                # section_id (as string) -> minor units


# ---------------------------------------------------------------------------
# Public reads
# ---------------------------------------------------------------------------

@router.get("/shows")
def browse_shows(
    kind: Optional[str] = Query(default=None, pattern="^(movie|concert)$"),
    city: Optional[str] = None,
    search: Optional[str] = Query(default=None, max_length=120),
    include_past: bool = False,
):
    """Browse upcoming shows. All filters are optional and combine with AND."""
    return {
        "shows": catalogue.list_shows(
            kind=kind, city=city, search=search, include_past=include_past
        ),
        "cities": catalogue.list_cities(),
    }


@router.get("/venues")
def get_venues():
    """Venue list with section sizes. Needed by the organiser's show form."""
    return {"venues": catalogue.list_venues()}


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@router.post("/venues", status_code=status.HTTP_201_CREATED)
def create_venue(
    payload: VenueRequest,
    user: dict = Depends(auth.require_role("admin")),
):
    """Create a venue and build out its seats."""
    try:
        return catalogue.create_venue(
            payload.name,
            payload.city,
            [section.model_dump() for section in payload.sections],
        )
    except catalogue.CatalogueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error))


# ---------------------------------------------------------------------------
# Organiser
# ---------------------------------------------------------------------------

@router.post("/shows", status_code=status.HTTP_201_CREATED)
def create_show(
    payload: ShowRequest,
    user: dict = Depends(auth.require_role("organiser")),
):
    """List a movie or concert with per-section pricing."""
    try:
        return catalogue.create_show(
            organiser_id=user["id"],
            venue_id=payload.venue_id,
            title=payload.title,
            kind=payload.kind,
            description=payload.description,
            starts_at=payload.starts_at,
            prices=payload.prices,
        )
    except catalogue.CatalogueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error))


@router.get("/organiser/shows")
def my_shows(user: dict = Depends(auth.require_role("organiser"))):
    """Every show this organiser has listed, past ones included."""
    return {
        "shows": catalogue.list_shows(organiser_id=user["id"], include_past=True)
    }


@router.get("/organiser/shows/{show_id}/report")
def show_report(show_id: int, user: dict = Depends(auth.require_role("organiser"))):
    """
    Booking summary and revenue for one show.

    Returns 404 rather than 403 when the show belongs to another organiser.
    A 403 would confirm the show exists, letting anyone enumerate the catalogue
    by id; from outside, "not yours" and "not there" should look the same.
    """
    report = catalogue.show_report(show_id, user["id"])
    if not report:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Show not found.")
    return report
