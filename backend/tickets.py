"""
QR ticket generation and verification.

The QR encodes the booking reference plus a short HMAC of it, signed with the
server's secret:

    TKT1|TKT-4F2A9C|9d41c0be7a52

Encoding the bare reference would have been enough to satisfy the brief, and it
is what most implementations do. The problem with it shows up at the gate: a
reference is short and typeable, so anyone can generate a QR containing a
plausible-looking code, and the only way to catch it is a database lookup. With
a signature, a forged code fails arithmetic before it costs a query, and a
scanner can reject it while offline.

What the signature does NOT do is stop a real ticket being screenshotted and
shared. The payload is static, so it is a bearer token, and bookings.check_in
validates it without recording the scan - the same QR passes the gate as many
times as it is presented. Enforcing single use needs a scans table and a write on
every scan; a rotating time-based code would be stronger still. Both are out of
scope here and both are written down in the README's limitations.
"""

import hashlib
import hmac
import io
from typing import Optional

import qrcode

from . import config

PAYLOAD_VERSION = "TKT1"
SIGNATURE_LENGTH = 12


def _signature(reference: str) -> str:
    """Truncated HMAC-SHA256 of the reference under the server secret."""
    digest = hmac.new(
        config.JWT_SECRET.encode(), reference.encode(), hashlib.sha256
    ).hexdigest()
    # 12 hex chars is 48 bits. Forging one needs ~2^47 guesses against a live
    # endpoint, and a full-length hash would push the QR into a denser version
    # that phone cameras read less reliably at an angle.
    return digest[:SIGNATURE_LENGTH]


def build_payload(reference: str) -> str:
    """The exact string that goes into the QR image."""
    return "{}|{}|{}".format(PAYLOAD_VERSION, reference, _signature(reference))


def read_payload(payload: str) -> Optional[str]:
    """
    Validate a scanned payload and return the booking reference inside it.

    None means the QR was not issued by this server. The caller decides what to
    do with a None; this function deliberately does not raise, because an
    unreadable ticket at a gate is an expected event, not an exception.
    """
    parts = payload.strip().split("|")
    if len(parts) != 3:
        return None

    version, reference, provided = parts
    if version != PAYLOAD_VERSION:
        return None
    if not hmac.compare_digest(provided, _signature(reference)):
        return None
    return reference


def qr_png(reference: str) -> bytes:
    """Render the ticket QR as PNG bytes."""
    code = qrcode.QRCode(
        version=None,                                  # smallest that fits
        error_correction=qrcode.constants.ERROR_CORRECT_M,  # ~15% recoverable
        box_size=8,
        border=2,
    )
    code.add_data(build_payload(reference))
    code.make(fit=True)

    image = code.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
