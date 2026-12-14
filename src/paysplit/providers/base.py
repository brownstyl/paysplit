"""Provider ports.

Every third party sits behind one of these interfaces, so the core never
imports a vendor SDK (brief, Appendix B). Adding a second payments provider
means writing another adapter, not touching the engine, ledger or scheduler.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum


class TransferState(str, Enum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    RETRYING = "retrying"
    UNCERTAIN = "uncertain"


class VerificationState(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class VirtualAccount:
    account_number: str
    account_name: str
    bank_name: str
    provider_reference: str


@dataclass(frozen=True)
class TransferResult:
    provider_reference: str
    state: TransferState
    raw: dict


@dataclass(frozen=True)
class VerificationResult:
    state: VerificationState
    reference: str
    reason: str | None = None


class PaymentProvider(ABC):
    """Money in, money out, and the events that tell us what happened."""

    name: str

    @abstractmethod
    def create_virtual_account(self, *, user_ref: str, name: str, email: str) -> VirtualAccount:
        """Provision the dedicated salary collection account."""

    @abstractmethod
    def pay_in(self, *, account_ref: str, amount: int, reference: str) -> TransferResult:
        """Simulate an incoming salary in sandbox. Never used in production."""

    @abstractmethod
    def transfer(
        self,
        *,
        amount: int,
        account_number: str,
        bank_code: str,
        account_name: str,
        narration: str,
        idempotency_key: str,
    ) -> TransferResult:
        """Pay a beneficiary.

        `idempotency_key` is mandatory and derived by the caller from the
        instruction, so a retry cannot create a second payment.
        """

    @abstractmethod
    def verify_webhook(self, *, headers: dict[str, str], body: bytes) -> bool:
        """Constant-time signature check. Reject anything that fails."""

    @abstractmethod
    def parse_webhook(self, *, body: bytes) -> dict:
        """Normalise a provider event into: provider_event_id, type, reference, state."""


class VerificationProvider(ABC):
    """Identity verification and liveness."""

    name: str
    region: str

    @abstractmethod
    def start(self, *, user_ref: str, id_type: str, id_number: str) -> VerificationResult: ...

    @abstractmethod
    def status(self, *, reference: str) -> VerificationResult: ...

    @abstractmethod
    def verify_webhook(self, *, headers: dict[str, str], body: bytes) -> bool: ...

    @abstractmethod
    def parse_webhook(self, *, body: bytes) -> dict: ...
