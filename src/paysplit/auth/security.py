"""Password hashing and tokens.

Passwords use bcrypt via passlib. Tokens are short-lived JWTs carrying only the
user id and a role, so a leaked token exposes no personal data.

Tokens are validated on every protected request; nothing about a user's
identity or permissions is taken from the client.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from jose import JWTError, jwt
from passlib.context import CryptContext

from paysplit.config import get_settings

_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(raw: str) -> str:
    return _pwd.hash(raw)


def verify_password(raw: str, hashed: str) -> bool:
    return _pwd.verify(raw, hashed)


def _encode(subject: str, *, role: str, ttl: timedelta, token_type: str) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": subject,
        "role": role,
        "typ": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def create_access_token(user_id: uuid.UUID, *, is_admin: bool = False) -> str:
    settings = get_settings()
    return _encode(
        str(user_id),
        role="admin" if is_admin else "user",
        ttl=timedelta(minutes=settings.access_token_ttl_minutes),
        token_type="access",
    )


def create_refresh_token(user_id: uuid.UUID, *, is_admin: bool = False) -> str:
    settings = get_settings()
    return _encode(
        str(user_id),
        role="admin" if is_admin else "user",
        ttl=timedelta(days=settings.refresh_token_ttl_days),
        token_type="refresh",
    )


def decode_token(token: str, *, expected_type: str = "access") -> dict[str, Any]:
    """Decode and validate. Raises JWTError on anything wrong.

    Checks the token type explicitly: a refresh token must not work as an
    access token, or its longer lifetime defeats the point of short access
    tokens.
    """
    settings = get_settings()
    payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    if payload.get("typ") != expected_type:
        raise JWTError("wrong token type")
    return payload
