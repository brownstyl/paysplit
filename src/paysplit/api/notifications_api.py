"""Notification feed and preferences (FR-24).

The feed is in-app; preferences decide whether each event also sends email.
Every query is scoped to the caller - a notification id belonging to somebody
else is a 404, not a read-receipt.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.auth.deps import current_user
from paysplit.db.models import Notification, NotificationPreference, User
from paysplit.db.session import get_session
from paysplit.services import audit
from paysplit.services.notifications import ALL_EVENTS

router = APIRouter(tags=["notifications"])


class NotificationOut(BaseModel):
    id: str
    event: str
    title: str
    body: str
    read: bool
    created_at: str


class NotificationPage(BaseModel):
    items: list[NotificationOut]
    unread: int
    limit: int
    offset: int


class PreferenceOut(BaseModel):
    event: str
    email_enabled: bool


class PreferenceIn(BaseModel):
    event: str
    email_enabled: bool


@router.get("/notifications", response_model=NotificationPage)
def list_notifications(
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    unread_only: bool = Query(False),
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> NotificationPage:
    base = select(Notification).where(Notification.user_id == user.id)
    if unread_only:
        base = base.where(Notification.read_at.is_(None))

    rows = session.scalars(
        base.order_by(Notification.created_at.desc()).limit(limit).offset(offset)
    ).all()

    unread = session.scalar(
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user.id, Notification.read_at.is_(None))
    ) or 0

    return NotificationPage(
        items=[
            NotificationOut(
                id=str(n.id),
                event=n.event,
                title=n.title,
                body=n.body,
                read=n.read_at is not None,
                created_at=n.created_at.isoformat(),
            )
            for n in rows
        ],
        unread=int(unread),
        limit=limit,
        offset=offset,
    )


@router.post("/notifications/read-all")
def mark_all_read(
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> dict[str, int]:
    rows = session.scalars(
        select(Notification).where(
            Notification.user_id == user.id, Notification.read_at.is_(None)
        )
    ).all()
    now = datetime.now(timezone.utc)
    for row in rows:
        row.read_at = now
    session.commit()
    return {"marked": len(rows)}


@router.post("/notifications/{notification_id}/read")
def mark_read(
    notification_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> dict[str, str]:
    note = session.get(Notification, notification_id)
    if note is None or note.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found")

    if note.read_at is None:
        note.read_at = datetime.now(timezone.utc)
        session.commit()
    return {"status": "read"}


# ------------------------------------------------------------ preferences

@router.get("/me/notification-preferences", response_model=list[PreferenceOut])
def get_preferences(
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> list[PreferenceOut]:
    """Every known event, with the stored preference applied.

    Events with no row default to enabled, so the response always describes all
    events rather than only the ones the user has touched.
    """
    stored = {
        p.event: p.email_enabled
        for p in session.scalars(
            select(NotificationPreference).where(
                NotificationPreference.user_id == user.id
            )
        )
    }
    return [
        PreferenceOut(event=event, email_enabled=stored.get(event, True))
        for event in ALL_EVENTS
    ]


@router.put("/me/notification-preferences", response_model=PreferenceOut)
def set_preference(
    payload: PreferenceIn,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> PreferenceOut:
    """Opt in or out of email for one event.

    Only email is optional. The in-app notification is always recorded - a feed
    entry costs nothing and a user who opted out of email still deserves to see
    what happened.
    """
    if payload.event not in ALL_EVENTS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Unknown event. One of: {', '.join(ALL_EVENTS)}",
        )

    pref = session.scalars(
        select(NotificationPreference).where(
            NotificationPreference.user_id == user.id,
            NotificationPreference.event == payload.event,
        )
    ).first()

    if pref is None:
        session.add(
            NotificationPreference(
                user_id=user.id,
                event=payload.event,
                email_enabled=payload.email_enabled,
            )
        )
    else:
        pref.email_enabled = payload.email_enabled

    audit.record(
        session,
        user_id=user.id,
        action="notification.preference_changed",
        entity_type="user",
        entity_id=str(user.id),
        detail=f"event: {payload.event}, email: {payload.email_enabled}",
    )
    session.commit()

    return PreferenceOut(event=payload.event, email_enabled=payload.email_enabled)
