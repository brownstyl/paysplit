"""SQLAlchemy models.

Two rules run through this whole file:

1. Money is BigInteger kobo. There is no Float or Numeric anywhere for money.
2. Nothing stores a balance. Balance is derived from ledger entries.

Ids are UUIDs so a client can safely be given one without leaking how many
users exist, and so idempotency keys can incorporate them.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from paysplit.db.session import Base


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------ enums


class KycStatus(str, enum.Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVERIFICATION_REQUIRED = "reverification_required"


class AllocationMethod(str, enum.Enum):
    FIXED = "fixed"
    PERCENT = "percent"


class RuleStatus(str, enum.Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"


class AccountKind(str, enum.Enum):
    # Where salary lands
    SALARY = "salary"
    # Internal goal wallets
    WALLET = "wallet"
    # Money in transit to a provider, kept so transfers are always balanced
    PROVIDER_CLEARING = "provider_clearing"
    # Where the platform holds the other side of incoming salary
    PLATFORM = "platform"
    # The counterparty for money that has left the platform entirely. Every
    # transfer out needs a second side or the movement cannot balance.
    EXTERNAL = "external"


class TransactionType(str, enum.Enum):
    SALARY_RECEIVED = "salary_received"
    WALLET_ALLOCATION = "wallet_allocation"
    BENEFICIARY_TRANSFER = "beneficiary_transfer"
    WALLET_TO_SALARY = "wallet_to_salary"
    FEE = "fee"
    REFUND = "refund"
    REVERSAL = "reversal"


class TransferStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    RETRYING = "retrying"


class SplitStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCESSFUL = "successful"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"


# ------------------------------------------------------------------ models


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)

    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    country: Mapped[str | None] = mapped_column(String(2))
    phone: Mapped[str | None] = mapped_column(String(32))

    kyc_status: Mapped[KycStatus] = mapped_column(
        Enum(KycStatus, name="kyc_status"), default=KycStatus.NOT_STARTED, nullable=False
    )
    kyc_provider: Mapped[str | None] = mapped_column(String(50))
    kyc_reference: Mapped[str | None] = mapped_column(String(200))

    # Day of month 1-31. Cosmetic only: never triggers a split.
    expected_salary_day: Mapped[int | None] = mapped_column(Integer)

    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    accounts: Mapped[list["Account"]] = relationship(back_populates="user")
    wallets: Mapped[list["Wallet"]] = relationship(back_populates="user")
    beneficiaries: Mapped[list["Beneficiary"]] = relationship(back_populates="user")


class Account(Base, TimestampMixin):
    """Anything that can hold a balance and appear on one side of a ledger entry."""

    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[AccountKind] = mapped_column(Enum(AccountKind, name="account_kind"), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    # Provider-side identity, for the dedicated virtual salary account.
    provider: Mapped[str | None] = mapped_column(String(50))
    provider_account_ref: Mapped[str | None] = mapped_column(String(200))
    account_number: Mapped[str | None] = mapped_column(String(32))
    account_name: Mapped[str | None] = mapped_column(String(200))
    bank_name: Mapped[str | None] = mapped_column(String(200))

    user: Mapped["User"] = relationship(back_populates="accounts")

    __table_args__ = (
        UniqueConstraint("provider", "provider_account_ref", name="uq_account_provider_ref"),
    )


class Wallet(Base, TimestampMixin):
    __tablename__ = "wallets"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Every wallet has a backing account so it can hold ledger entries.
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id"), nullable=False, unique=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    # Informational only: never locks funds, never affects a split.
    target_amount: Mapped[int | None] = mapped_column(BigInteger)
    description: Mapped[str | None] = mapped_column(Text)

    user: Mapped["User"] = relationship(back_populates="wallets")
    account: Mapped["Account"] = relationship()


class Beneficiary(Base, TimestampMixin):
    __tablename__ = "beneficiaries"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(200), nullable=False)
    bank_code: Mapped[str | None] = mapped_column(String(10))
    # Stored encrypted at rest; masked in every response.
    account_number: Mapped[str] = mapped_column(String(64), nullable=False)
    account_name: Mapped[str | None] = mapped_column(String(200))
    narration: Mapped[str | None] = mapped_column(String(200))

    user: Mapped["User"] = relationship(back_populates="beneficiaries")


class SplitRule(Base, TimestampMixin):
    __tablename__ = "split_rules"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)

    wallet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("wallets.id", ondelete="SET NULL"))
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="SET NULL")
    )

    method: Mapped[AllocationMethod] = mapped_column(
        Enum(AllocationMethod, name="allocation_method"), nullable=False
    )
    # Fixed: kobo. Percent: whole basis points would lose fraction; store the
    # decimal percentage as text so "12.5" survives exactly.
    value: Mapped[str] = mapped_column(String(20), nullable=False)

    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[RuleStatus] = mapped_column(
        Enum(RuleStatus, name="rule_status"), default=RuleStatus.DRAFT, nullable=False
    )

    __table_args__ = (
        # One rule per destination (PRD FR-14). Partial unique indexes because
        # a rule targets either a wallet or a beneficiary, never both.
        # text() rather than the mapped attribute: the attribute isn't
        # instrumented yet when __table_args__ is evaluated.
        Index(
            "uq_rule_per_wallet",
            "wallet_id",
            unique=True,
            postgresql_where=text("wallet_id IS NOT NULL"),
        ),
        Index(
            "uq_rule_per_beneficiary",
            "beneficiary_id",
            unique=True,
            postgresql_where=text("beneficiary_id IS NOT NULL"),
        ),
        Index("ix_rule_user_priority", "user_id", "priority"),
    )


class SalaryPayment(Base, TimestampMixin):
    """One confirmed incoming salary. Idempotent on the provider reference."""

    __tablename__ = "salary_payments"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"), nullable=False)

    # Unique provider reference. This is what stops a duplicate webhook from
    # creating a second salary or a second split.
    provider_reference: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)

    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    # "YYYY-MM" of the pay cycle. A LABEL ONLY - deposits are never rejected
    # for sharing a cycle. Duplicate protection is per payment, below.
    pay_cycle: Mapped[str] = mapped_column(String(7), nullable=False)

    confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class SplitExecution(Base, TimestampMixin):
    __tablename__ = "split_executions"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    salary_payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("salary_payments.id"), nullable=False, unique=True
    )

    trigger: Mapped[str] = mapped_column(String(20), nullable=False)  # automatic | manual
    # Copied from the salary payment so the partial unique index below can
    # enforce "one automatic split per user per cycle" without a join.
    pay_cycle: Mapped[str] = mapped_column(String(7), nullable=False)
    salary_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated_total: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    remaining: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    status: Mapped[SplitStatus] = mapped_column(
        Enum(SplitStatus, name="split_status"), default=SplitStatus.PENDING, nullable=False
    )

    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # At most one AUTOMATIC execution per user per cycle. Partial, so a
        # manual Run Now is never blocked by it. This is the concurrency guard:
        # two workers racing on the same cycle cannot both insert.
        Index(
            "uq_auto_split_user_cycle",
            "user_id",
            "pay_cycle",
            unique=True,
            postgresql_where=text("trigger = 'automatic'"),
        ),
    )


class SplitAllocation(Base, TimestampMixin):
    """Per-rule outcome. Immutable once the execution finishes."""

    __tablename__ = "split_allocations"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_executions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("split_rules.id", ondelete="SET NULL"))

    # Denormalised so history survives the rule being edited or deleted.
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False)
    destination_type: Mapped[str] = mapped_column(String(20), nullable=False)
    destination_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True))

    requested: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(50))


class LedgerEntry(Base):
    """The book of record.

    Append-only. There is no UPDATE and no DELETE path. A correction is a new
    reversing entry, which is why the audit trail is trustworthy.

    Every movement is two or more entries whose debits equal their credits.
    """

    __tablename__ = "ledger_entries"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id"), nullable=False, index=True
    )

    # Signed, in kobo. Positive debits the account, negative credits it, in the
    # convention used here: sum(entries) for an account IS its balance.
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    # Groups the entries belonging to one movement. Every entry in a movement
    # shares this, so they can be checked to sum to zero.
    movement_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False, index=True
    )
    transaction_type: Mapped[TransactionType] = mapped_column(
        Enum(TransactionType, name="transaction_type"), nullable=False
    )

    # Free-form link back to whatever caused this (salary payment, execution).
    reference: Mapped[str | None] = mapped_column(String(200), index=True)
    description: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class Transfer(Base, TimestampMixin):
    """An outgoing payment to a beneficiary, or a wallet-to-salary movement."""

    __tablename__ = "transfers"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("beneficiaries.id"))
    allocation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("split_allocations.id"))

    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    # Whether this transfer has already been booked into the ledger. Separates
    # "money left the salary account" from "provider confirmed it moved", which
    # is what lets a failed transfer be reversed without double-deducting.
    booked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default="false")

    # Derived from (salary reference, rule id), so a retry computes the same key
    # even if process state was lost. Unique here is the last line of defence.
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)

    status: Mapped[TransferStatus] = mapped_column(
        Enum(TransferStatus, name="transfer_status"), default=TransferStatus.PENDING, nullable=False
    )
    provider: Mapped[str | None] = mapped_column(String(50))
    provider_reference: Mapped[str | None] = mapped_column(String(200), index=True)
    failure_reason: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class WebhookEvent(Base):
    """Every inbound provider event, stored before it is acted on.

    The unique provider event id is what makes replays harmless.
    """

    __tablename__ = "webhook_events"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(200), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("provider", "provider_event_id", name="uq_webhook_provider_event"),
    )


class EmailVerificationToken(Base):
    """A one-time emailed token: verify an address, or reset a password.

    Only the SHA-256 hash of the token is stored. A database leak therefore
    yields no usable links - the same reasoning as storing passwords hashed,
    applied to a credential that is also short-lived.

    `used_at` rather than deleting the row: FR-01 requires that an invalid or
    expired token does not verify an account, and keeping the row lets us tell
    "already used" apart from "never existed" in the audit trail.

    One table for both purposes, discriminated by `purpose`. They have identical
    lifecycle and security properties, and two near-identical tables would drift.
    """

    __tablename__ = "email_verification_tokens"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # "verify_email" | "reset_password". A token issued for one purpose must
    # never be usable for the other, so every lookup filters on this.
    purpose: Mapped[str] = mapped_column(
        String(20), nullable=False, default="verify_email", server_default="verify_email"
    )
    # hex digest of the emailed token
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    @property
    def is_valid(self) -> bool:
        return self.used_at is None and self.expires_at > datetime.now(timezone.utc)


class Notification(Base):
    """An in-app notification (FR-24).

    Deliberately not tied to a foreign key on the action that caused it: a
    notification outlives the thing it described (a deleted rule, a transfer
    row), and cascade-deleting the user's history because they removed a wallet
    would be surprising.
    """

    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Stable event key, e.g. "split_completed". Preferences are matched on this.
    event: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class NotificationPreference(Base):
    """Per-event email opt-out.

    Absence of a row means "enabled", which keeps the table small and means a
    user who never touched settings still receives everything mandatory. Only
    an explicit opt-out is stored.
    """

    __tablename__ = "notification_preferences"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event: Mapped[str] = mapped_column(String(50), nullable=False)
    email_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "event", name="uq_notification_pref_user_event"),
    )


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[str | None] = mapped_column(String(100))
    # No PII in logs: store identifiers and outcomes, never account numbers.
    detail: Mapped[str | None] = mapped_column(Text)
    ip_address: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
