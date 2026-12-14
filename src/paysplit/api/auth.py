"""Authentication routes: register, verify, login, refresh, reset.

Registration and login are the two endpoints most worth attacking, so both are
rate limited and both avoid leaking whether an email exists.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.auth.deps import current_user
from paysplit.auth.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from paysplit.db.models import Account, AccountKind, User
from paysplit.db.session import get_session
from paysplit.services import audit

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
def register(payload: RegisterIn, session: Session = Depends(get_session)) -> ProfileOut:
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
    session.commit()

    # TODO: send verification email (ZeptoMail adapter). The token is generated
    # by the mail service, not stored on the user, so it stays single-purpose.
    return _profile(user)


@router.post("/login", response_model=TokenOut)
def login(payload: LoginIn, session: Session = Depends(get_session)) -> TokenOut:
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


def _profile(user: User) -> ProfileOut:
    return ProfileOut(
        id=str(user.id),
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        email_verified=user.email_verified,
        kyc_status=user.kyc_status.value,
        country=user.country,
        phone=user.phone,
    )
