"""Wallets, beneficiaries and split rules.

The eligibility rule from FR-06 runs through all of it:

- creating and editing destinations and *draft* rules is allowed while unverified
- activating a rule or moving money is not

That split is why there are two guards: `require_verified_user` for
configuration, `require_kyc_approved` for anything that touches money.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_kyc_approved, require_verified_user
from paysplit.db.models import (
    Account,
    AccountKind,
    AllocationMethod,
    Beneficiary,
    RuleStatus,
    SplitRule,
    User,
    Wallet,
)
from paysplit.db.session import get_session
from paysplit.ledger.ledger import balance
from paysplit.services import audit

router = APIRouter(tags=["destinations"])

WALLET_CATEGORIES = {
    "savings", "emergency", "rent", "bills", "education", "travel", "investment", "other",
}
BENEFICIARY_CATEGORIES = {
    "family", "personal", "rent", "utilities", "education", "bills", "other",
}


# ---------------------------------------------------------------- schemas

class WalletIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: str
    target_amount: int | None = Field(default=None, gt=0)
    description: str | None = Field(default=None, max_length=500)


class WalletOut(BaseModel):
    id: str
    name: str
    category: str
    target_amount: int | None
    balance: int
    currency: str


class BeneficiaryIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: str
    bank_name: str = Field(min_length=1, max_length=200)
    bank_code: str = Field(min_length=1, max_length=10)
    account_number: str = Field(min_length=6, max_length=34)
    account_name: str | None = Field(default=None, max_length=200)
    narration: str | None = Field(default=None, max_length=200)


class BeneficiaryOut(BaseModel):
    id: str
    name: str
    category: str
    bank_name: str
    # Masked by default. The full number is only ever sent in a transfer
    # instruction, never in a read response.
    account_number_masked: str
    account_name: str | None


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    wallet_id: uuid.UUID | None = None
    beneficiary_id: uuid.UUID | None = None
    method: AllocationMethod
    # Fixed: kobo as a string. Percent: decimal string like "12.5".
    value: str = Field(min_length=1, max_length=20)
    priority: int = Field(ge=1, le=10)
    activate: bool = False


class RuleOut(BaseModel):
    id: str
    name: str
    method: str
    value: str
    priority: int
    status: str
    wallet_id: str | None
    beneficiary_id: str | None


# ---------------------------------------------------------------- helpers

def _mask(account_number: str) -> str:
    if len(account_number) <= 4:
        return "*" * len(account_number)
    return "*" * (len(account_number) - 4) + account_number[-4:]


def _wallet_out(session: Session, wallet: Wallet) -> WalletOut:
    return WalletOut(
        id=str(wallet.id),
        name=wallet.name,
        category=wallet.category,
        target_amount=wallet.target_amount,
        balance=balance(session, wallet.account_id),
        currency=wallet.account.currency,
    )


def _rule_out(rule: SplitRule) -> RuleOut:
    return RuleOut(
        id=str(rule.id),
        name=rule.name,
        method=rule.method.value,
        value=rule.value,
        priority=rule.priority,
        status=rule.status.value,
        wallet_id=str(rule.wallet_id) if rule.wallet_id else None,
        beneficiary_id=str(rule.beneficiary_id) if rule.beneficiary_id else None,
    )


# ---------------------------------------------------------------- wallets

@router.post("/wallets", response_model=WalletOut, status_code=status.HTTP_201_CREATED)
def create_wallet(
    payload: WalletIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> WalletOut:
    if payload.category not in WALLET_CATEGORIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown category")

    # A wallet needs a backing account so it can hold ledger entries.
    account = Account(user_id=user.id, kind=AccountKind.WALLET, currency="NGN")
    session.add(account)
    session.flush()

    wallet = Wallet(
        user_id=user.id,
        account_id=account.id,
        name=payload.name,
        category=payload.category,
        target_amount=payload.target_amount,
        description=payload.description,
    )
    session.add(wallet)
    session.commit()
    session.refresh(wallet)
    return _wallet_out(session, wallet)


@router.get("/wallets", response_model=list[WalletOut])
def list_wallets(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> list[WalletOut]:
    wallets = session.scalars(
        select(Wallet).where(Wallet.user_id == user.id).order_by(Wallet.created_at)
    )
    return [_wallet_out(session, w) for w in wallets]


@router.delete("/wallets/{wallet_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_wallet(
    wallet_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> None:
    wallet = session.get(Wallet, wallet_id)
    if wallet is None or wallet.user_id != user.id:
        # 404 rather than 403 for someone else's wallet: don't confirm it exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Wallet not found")

    # FR-09: a wallet with money or a live rule cannot be silently deleted.
    if balance(session, wallet.account_id) != 0:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Move the wallet balance to your salary account before deleting it",
        )
    has_rule = session.scalars(
        select(SplitRule.id).where(SplitRule.wallet_id == wallet.id)
    ).first()
    if has_rule is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Delete this wallet's split rule first"
        )

    session.delete(wallet)
    session.commit()


# ----------------------------------------------------------- beneficiaries

@router.post(
    "/beneficiaries", response_model=BeneficiaryOut, status_code=status.HTTP_201_CREATED
)
def create_beneficiary(
    payload: BeneficiaryIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> BeneficiaryOut:
    if payload.category not in BENEFICIARY_CATEGORIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown category")

    # TODO: account-name lookup via the payment provider before saving, per
    # FR-12. The port method doesn't exist yet because HePaid's lookup endpoint
    # hasn't been confirmed.

    beneficiary = Beneficiary(
        user_id=user.id,
        name=payload.name,
        category=payload.category,
        bank_name=payload.bank_name,
        bank_code=payload.bank_code,
        account_number=payload.account_number,
        account_name=payload.account_name,
        narration=payload.narration,
    )
    session.add(beneficiary)
    session.commit()
    session.refresh(beneficiary)

    return BeneficiaryOut(
        id=str(beneficiary.id),
        name=beneficiary.name,
        category=beneficiary.category,
        bank_name=beneficiary.bank_name,
        account_number_masked=_mask(beneficiary.account_number),
        account_name=beneficiary.account_name,
    )


@router.get("/beneficiaries", response_model=list[BeneficiaryOut])
def list_beneficiaries(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> list[BeneficiaryOut]:
    rows = session.scalars(
        select(Beneficiary).where(Beneficiary.user_id == user.id).order_by(Beneficiary.created_at)
    )
    return [
        BeneficiaryOut(
            id=str(b.id),
            name=b.name,
            category=b.category,
            bank_name=b.bank_name,
            account_number_masked=_mask(b.account_number),
            account_name=b.account_name,
        )
        for b in rows
    ]


class WalletDetailOut(WalletOut):
    # FR-10: progress is informational. It never locks funds or changes a split;
    # the percentage is a convenience for the UI.
    description: str | None
    target_progress_bps: int | None
    linked_rule_id: str | None


@router.get("/wallets/{wallet_id}", response_model=WalletDetailOut)
def wallet_detail(
    wallet_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> WalletDetailOut:
    wallet = session.get(Wallet, wallet_id)
    if wallet is None or wallet.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Wallet not found")

    current = balance(session, wallet.account_id)

    # Basis points rather than a float percentage: 5000 bps = 50.00%, and it
    # keeps every derived number an integer, like the rest of the money code.
    progress = None
    if wallet.target_amount:
        progress = min(10_000, (current * 10_000) // wallet.target_amount)

    rule = session.scalars(
        select(SplitRule).where(SplitRule.wallet_id == wallet.id)
    ).first()

    return WalletDetailOut(
        id=str(wallet.id),
        name=wallet.name,
        category=wallet.category,
        target_amount=wallet.target_amount,
        balance=current,
        currency=wallet.account.currency,
        description=wallet.description,
        target_progress_bps=progress,
        linked_rule_id=str(rule.id) if rule else None,
    )


class BeneficiaryDetailOut(BeneficiaryOut):
    narration: str | None
    created_at: str
    linked_rule_id: str | None


@router.get("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryDetailOut)
def beneficiary_detail(
    beneficiary_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> BeneficiaryDetailOut:
    benef = session.get(Beneficiary, beneficiary_id)
    if benef is None or benef.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Beneficiary not found")

    rule = session.scalars(
        select(SplitRule).where(SplitRule.beneficiary_id == benef.id)
    ).first()

    return BeneficiaryDetailOut(
        id=str(benef.id),
        name=benef.name,
        category=benef.category,
        bank_name=benef.bank_name,
        account_number_masked=_mask(benef.account_number),
        account_name=benef.account_name,
        narration=benef.narration,
        created_at=benef.created_at.isoformat(),
        linked_rule_id=str(rule.id) if rule else None,
    )


@router.put("/wallets/{wallet_id}", response_model=WalletOut)
def update_wallet(
    wallet_id: uuid.UUID,
    payload: WalletIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> WalletOut:
    """Edit a wallet (FR-09).

    Name, category and target are editable. The balance is not: it is derived
    from ledger entries, so there is nothing here to overwrite. Editing the
    target never locks or moves funds.
    """
    wallet = session.get(Wallet, wallet_id)
    if wallet is None or wallet.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Wallet not found")

    if payload.category not in WALLET_CATEGORIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown category")

    wallet.name = payload.name
    wallet.category = payload.category
    wallet.target_amount = payload.target_amount
    wallet.description = payload.description
    session.commit()
    session.refresh(wallet)
    return _wallet_out(session, wallet)


@router.put("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryOut)
def update_beneficiary(
    beneficiary_id: uuid.UUID,
    payload: BeneficiaryIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> BeneficiaryOut:
    """Edit a beneficiary (FR-12).

    Changing bank details is the consequential case: money could go somewhere
    new. The account name is therefore cleared unless the caller supplies a new
    one, so a stale name can't be displayed against a changed account.
    """
    benef = session.get(Beneficiary, beneficiary_id)
    if benef is None or benef.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Beneficiary not found")

    if payload.category not in BENEFICIARY_CATEGORIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown category")

    bank_changed = (
        payload.account_number != benef.account_number
        or payload.bank_code != benef.bank_code
    )

    benef.name = payload.name
    benef.category = payload.category
    benef.bank_name = payload.bank_name
    benef.bank_code = payload.bank_code
    benef.account_number = payload.account_number
    benef.narration = payload.narration
    if not bank_changed:
        benef.account_name = payload.account_name
    else:
        benef.account_name = payload.account_name or None

    # Bank details changing is explicitly the sensitive case in FR-12, so the
    # audit row says a change happened and never the numbers themselves.
    audit.record(
        session,
        user_id=user.id,
        action="beneficiary.updated",
        entity_type="beneficiary",
        entity_id=str(benef.id),
        detail="bank details changed" if bank_changed else "details updated",
    )
    session.commit()
    session.refresh(benef)

    return BeneficiaryOut(
        id=str(benef.id),
        name=benef.name,
        category=benef.category,
        bank_name=benef.bank_name,
        account_number_masked=_mask(benef.account_number),
        account_name=benef.account_name,
    )


@router.delete("/beneficiaries/{beneficiary_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_beneficiary(
    beneficiary_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> None:
    """Remove a beneficiary (FR-12).

    Refused while a split rule points at it, same as wallets - deleting from
    under a live rule would leave the rule unrunnable without saying why.
    """
    benef = session.get(Beneficiary, beneficiary_id)
    if benef is None or benef.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Beneficiary not found")

    has_rule = session.scalars(
        select(SplitRule.id).where(SplitRule.beneficiary_id == benef.id)
    ).first()
    if has_rule is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Delete this beneficiary's split rule first"
        )

    session.delete(benef)
    session.commit()


# ---------------------------------------------------------------- rules

@router.post("/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(
    payload: RuleIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> RuleOut:
    has_wallet = payload.wallet_id is not None
    has_beneficiary = payload.beneficiary_id is not None
    if has_wallet == has_beneficiary:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "A rule targets exactly one wallet or beneficiary",
        )

    # Ownership: never trust an id from the client without checking it belongs
    # to the caller.
    if has_wallet:
        wallet = session.get(Wallet, payload.wallet_id)
        if wallet is None or wallet.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Wallet not found")
        existing = session.scalars(
            select(SplitRule).where(SplitRule.wallet_id == wallet.id)
        ).first()
    else:
        benef = session.get(Beneficiary, payload.beneficiary_id)
        if benef is None or benef.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Beneficiary not found")
        existing = session.scalars(
            select(SplitRule).where(SplitRule.beneficiary_id == benef.id)
        ).first()

    if existing is not None:
        # FR-14: one rule per destination. Point the client at the existing one
        # so it can offer "reconfigure" instead of a dead end.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"This destination already has a rule ({existing.id}); reconfigure it instead",
        )

    status_value = RuleStatus.DRAFT
    if payload.activate:
        # Activating is the point where money starts moving, so it needs KYC
        # approved, not merely a verified email.
        if user.kyc_status.value != "approved":
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Complete identity verification before activating a rule",
            )
        status_value = RuleStatus.ACTIVE

    rule = SplitRule(
        user_id=user.id,
        name=payload.name,
        wallet_id=payload.wallet_id,
        beneficiary_id=payload.beneficiary_id,
        method=payload.method,
        value=payload.value,
        priority=payload.priority,
        status=status_value,
    )
    session.add(rule)
    audit.record(
        session,
        user_id=user.id,
        action="rule.created",
        entity_type="split_rule",
        entity_id=str(rule.id),
        detail=f"method: {payload.method.value}, priority: {payload.priority}",
    )
    session.commit()
    session.refresh(rule)
    return _rule_out(rule)


@router.get("/rules", response_model=list[RuleOut])
def list_rules(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> list[RuleOut]:
    rows = session.scalars(
        select(SplitRule)
        .where(SplitRule.user_id == user.id)
        .order_by(SplitRule.priority, SplitRule.created_at)
    )
    return [_rule_out(r) for r in rows]


class RuleUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    method: AllocationMethod | None = None
    value: str | None = Field(default=None, min_length=1, max_length=20)
    priority: int | None = Field(default=None, ge=1, le=10)


class RuleStatusIn(BaseModel):
    status: RuleStatus


@router.patch("/rules/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: uuid.UUID,
    payload: RuleUpdateIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> RuleOut:
    """Edit a rule's configuration (FR-17).

    `status` is deliberately absent: pausing and activating have their own
    endpoint because activation needs a KYC check, and a partial update is a bad
    place to hide a gate.
    """
    rule = session.get(SplitRule, rule_id)
    if rule is None or rule.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")

    if payload.name is not None:
        rule.name = payload.name
    if payload.method is not None:
        rule.method = payload.method
    if payload.value is not None:
        rule.value = payload.value
    if payload.priority is not None:
        rule.priority = payload.priority

    session.commit()
    session.refresh(rule)
    return _rule_out(rule)


@router.patch("/rules/{rule_id}/status", response_model=RuleOut)
def set_rule_status(
    rule_id: uuid.UUID,
    payload: RuleStatusIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> RuleOut:
    """Pause, resume or activate a rule (FR-17).

    Activation is where money starts moving, so it needs KYC approved - the same
    gate as creating an activated rule. Pausing needs nothing, because stopping
    a transfer is never the risky direction.
    """
    rule = session.get(SplitRule, rule_id)
    if rule is None or rule.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")

    if payload.status is RuleStatus.ACTIVE and user.kyc_status.value != "approved":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Complete identity verification before activating a rule",
        )

    rule.status = payload.status
    audit.record(
        session,
        user_id=user.id,
        action="rule.status_changed",
        entity_type="split_rule",
        entity_id=str(rule.id),
        detail=f"status: {payload.status.value}",
    )
    session.commit()
    session.refresh(rule)
    return _rule_out(rule)


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(
    rule_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> None:
    rule = session.get(SplitRule, rule_id)
    if rule is None or rule.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")
    # History is denormalised onto split_allocations, so deleting a rule loses
    # nothing that matters (FR-20).
    session.delete(rule)
    session.commit()
