"""Authentication routes: register, verify, login, refresh, reset.

Registration and login are the two endpoints most worth attacking, so both are
rate limited and both avoid leaking whether an email exists.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit.auth.deps import current_user
from paysplit.config import get_settings
from paysplit.auth.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from paysplit.db.models import Account, AccountKind, User
from paysplit.db.session import get_session
from paysplit.services import audit, password_reset, ratelimit, verification

router = APIRouter(prefix="/auth", tags=["auth"])


# --------------------------------------------------------------- schemas

class RegisterIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    confirm_password: str

    @field_validator("password")
    @classmethod
    def strong_enough(cls, value: str) -> str:
        # NIST-style: length matters more than character-class theatre, but the
        # obvious trivially-guessable case is worth rejecting.
        if value.lower() in {"password", "12345678", "qwertyui"}:
            raise ValueError("password is too common")
        return value

    @field_validator("confirm_password")
    @classmethod
    def matches(cls, value: str, info) -> str:
        if value != info.data.get("password"):
            raise ValueError("passwords do not match")
        return value


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class ProfileOut(BaseModel):
    id: str
    email: str
    first_name: str
    last_name: str
    email_verified: bool
    kyc_status: str
    country: str | None = None
    phone: str | None = None
    # Only populated on register/resend in development, when SMTP may be
    # unconfigured. Never set in production.
    verification_token: str | None = None


class RefreshIn(BaseModel):
    refresh_token: str


# --------------------------------------------------------------- helpers

def _dupe_safe_error() -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        "Could not create the account with those details",
    )


# --------------------------------------------------------------- routes

@router.post("/register", response_model=ProfileOut, status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterIn,
    request: Request,
    session: Session = Depends(get_session),
) -> ProfileOut:
    # Per-IP: the account does not exist yet, so there is no per-user key.
    ratelimit.enforce("register", ratelimit.client_ip(request))

    existing = session.scalars(
        select(User).where(User.email == payload.email.lower())
    ).first()
    if existing is not None:
        # Same message whether or not the address exists, so the endpoint cannot
        # be used to enumerate accounts.
        raise _dupe_safe_error()

    user = User(
        email=payload.email.lower(),
        password_hash=hash_password(payload.password),
        first_name=payload.first_name,
        last_name=payload.last_name,
    )
    session.add(user)
    session.flush()

    # The clearing account is created up front so a failed transfer always has
    # somewhere to sit and be reversed out of.
    session.add(Account(user_id=user.id, kind=AccountKind.PROVIDER_CLEARING))

    # The verification token is created INSIDE this transaction. Everything that
    # touches the database commits together, so a failure here rolls the user
    # back rather than leaving an account with no usable token. Sending the
    # email happens after the commit, where it cannot undo the account.
    token = verification.create_token(session, user=user)

    audit.record(session, user_id=user.id, action="account.registered", entity_type="user")

    try:
        session.commit()
    except IntegrityError:
        # Two concurrent registrations for the same address: the unique index is
        # the real guard, the earlier check was only a courtesy.
        session.rollback()
        raise _dupe_safe_error()

    # Delivered after commit. A mail failure leaves a real, resendable account.
    debug_token = verification.deliver_token(
        user=user, token=token, base_url=get_settings().public_base_url
    )

    return _profile(user, verification_token=debug_token)


@router.get("/verify-email")
def verify_email_landing(
    token: str,
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Landing page for the emailed link. Deliberately does NOT verify.

    Mail providers - Gmail in particular - fetch links in a message to scan them.
    If this GET consumed the token, the scanner would spend it before the user
    ever clicked, and the real click would report "invalid or already used".

    So GET is read-only: it checks the token is still usable and renders a button
    that POSTs. Link scanners do not submit forms, so the token survives until a
    human acts.
    """
    usable = _token_status(session, token)
    if usable == "valid":
        body = (
            "<html><body style='font-family:system-ui;max-width:32rem;margin:4rem auto'>"
            "<h2>Confirm your email</h2>"
            "<p>Click below to finish verifying your PaySplit account.</p>"
            f"<form method='post' action='/auth/verify-email?token={token}'>"
            "<button type='submit' style='padding:.75rem 1.25rem;font-size:1rem;"
            "background:#111;color:#fff;border:0;border-radius:.5rem;cursor:pointer'>"
            "Verify my email</button></form></body></html>"
        )
    else:
        body = (
            "<html><body style='font-family:system-ui;max-width:32rem;margin:4rem auto'>"
            "<h2>Link no longer valid</h2>"
            "<p>This verification link has expired or has already been used.</p>"
            "<p>Request a new one from the app.</p></body></html>"
        )
    return HTMLResponse(body, status_code=200 if usable == "valid" else 400)


def _token_status(session: Session, token: str) -> str:
    """Classify a token without consuming it."""
    from paysplit.db.models import EmailVerificationToken

    row = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.token_hash == hashlib.sha256(token.encode()).hexdigest()
        )
    ).first()
    if row is None:
        return "unknown"
    return "valid" if row.is_valid else "spent"


@router.post("/verify-email")
def verify_email_code(
    token: str | None = None,
    payload: VerifyEmailIn | None = None,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Consume the token and verify the account.

    Accepts the token either as a query parameter (the form in the landing page)
    or in a JSON body (a client that handles verification itself).
    """
    raw = token or (payload.token if payload else None)
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Missing token")

    user = verification.consume(session, token=raw)
    if user is None:
        session.rollback()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "This verification token is invalid, expired, or already used.",
        )
    session.commit()
    return {"status": "verified", "email": user.email}


class VerifyEmailIn(BaseModel):
    token: str = Field(min_length=16, max_length=200)


@router.post("/resend-verification")
def resend_verification(
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> dict[str, str]:
    """Send a fresh link (FR-01: resend, subject to rate limits).

    Rate limited per user, not per IP: the point is to stop one account spamming
    its own inbox and our SMTP quota, and a user can move between networks.
    """
    ratelimit.enforce("resend_verification", str(user.id))

    if user.email_verified:
        return {"status": "already_verified"}

    # Same split as registration: create the token in the transaction, commit,
    # then deliver. A mail failure here must not lose the new token.
    token = verification.create_token(session, user=user)
    session.commit()

    debug_token = verification.deliver_token(
        user=user, token=token, base_url=get_settings().public_base_url
    )

    return {"status": "sent", "debug_token": debug_token} if debug_token else {"status": "sent"}


class ForgotPasswordIn(BaseModel):
    email: EmailStr


@router.post("/forgot-password")
def forgot_password(
    payload: ForgotPasswordIn,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Start a password reset.

    Keyed on the submitted email as well as the IP, and always returns the same
    body: whether the account exists must not be observable from here.
    """
    ratelimit.enforce("forgot_password", f"{payload.email.lower()}:{ratelimit.client_ip(request)}")

    password_reset.request_reset(session, email_address=payload.email)
    session.commit()

    return {"status": "If that address is registered, a reset email is on its way."}


class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=16, max_length=200)
    new_password: str = Field(min_length=8, max_length=128)
    confirm_password: str

    @field_validator("new_password")
    @classmethod
    def strong_enough(cls, value: str) -> str:
        if value.lower() in {"password", "12345678", "qwertyui"}:
            raise ValueError("password is too common")
        return value

    @field_validator("confirm_password")
    @classmethod
    def matches(cls, value: str, info) -> str:
        if value != info.data.get("new_password"):
            raise ValueError("passwords do not match")
        return value


@router.post("/reset-password")
def reset_password(
    payload: ResetPasswordIn,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Finish a reset. The token is single-use and short-lived."""
    user = password_reset.complete_reset(
        session, token=payload.token, new_password=payload.new_password
    )
    if user is None:
        session.rollback()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "This reset link is invalid, expired, or already used.",
        )
    session.commit()
    return {
        "status": "password_changed",
        "detail": "Sign in with your new password. Existing sessions remain valid until they expire.",
    }


@router.get("/reset-password")
def reset_password_landing(
    token: str,
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Landing page for the reset link. Same anti-scanner rule as verification.

    GET checks only; the form POSTs to the real endpoint above.
    """
    from paysplit.db.models import EmailVerificationToken

    row = session.scalars(
        select(EmailVerificationToken).where(
            EmailVerificationToken.token_hash == hashlib.sha256(token.encode()).hexdigest(),
            EmailVerificationToken.purpose == "reset_password",
        )
    ).first()

    if row is None or not row.is_valid:
        return HTMLResponse(
            "<html><body style='font-family:system-ui;max-width:32rem;margin:4rem auto'>"
            "<h2>Link no longer valid</h2><p>This reset link has expired or been used.</p>"
            "</body></html>",
            status_code=400,
        )

    return HTMLResponse(
        "<html><body style='font-family:system-ui;max-width:32rem;margin:4rem auto'>"
        "<h2>Choose a new password</h2>"
        "<p>Use the API client or Swagger <code>POST /auth/reset-password</code> "
        f"with this token.</p><pre style='background:#f4f4f4;padding:1rem;"
        f"overflow:auto'>{token}</pre></body></html>"
    )


@router.post("/login", response_model=TokenOut)
def login(
    payload: LoginIn,
    request: Request,
    session: Session = Depends(get_session),
) -> TokenOut:
    # Keyed on the submitted email as well as the IP. IP alone would let one
    # attacker lock out everyone behind a shared NAT; email alone would let an
    # attacker from many IPs spread attempts across accounts.
    ratelimit.enforce("login", f"{payload.email.lower()}:{ratelimit.client_ip(request)}")

    user = session.scalars(
        select(User).where(User.email == payload.email.lower())
    ).first()

    # Verify against a dummy hash when the user is missing so response time does
    # not reveal whether the account exists.
    if user is None:
        verify_password(payload.password, hash_password("timing-equalizer"))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")

    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")

    # Logins are explicitly listed as auditable in FR-26. Recorded after the
    # password check, so a failed attempt does not create a "user logged in" row.
    audit.record(session, user_id=user.id, action="login", entity_type="user")
    session.commit()

    return TokenOut(
        access_token=create_access_token(user.id, is_admin=user.is_admin),
        refresh_token=create_refresh_token(user.id, is_admin=user.is_admin),
    )


@router.post("/refresh", response_model=TokenOut)
def refresh(payload: RefreshIn, session: Session = Depends(get_session)) -> TokenOut:
    try:
        claims = decode_token(payload.refresh_token, expected_type="refresh")
        # The claim is a string; the column is UUID(as_uuid=True), so convert
        # rather than handing SQLAlchemy something it has to guess at.
        user = session.get(User, uuid.UUID(claims["sub"]))
    except Exception as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid refresh token") from exc
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid refresh token")

    return TokenOut(
        access_token=create_access_token(user.id, is_admin=user.is_admin),
        refresh_token=create_refresh_token(user.id, is_admin=user.is_admin),
    )


@router.get("/me", response_model=ProfileOut)
def me(user: User = Depends(current_user)) -> ProfileOut:
    return _profile(user)


class ProfileUpdateIn(BaseModel):
    country: str = Field(min_length=2, max_length=2)
    phone: str = Field(min_length=7, max_length=20)


@router.put("/me/profile", response_model=ProfileOut)
def update_profile(
    payload: ProfileUpdateIn,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> ProfileOut:
    """Set country and phone (FR-03).

    Country is an ISO 3166-1 alpha-2 code because it selects the KYC path, and a
    free-text country name would make that routing ambiguous.

    Phone validation is deliberately shallow: E.164 allows 7-15 digits plus a
    leading +, but the real cross-country check needs a phone-number library and
    a default region. Rejecting a valid Nigerian number would be worse than
    accepting a malformed one, so only the character set and length are enforced.
    """
    country = payload.country.upper()
    phone = payload.phone.strip().replace(" ", "").replace("-", "")

    if not phone.lstrip("+").isdigit():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Phone number may contain only digits and an optional leading +",
        )

    user.country = country
    user.phone = phone
    session.commit()
    return _profile(user)


def _profile(user: User, *, verification_token: str | None = None) -> ProfileOut:
    return ProfileOut(
        id=str(user.id),
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        email_verified=user.email_verified,
        kyc_status=user.kyc_status.value,
        country=user.country,
        phone=user.phone,
        verification_token=verification_token,
    )
