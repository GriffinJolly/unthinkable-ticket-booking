"""Registration, sign-in, and "who am I"."""

import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from . import auth, database

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _clean_email(value: str) -> str:
    """
    Normalise and sanity-check an email address.

    Deliberately not a full RFC 5322 validator. Those regexes are famously
    wrong in both directions, and pydantic's EmailStr would mean adding the
    email-validator package for a check that proves nothing anyway - the only
    real proof an address works is that mail sent to it arrives. So this rejects
    the obviously broken and lets the confirmation email do the rest.
    """
    email = value.strip().lower()
    local, sep, domain = email.partition("@")
    if not sep or not local or "." not in domain or any(c.isspace() for c in email):
        raise ValueError("That does not look like an email address.")
    return email


class RegisterRequest(BaseModel):
    email: str
    password: str = Field(min_length=8, max_length=200)
    full_name: str = Field(min_length=1, max_length=120)
    # Admin is absent from this list on purpose. Self-service admin signup would
    # let anyone create venues; the demo admin comes from seed.py, and a real
    # deployment would promote accounts out of band.
    role: str = Field(default="customer", pattern="^(customer|organiser)$")

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        return _clean_email(value)


class LoginRequest(BaseModel):
    email: str
    password: str


def _session_payload(user_id: int, email: str, full_name: str, role: str) -> dict:
    return {
        "token": auth.create_token(user_id, role),
        "user": {
            "id": user_id,
            "email": email,
            "full_name": full_name,
            "role": role,
        },
    }


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest):
    """Create an account and return a token, so signup lands you signed in."""
    email = payload.email  # already normalised by the validator

    try:
        with database.write_transaction() as connection:
            user_id = connection.execute(
                """
                INSERT INTO users (email, password_hash, full_name, role, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    email,
                    auth.hash_password(payload.password),
                    payload.full_name.strip(),
                    payload.role,
                    int(time.time()),
                ),
            ).lastrowid
    except sqlite3.IntegrityError:
        # Caught from the UNIQUE index rather than pre-checked with a SELECT.
        # A check-then-insert would let two simultaneous signups for the same
        # address both pass the check.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with that email already exists.",
        )

    return _session_payload(user_id, email, payload.full_name.strip(), payload.role)


@router.post("/login")
def login(payload: LoginRequest):
    with database.read_connection() as connection:
        user = connection.execute(
            "SELECT id, email, password_hash, full_name, role FROM users WHERE email = ? COLLATE NOCASE",
            (payload.email.strip(),),
        ).fetchone()

    # One message for "no such account" and "wrong password". Distinguishing
    # them turns the login form into a tool for finding out who has an account.
    if not user or not auth.verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Those details do not match an account.",
        )

    return _session_payload(
        user["id"], user["email"], user["full_name"], user["role"]
    )


@router.get("/me")
def me(user: dict = Depends(auth.current_user)):
    """Used on page load to restore a session from a stored token."""
    return user
