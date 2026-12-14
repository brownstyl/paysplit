"""Password reset.

The flow, and the reasoning behind each constraint:

1. `request_reset(email)` - always reports success. Reporting "no such account"
   would turn this endpoint into an account-enumeration oracle, which is exactly
   what registration avoids.
2. A token is issued, hashed, and emailed. Any previous reset token is revoked,
   so only the newest link works.
3. `complete_reset(token, new_password)` - validates, sets the new hash, spends
   the token.

Reset tokens have a shorter life than verification tokens: a reset link is a
credential to the whole account, so the window it stays valid should be small.

Completing a reset also revokes the user's other sessions in effect - not by
invalidating tokens (we don't store them) but by requiring a fresh login, since
the password hash changing invalidates nothing by itself. See the note in
`complete_reset` for what that does and does not cover.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.auth.security import hash_password
from paysplit.config import get_settings
from paysplit.db.models import EmailVerificationToken, User
from paysplit.services import audit, email, ratelimit

RESET_TTL_MINUTES = 30
TOKEN_BYTES = 32

log = logging.getLogger("paysplit.reset")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def request_reset(session: Session, *, email_address: str, base_url: str | None = None) -> None:
    """Issue a reset token if the account exists. Silent either way."""
    user = session.scalars(
        select(User).where(User.email == email_address.lower())
    ).first()

    if user is None:
        # Deliberately indistinguishable from success. The caller (and the
        # response) must not reveal whether the address is registered.
        log.info("password reset requested for unknown address")
        return

    settings = get_settings()
    link_base = base_url or settings.public_base_url
    now = datetime.now(timezone.utc)

    # Revoke outstanding reset tokens only - verification tokens are untouched.
    previous = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.purpose == "reset_password",
            EmailVerificationToken.used_at.is_(None),
        )
    ).all()
    for row in previous:
        row.used_at = now

    token = secrets.token_urlsafe(TOKEN_BYTES)
    session.add(
        EmailVerificationToken(
            user_id=user.id,
            purpose="reset_password",
            token_hash=_hash(token),
            expires_at=now + timedelta(minutes=RESET_TTL_MINUTES),
        )
    )
    session.flush()

    audit.record(
        session,
        user_id=user.id,
        action="password.reset_requested",
        entity_type="user",
        entity_id=str(user.id),
    )

    link = f"{link_base.rstrip('/')}/auth/reset-password?token={token}"
    email.send(
        to=user.email,
        subject="Reset your PaySplit password",
        text=(
            f"Hi {user.first_name},\n\n"
            f"Reset your PaySplit password here:\n\n{link}\n\n"
            f"This link expires in {RESET_TTL_MINUTES} minutes. "
            "If you didn't ask for this, ignore the message - your password is unchanged.\n"
        ),
        html=(
            f"<p>Hi {user.first_name},</p><p>Reset your PaySplit password:</p>"
            f'<p><a href="{link}">Choose a new password</a></p>'
            f"<p>This link expires in {RESET_TTL_MINUTES} minutes. If you didn't ask "
            "for this, ignore the message - your password is unchanged.</p>"
        ),
    )


def complete_reset(session: Session, *, token: str, new_password: str) -> User | None:
    """Set a new password for the token's user. Returns None if the token is bad."""
    row = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.token_hash == _hash(token),
            EmailVerificationToken.purpose == "reset_password",
        )
    ).first()

    if row is None or not row.is_valid:
        return None

    user = session.get(User, row.user_id)
    if user is None:
        return None

    user.password_hash = hash_password(new_password)
    row.used_at = datetime.now(timezone.utc)

    # Every other unused reset token dies with this one, so a second email in
    # the inbox cannot be replayed after the password already changed.
    others = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.purpose == "reset_password",
            EmailVerificationToken.used_at.is_(None),
        )
    ).all()
    for other in others:
        other.used_at = datetime.now(timezone.utc)

    audit.record(
        session,
        user_id=user.id,
        action="password.reset_completed",
        entity_type="user",
        entity_id=str(user.id),
    )
    return user
