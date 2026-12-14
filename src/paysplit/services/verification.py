"""Email verification (FR-01).

The rules the PRD sets, and how each is met:

- valid, unexpired token verifies the account -> `consume()`
- invalid or expired token does NOT verify -> returns None, caller 400s
- user can request another message, subject to rate limits -> `issue()` revokes
  the old token, and the route is rate limited
- cannot proceed to profile setup until verified -> enforced in `deps.py`

Tokens are stored hashed and compared in constant time, so a token cannot be
guessed by timing and a database dump does not contain working links.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.db.models import EmailVerificationToken, User
from paysplit.services import audit, email

TOKEN_TTL_HOURS = 24
TOKEN_BYTES = 32

log = logging.getLogger("paysplit.verification")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(session: Session, *, user: User, base_url: str | None = None) -> str | None:
    """Create a token and email it. Returns the plaintext token in non-production.

    Revoking previous tokens first is what makes "resend" safe: only the newest
    link works, so an old email sitting in an inbox cannot be used later.

    `base_url` should come from settings (PUBLIC_BASE_URL). The argument exists
    so tests can inject one.
    """
    from paysplit.config import get_settings

    settings = get_settings()
    link_base = base_url or settings.public_base_url
    # Revoke anything outstanding for this user.
    previous = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.purpose == "verify_email",
            EmailVerificationToken.used_at.is_(None),
        )
    ).all()
    now = datetime.now(timezone.utc)
    for row in previous:
        row.used_at = now  # mark consumed rather than delete: keeps the trail

    token = secrets.token_urlsafe(TOKEN_BYTES)
    session.add(
        EmailVerificationToken(
            user_id=user.id,
            purpose="verify_email",
            token_hash=_hash(token),
            expires_at=now + timedelta(hours=TOKEN_TTL_HOURS),
        )
    )
    session.flush()

    audit.record(
        session,
        user_id=user.id,
        action="email.verification_issued",
        entity_type="user",
        entity_id=str(user.id),
    )

    delivered = email.send_verification(
        to=user.email, first_name=user.first_name, token=token, base_url=link_base
    )

    if delivered:
        return None

    # The email could not be sent. Returning the token is a development
    # convenience ONLY, and must be opted into explicitly (EXPOSE_VERIFICATION_TOKEN).
    # Keying this off APP_ENV was wrong: a deployment that forgot to set it would
    # hand a working token to anyone who registered, bypassing email verification
    # entirely.
    if settings.expose_verification_token:
        log.warning(
            "email delivery failed and EXPOSE_VERIFICATION_TOKEN is on: "
            "returning token in the response. Never enable this in production."
        )
        return token

    log.error(
        "verification email could not be sent to %s; the account is unverified "
        "and the user must request a resend once email is configured",
        user.email,
    )
    return None


def consume(session: Session, *, token: str) -> User | None:
    """Verify the account for this token, or return None.

    One UPDATE-shaped operation: mark used, flip the user's flag. Doing both in
    the same transaction means a crash between them cannot leave a token spent
    but an account unverified.
    """
    row = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.token_hash == _hash(token),
            # Purpose matters: a reset token must not verify an email address.
            EmailVerificationToken.purpose == "verify_email",
        )
    ).first()

    if row is None:
        return None

    # Constant-time comparison is belt-and-braces: the lookup was by hash, but
    # this keeps the habit and costs nothing.
    if not hmac.compare_digest(row.token_hash, _hash(token)):
        return None

    if not row.is_valid:
        return None

    user = session.get(User, row.user_id)
    if user is None:
        return None

    now = datetime.now(timezone.utc)
    row.used_at = now
    user.email_verified = True

    audit.record(
        session,
        user_id=user.id,
        action="email.verified",
        entity_type="user",
        entity_id=str(user.id),
    )
    return user
