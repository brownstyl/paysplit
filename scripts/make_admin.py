"""Create or promote an administrator.

    uv run python scripts/make_admin.py someone@example.com

Deliberately a script and not an endpoint. An HTTP route that can grant admin
is a single bug away from privilege escalation; a command that requires shell
access is not reachable from the internet at all.

An existing user is promoted in place, keeping their password and their
history - which matters here, because promoting a fresh row would create a
second identity for the same person.
"""

from __future__ import annotations

import sys

from sqlalchemy import select

from paysplit.auth.security import hash_password
from paysplit.db.models import Account, AccountKind, User
from paysplit.db.session import new_session


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: uv run python scripts/make_admin.py <email>")
        return 2

    email = sys.argv[1].lower().strip()

    with new_session() as session:
        user = session.scalars(select(User).where(User.email == email)).first()

        if user is None:
            # Creating without a password would leave an account nobody can log
            # into; generate one and print it once.
            import secrets

            temp_password = secrets.token_urlsafe(12)
            user = User(
                email=email,
                password_hash=hash_password(temp_password),
                first_name="PaySplit",
                last_name="Admin",
                email_verified=True,
                is_admin=True,
            )
            session.add(user)
            session.flush()
            session.add(Account(user_id=user.id, kind=AccountKind.PROVIDER_CLEARING))
            session.commit()
            print(f"created admin {email}")
            print(f"temporary password: {temp_password}")
            print("change it immediately via POST /auth/forgot-password")
            return 0

        if user.is_admin:
            print(f"{email} is already an admin")
            return 0

        user.is_admin = True
        # An admin who has not verified their email cannot receive actions
        # reliably; verification is cheap and this is a trusted operation.
        user.email_verified = True
        session.commit()
        print(f"promoted {email} to admin")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
