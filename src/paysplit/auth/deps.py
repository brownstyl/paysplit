"""Auth dependencies: resolving the current user and enforcing eligibility.

The eligibility gate lives here rather than in each route, so a new endpoint
gets the check by depending on the right guard instead of remembering to copy
a block of code.
"""

from __future__ import annotations

import uuid

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from sqlalchemy.orm import Session

from paysplit.auth.security import decode_token
from paysplit.db.models import KycStatus, User
from paysplit.db.session import get_session

_bearer = HTTPBearer(auto_error=False)


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: Session = Depends(get_session),
) -> User:
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    try:
        payload = decode_token(credentials.credentials)
        user_id = uuid.UUID(payload["sub"])
    except (JWTError, KeyError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Invalid or expired token"
        ) from exc

    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User no longer exists")
    return user


def require_verified_user(user: User = Depends(current_user)) -> User:
    """Email verification is the minimum for any account action."""
    if not user.email_verified:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Verify your email address first"
        )
    return user


def require_kyc_approved(user: User = Depends(current_user)) -> User:
    """The gate on money movement.

    Configuration (wallets, beneficiaries, draft rules) is allowed while
    unverified; execution is not. FR-06 is explicit that the backend enforces
    this so a direct API call cannot bypass the UI.
    """
    if not user.email_verified:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Verify your email address first")
    if user.kyc_status is not KycStatus.APPROVED:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Complete identity verification before moving money",
        )
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        # 404 rather than 403: an ordinary user should not learn that an admin
        # surface exists at this path.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return user
