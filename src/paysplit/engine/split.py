"""The split engine.

Pure functions only. No database, no network, no side effects. Everything that
persists or pays out happens in the service layer above this module.

All money is integer kobo. Percentages are parsed exactly with Fraction so no
float ever touches an amount, then floored, which guarantees allocations can
never exceed the salary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Iterable

FIXED = "fixed"
PERCENT = "percent"


class RuleError(ValueError):
    """A rule is malformed and the split cannot be attempted."""


@dataclass(frozen=True, slots=True)
class Rule:
    name: str
    method: str
    value: int | str
    priority: int = 1
    destination_id: str | None = None
    # Position in the list as supplied. Used to break priority ties:
    # earlier-created rules execute first (PRD FR-15).
    order: int = field(default=0, compare=False)

    @classmethod
    def from_mapping(cls, raw: dict[str, Any], order: int) -> "Rule":
        name = raw.get("name")
        if not name or not isinstance(name, str):
            raise RuleError("rule is missing a name")

        method = raw.get("method", FIXED)
        if method not in (FIXED, PERCENT):
            raise RuleError(f"rule {name!r} has unknown method {method!r}")

        value = raw.get("value")
        if value is None:
            raise RuleError(f"rule {name!r} is missing a value")

        priority = raw.get("priority", 1)
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise RuleError(f"rule {name!r} has a non-integer priority")

        return cls(
            name=name,
            method=method,
            value=value,
            priority=priority,
            destination_id=raw.get("destination_id"),
            order=order,
        )

    @property
    def sort_key(self) -> tuple[int, int]:
        """Ascending priority, then creation order for ties."""
        return (self.priority, self.order)

    def requested_kobo(self, salary_kobo: int) -> int:
        """How much this rule asks for, before any funds check."""
        if self.method == FIXED:
            try:
                amount = int(self.value)
            except (TypeError, ValueError) as exc:
                raise RuleError(
                    f"rule {self.name!r} fixed value is not an integer"
                ) from exc
            if amount < 0:
                raise RuleError(f"rule {self.name!r} has a negative value")
            return amount

        # Percentage. Parse exactly, floor, never round up.
        try:
            pct = Fraction(str(self.value))
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            raise RuleError(
                f"rule {self.name!r} percentage is not a number"
            ) from exc
        if pct < 0:
            raise RuleError(f"rule {self.name!r} has a negative percentage")
        if pct > 100:
            raise RuleError(f"rule {self.name!r} is over 100%")

        # floor() on a Fraction is exact integer floor.
        return (salary_kobo * pct / 100).__floor__()


@dataclass(frozen=True, slots=True)
class Outcome:
    name: str
    destination_id: str | None
    requested: int
    allocated: int
    status: str  # "allocated" | "skipped"
    reason: str | None = None

    @property
    def available(self) -> int:
        return self.allocated


@dataclass(frozen=True, slots=True)
class SplitResult:
    salary: int
    allocations: dict[str, int]
    outcomes: tuple[Outcome, ...]
    remaining: int
    status: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "salary": self.salary,
            "allocations": dict(self.allocations),
            "outcomes": [
                {
                    "name": o.name,
                    "destination_id": o.destination_id,
                    "requested": o.requested,
                    "allocated": o.allocated,
                    "status": o.status,
                    "reason": o.reason,
                }
                for o in self.outcomes
            ],
            "remaining": self.remaining,
            "allocated_total": self.salary - self.remaining,
            "status": self.status,
        }


def _coerce_rules(rules: Iterable[Rule | dict[str, Any]]) -> list[Rule]:
    coerced: list[Rule] = []
    seen: set[str] = set()
    for index, raw in enumerate(rules):
        rule = raw if isinstance(raw, Rule) else Rule.from_mapping(raw, index)
        if rule.name in seen:
            # Two rules with the same name would silently overwrite each other
            # in the allocations map and lose money from the record.
            raise RuleError(f"duplicate rule name {rule.name!r}")
        seen.add(rule.name)
        coerced.append(rule)
    return coerced


def run_split(
    salary_kobo: int,
    rules: Iterable[Rule | dict[str, Any]],
) -> dict[str, Any]:
    """Allocate a salary across rules, in priority order.

    Rules are evaluated against the funds left after previous *successful*
    allocations. A rule whose full amount is not available is skipped, never
    partially paid, and evaluation continues (PRD FR-19).

    Percentage rules compute off the original salary, not the shrinking
    balance, but still face the funds check on their turn.
    """
    if not isinstance(salary_kobo, int) or isinstance(salary_kobo, bool):
        raise RuleError("salary must be an integer number of kobo")
    if salary_kobo < 0:
        raise RuleError("salary cannot be negative")

    ordered = sorted(_coerce_rules(rules), key=lambda r: r.sort_key)

    remaining = salary_kobo
    allocations: dict[str, int] = {}
    outcomes: list[Outcome] = []

    for rule in ordered:
        requested = rule.requested_kobo(salary_kobo)

        if requested <= remaining:
            remaining -= requested
            allocations[rule.name] = requested
            outcomes.append(
                Outcome(
                    name=rule.name,
                    destination_id=rule.destination_id,
                    requested=requested,
                    allocated=requested,
                    status="allocated",
                )
            )
        else:
            outcomes.append(
                Outcome(
                    name=rule.name,
                    destination_id=rule.destination_id,
                    requested=requested,
                    allocated=0,
                    status="skipped",
                    reason="insufficient_funds",
                )
            )

    if not outcomes:
        status = "successful"
    else:
        skips = sum(1 for o in outcomes if o.status == "skipped")
        if skips == 0:
            status = "successful"
        elif len(allocations) == 0:
            status = "failed"
        else:
            status = "partially_completed"

    return SplitResult(
        salary=salary_kobo,
        allocations=allocations,
        outcomes=tuple(outcomes),
        remaining=remaining,
        status=status,
    ).as_dict()
