"""
Password hashing, JWT issue/verify, and the FastAPI dependencies that turn a
bearer token into a user row with a role.

Password hashing uses hashlib.pbkdf2_hmac from the standard library rather than
bcrypt or argon2. Two reasons: the brief asks for minimal dependencies, and
bcrypt ships compiled wheels that are a common cause of "it does not install on
the reviewer's machine". PBKDF2-HMAC-SHA256 at 240k iterations is a legitimate
choice - it is what NIST specifies and what Django shipped as its default for
years. It is more parallelisable on a GPU than argon2id, so argon2id is the
better answer for a real product where the dependency is acceptable.
"""

import base64
import hashlib
import hmac
import secrets
import time
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request, status

from . import config, database

PBKDF2_ITERATIONS = 240_000


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    """
    Hash a password into "pbkdf2_sha256$iterations$salt$hash".

    The iteration count is stored inside the string rather than read from a
    constant at verify time. That is what lets the cost be raised later without
    locking out every existing user: old hashes keep verifying at their original
    cost, new ones use the new one.
    """
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    """Check a password against a stored hash. False on anything malformed."""
    try:
        algorithm, iterations, salt_b64, digest_b64 = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), base64.b64decode(salt_b64), int(iterations)
        )
    except (ValueError, TypeError):
        return False

    # compare_digest, not ==. A plain comparison returns as soon as two bytes
    # differ, and that timing difference is measurable over enough requests.
    return hmac.compare_digest(expected, actual)


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------

def create_token(user_id: int, role: str) -> str:
    """Issue a signed JWT carrying the user id and role."""
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + config.JWT_TTL_HOURS * 3600,
    }
    return jwt.encode(payload, config.JWT_SECRET, algorithm="HS256")


def decode_token(token: str) -> Optional[dict]:
    """Return the payload, or None if the token is invalid or expired."""
    try:
        return jwt.decode(token, config.JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None


# ---------------------------------------------------------------------------
# Request dependencies
# ---------------------------------------------------------------------------

def _user_from_request(request: Request) -> Optional[dict]:
    """Pull the bearer token off the request and load the matching user."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None

    payload = decode_token(header[7:])
    if not payload:
        return None

    # The role is re-read from the database rather than trusted from the token.
    # A token issued before an admin changed someone's role would otherwise keep
    # working at the old privilege level until it expired.
    with database.read_connection() as connection:
        row = connection.execute(
            "SELECT id, email, full_name, role FROM users WHERE id = ?",
            (payload.get("sub"),),
        ).fetchone()

    return dict(row) if row else None


def current_user(request: Request) -> dict:
    """Dependency for any endpoint that requires a logged-in user."""
    user = _user_from_request(request)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in to continue.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def optional_user(request: Request) -> Optional[dict]:
    """
    Dependency for endpoints that behave differently when signed in but do not
    require it - the seat map, for instance, highlights your own held seats.
    """
    return _user_from_request(request)


def require_role(*allowed: str):
    """
    Build a dependency that admits only the given roles.

        @router.post("/venues", dependencies=[Depends(require_role("admin"))])

    Admin is deliberately NOT a superuser here: an admin managing venues has no
    business creating shows on an organiser's behalf, so each endpoint lists the
    roles it actually serves. That keeps the permission model readable at the
    call site instead of hidden in a hierarchy.
    """

    def guard(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This action needs a {} account.".format(" or ".join(allowed)),
            )
        return user

    return guard


def warn_if_default_secret() -> Optional[str]:
    """Return a warning string if the JWT secret was never changed."""
    if config.JWT_SECRET == "dev-secret-change-me":
        return (
            "JWT_SECRET is still the built-in development value. "
            "Set it in .env before exposing this to a network."
        )
    return None
