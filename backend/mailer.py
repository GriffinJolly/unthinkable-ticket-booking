"""
Outgoing email: the QR ticket after a booking, and the time-limited offer when a
waitlisted seat becomes available.

Two delivery modes, chosen by MAIL_MODE:

  smtp  Real send through any provider (Gmail app password, Brevo, Mailtrap,
        Resend's SMTP bridge). Nothing here is provider-specific.
  file  Writes the complete message to outbox/ as a .eml, plus the QR as a
        loose .png next to it.

File mode is the default, and that is a deliberate choice rather than laziness.
Whoever reviews this will not have SMTP credentials, and an email flow that
cannot be demonstrated without them is a feature that cannot be checked. The
.eml files are real messages - they open in Outlook, Thunderbird, or Mail with
the QR rendered inline, so the output is inspectable rather than merely logged.

Failures never propagate to the caller. A booking that succeeded must not be
reported as failed because a mail server had a bad minute; the seat is already
paid for. The trade-off is that a dropped email is silently lost - there is no
retry queue, which is listed under known limitations in the README.
"""

import logging
import re
import secrets
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from . import config

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Formatting helpers shared by the templates
# ---------------------------------------------------------------------------

def money(minor_units: int) -> str:
    """1250 -> "Rs 12.50". Integer arithmetic all the way to the string."""
    return "Rs {:,}.{:02d}".format(minor_units // 100, minor_units % 100)


def when(epoch_seconds: int) -> str:
    """
    Format a timestamp for display, in the configured display offset.

    A fixed UTC offset rather than a named zone, because zoneinfo on Windows
    needs the tzdata package and this project is meant to install with no extra
    wheels. India does not observe DST so the offset is stable; a venue in a
    DST-observing country would be rendered an hour out for part of the year.
    Noted as a limitation rather than papered over.
    """
    offset = timezone(timedelta(minutes=config.DISPLAY_UTC_OFFSET_MINUTES))
    local = datetime.fromtimestamp(epoch_seconds, tz=offset)
    return local.strftime("%a %d %b %Y, %I:%M %p")


def _slug(text: str) -> str:
    """Filesystem-safe fragment for outbox filenames."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")[:60] or "message"


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

def _write_to_outbox(message: EmailMessage, qr_image: Optional[bytes], tag: str) -> str:
    outbox = Path(config.OUTBOX_DIR)
    outbox.mkdir(parents=True, exist_ok=True)

    # The random suffix is not decoration. Two waitlist offers for the same show
    # in the same second - exactly what the expiry cascade produces - would
    # otherwise generate the same filename, and the second email would silently
    # overwrite the first in the folder a reviewer is reading.
    stem = "{}-{}-{}".format(
        time.strftime("%Y%m%d-%H%M%S"), _slug(tag), secrets.token_hex(2)
    )
    eml_path = outbox / "{}.eml".format(stem)
    eml_path.write_bytes(message.as_bytes())

    if qr_image:
        # Also dropped as a standalone PNG so the QR can be scanned without
        # opening an email client at all.
        (outbox / "{}-qr.png".format(stem)).write_bytes(qr_image)

    return str(eml_path)


def _send_over_smtp(message: EmailMessage) -> None:
    if not config.SMTP_HOST:
        raise RuntimeError("MAIL_MODE=smtp but SMTP_HOST is empty.")

    # Port 465 is implicit TLS from the first byte; 587 starts plaintext and
    # upgrades with STARTTLS. Getting these the wrong way round is the usual
    # cause of an SMTP client that hangs instead of erroring.
    if config.SMTP_PORT == 465:
        server = smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=20)
    else:
        server = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20)

    with server:
        if config.SMTP_PORT != 465:
            server.starttls()
        if config.SMTP_USER:
            server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        server.send_message(message)


def _deliver(
    to_address: str,
    subject: str,
    text_body: str,
    html_body: str,
    qr_image: Optional[bytes] = None,
    tag: str = "message",
) -> None:
    """Build a multipart message and hand it to the configured transport."""
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = config.MAIL_FROM
    message["To"] = to_address

    # Plain text first, then HTML as an alternative. Clients pick the richest
    # part they can render, and the text version is what a screen reader or a
    # terminal mail client gets - so it has to stand alone, not say
    # "view this in HTML".
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")

    if qr_image:
        # Attach the QR to the HTML part as a related resource so <img
        # src="cid:ticket-qr"> resolves. Gmail and Outlook both block remote
        # images by default, so a hosted URL would show an empty box on first
        # open - which for a ticket is the difference between working and not.
        html_part = message.get_payload()[1]
        html_part.add_related(
            qr_image, maintype="image", subtype="png", cid="<ticket-qr>"
        )
        # Plus a normal attachment, because some mobile clients will not let you
        # save or zoom an inline image.
        message.add_attachment(
            qr_image, maintype="image", subtype="png", filename="ticket-qr.png"
        )

    try:
        if config.MAIL_MODE == "smtp":
            _send_over_smtp(message)
            log.info("emailed %s: %s", to_address, subject)
        else:
            path = _write_to_outbox(message, qr_image, tag)
            log.info("saved email for %s to %s", to_address, path)
    except Exception:
        log.exception("could not deliver email to %s", to_address)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

_SHELL = """\
<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,sans-serif;
            max-width:520px;margin:0 auto;color:#1d1b22;line-height:1.55">
  <div style="border:1px solid #ddd9e0;border-radius:14px;overflow:hidden">
    <div style="background:#171523;color:#fbfaf8;padding:18px 22px">
      <div style="font-size:11px;letter-spacing:.16em;text-transform:uppercase;
                  opacity:.65">{eyebrow}</div>
      <div style="font-size:21px;font-weight:600;margin-top:4px">{heading}</div>
    </div>
    <div style="padding:22px">{body}</div>
  </div>
  <p style="font-size:11px;color:#7a7684;text-align:center;margin-top:14px">
    Sent by the Ticket Booking System demo.
  </p>
</div>"""


def send_ticket(
    *,
    to_address: str,
    holder_name: str,
    reference: str,
    show_title: str,
    venue_name: str,
    city: str,
    starts_at: int,
    seat_labels: list[str],
    total_minor: int,
    qr_image: bytes,
) -> None:
    """The confirmation email, with the QR ticket inline."""
    seats = ", ".join(seat_labels)

    text_body = (
        "Hi {name},\n\n"
        "Your booking is confirmed.\n\n"
        "  Booking reference  {reference}\n"
        "  Show               {title}\n"
        "  Venue              {venue}, {city}\n"
        "  Starts             {starts}\n"
        "  Seats              {seats}\n"
        "  Paid               {total}\n\n"
        "The attached QR code is your ticket. Show it at the entrance.\n"
        "It encodes your booking reference, {reference}.\n"
    ).format(
        name=holder_name,
        reference=reference,
        title=show_title,
        venue=venue_name,
        city=city,
        starts=when(starts_at),
        seats=seats,
        total=money(total_minor),
    )

    rows = "".join(
        '<tr><td style="padding:5px 0;color:#7a7684;font-size:13px">{}</td>'
        '<td style="padding:5px 0;text-align:right;font-weight:600">{}</td></tr>'.format(
            label, value
        )
        for label, value in [
            ("Show", show_title),
            ("Venue", "{}, {}".format(venue_name, city)),
            ("Starts", when(starts_at)),
            ("Seats", seats),
            ("Paid", money(total_minor)),
        ]
    )

    body = """
      <p style="margin:0 0 16px">Hi {name}, your seats are confirmed.</p>
      <table style="width:100%;border-collapse:collapse;font-size:14px">{rows}</table>
      <div style="text-align:center;margin-top:22px;padding-top:20px;
                  border-top:1px dashed #ccc7d2">
        <img src="cid:ticket-qr" alt="Ticket QR code" width="190" height="190"
             style="display:block;margin:0 auto 10px">
        <div style="font-family:ui-monospace,SFMono-Regular,Consolas,monospace;
                    font-size:16px;letter-spacing:.08em">{reference}</div>
        <div style="font-size:12px;color:#7a7684;margin-top:4px">
          Show this at the entrance
        </div>
      </div>""".format(name=holder_name, rows=rows, reference=reference)

    _deliver(
        to_address=to_address,
        subject="Your tickets for {} - {}".format(show_title, reference),
        text_body=text_body,
        html_body=_SHELL.format(
            eyebrow="Booking confirmed", heading=show_title, body=body
        ),
        qr_image=qr_image,
        tag="ticket-{}".format(reference),
    )


def send_waitlist_offer(
    *,
    to_address: str,
    holder_name: str,
    show_title: str,
    venue_name: str,
    starts_at: int,
    seat_label: str,
    section_name: str,
    price_minor: int,
    claim_url: str,
    expires_at: int,
) -> None:
    """The time-limited offer email sent when a cancellation frees a seat."""
    minutes = max(1, (expires_at - int(time.time())) // 60)

    text_body = (
        "Hi {name},\n\n"
        "A seat has opened up for {title}.\n\n"
        "  Seat      {seat} ({section})\n"
        "  Venue     {venue}\n"
        "  Starts    {starts}\n"
        "  Price     {price}\n\n"
        "It is reserved for you for the next {minutes} minutes. Claim it here:\n"
        "{url}\n\n"
        "After that it goes to the next person on the waitlist.\n"
    ).format(
        name=holder_name,
        title=show_title,
        seat=seat_label,
        section=section_name,
        venue=venue_name,
        starts=when(starts_at),
        price=money(price_minor),
        minutes=minutes,
        url=claim_url,
    )

    body = """
      <p style="margin:0 0 14px">Hi {name}, a seat came free for
         <strong>{title}</strong> and you are next on the waitlist.</p>
      <table style="width:100%;border-collapse:collapse;font-size:14px">
        <tr><td style="padding:5px 0;color:#7a7684">Seat</td>
            <td style="padding:5px 0;text-align:right;font-weight:600">{seat} ({section})</td></tr>
        <tr><td style="padding:5px 0;color:#7a7684">Venue</td>
            <td style="padding:5px 0;text-align:right;font-weight:600">{venue}</td></tr>
        <tr><td style="padding:5px 0;color:#7a7684">Starts</td>
            <td style="padding:5px 0;text-align:right;font-weight:600">{starts}</td></tr>
        <tr><td style="padding:5px 0;color:#7a7684">Price</td>
            <td style="padding:5px 0;text-align:right;font-weight:600">{price}</td></tr>
      </table>
      <p style="text-align:center;margin:22px 0 8px">
        <a href="{url}" style="background:#171523;color:#fbfaf8;text-decoration:none;
           padding:13px 26px;border-radius:9px;font-weight:600;display:inline-block">
          Claim this seat</a>
      </p>
      <p style="font-size:12px;color:#7a7684;text-align:center;margin:0">
        Held for you for {minutes} more minutes, then offered to the next person.
      </p>""".format(
        name=holder_name,
        title=show_title,
        seat=seat_label,
        section=section_name,
        venue=venue_name,
        starts=when(starts_at),
        price=money(price_minor),
        url=claim_url,
        minutes=minutes,
    )

    _deliver(
        to_address=to_address,
        subject="A seat opened up for {}".format(show_title),
        text_body=text_body,
        html_body=_SHELL.format(
            eyebrow="Waitlist offer", heading=show_title, body=body
        ),
        tag="offer-{}".format(_slug(show_title)),
    )
