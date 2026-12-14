"""Transactional email over SMTP (ZeptoMail).

The brief supplies these credentials, so this is a real integration rather than
a stub: the same code path that sends a verification link in development sends
it from the deployed instance.

Two deliberate choices:

- **`smtplib` from the standard library, not a provider SDK.** SMTP is the
  interface; ZeptoMail is one server that speaks it. Swapping providers is an
  env-var change, not a code change - the same reasoning as the payment port.
- **Failures never propagate to the caller.** A registration that succeeds but
  whose email bounces must still create the account. Otherwise a mail outage
  becomes a signup outage, and the user is left thinking registration is broken.
  The failure is logged with enough context to resend later.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from paysplit.config import get_settings

log = logging.getLogger("paysplit.mail")


def _build_message(*, to: str, subject: str, text: str, html: str | None = None) -> EmailMessage:
    settings = get_settings()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("PaySplit", settings.mail_from))
    msg["To"] = to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


def send(*, to: str, subject: str, text: str, html: str | None = None) -> bool:
    """Send one message. Returns whether it was accepted by the server.

    Never raises: a caller should be able to `if not send(...): log/retry`
    without wrapping every call site in try/except.
    """
    settings = get_settings()

    if not settings.smtp_password:
        # A missing password is a configuration state, not a bug. Log once loudly
        # and let the caller continue; the token still exists and can be resent.
        log.warning("SMTP_PASSWORD is not set; skipping email to %s", to)
        return False

    try:
        message = _build_message(to=to, subject=subject, text=text, html=html)

        # 465 is implicit TLS (SSL from the first byte); 587 is plaintext then
        # STARTTLS. Using the wrong one for the port hangs until timeout rather
        # than failing fast, which is the worst kind of mail bug.
        if settings.smtp_port == 465:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=15) as server:
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)
        else:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
                server.starttls(context=ssl.create_default_context())
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)

        log.info("email sent to %s subject=%r", to, subject)
        return True

    except Exception:
        # Log the recipient and subject, never the body - it can contain a
        # verification link, which is a credential.
        log.exception("email send failed to %s subject=%r", to, subject)
        return False


def send_verification(*, to: str, first_name: str, token: str, base_url: str) -> bool:
    # Point at the API, not the docs page. `/auth/verify-email` is a plain GET
    # that returns JSON; linking to a UI route that doesn't exist is the other
    # way these links end up "broken".
    link = f"{base_url.rstrip('/')}/auth/verify-email?token={token}"

    text = (
        f"Hi {first_name},\n\n"
        "Confirm your email address to finish setting up PaySplit:\n\n"
        f"{link}\n\n"
        "This link expires in 24 hours. If you didn't create a PaySplit account, "
        "ignore this message.\n"
    )
    html = (
        f"<p>Hi {first_name},</p>"
        "<p>Confirm your email address to finish setting up PaySplit:</p>"
        f'<p><a href="{link}">Verify my email</a></p>'
        "<p>This link expires in 24 hours. If you didn't create a PaySplit "
        "account, ignore this message.</p>"
    )
    return send(to=to, subject="Verify your PaySplit email", text=text, html=html)
