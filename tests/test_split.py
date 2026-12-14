"""Tests for the split engine.

These are deliberately pure: no DB, no network, no fixtures. Every branch of
the allocation rules in the PRD gets a case here.
"""

import pytest

from paysplit.engine.split import RuleError, run_split


NAIRA = 100  # kobo per naira


def fixed(name, naira, priority=1, **kw):
    return {"name": name, "method": "fixed", "value": naira * NAIRA,
            "priority": priority, **kw}


def pct(name, percent, priority=1, **kw):
    return {"name": name, "method": "percent", "value": percent,
            "priority": priority, **kw}


# ---------------------------------------------------------------- basics

def test_one_fixed_rule_is_paid():
    result = run_split(300_000 * NAIRA, [fixed("mother", 100_000)])

    assert result["allocations"] == {"mother": 10_000_000}
    assert result["remaining"] == 20_000_000
    assert result["status"] == "successful"


def test_empty_rules_leaves_everything():
    result = run_split(50_000 * NAIRA, [])

    assert result["allocations"] == {}
    assert result["remaining"] == 5_000_000
    assert result["status"] == "successful"


def test_zero_salary():
    result = run_split(0, [fixed("mother", 1_000)])

    assert result["allocations"] == {}
    assert result["remaining"] == 0
    assert result["status"] == "failed"


# ------------------------------------------------------- priority ordering

def test_priority_one_runs_first():
    rules = [
        fixed("late", 100_000, priority=5),
        fixed("early", 100_000, priority=1),
    ]
    result = run_split(150_000 * NAIRA, rules)

    # early takes 100k, late can't fit its 100k in the remaining 50k
    assert result["allocations"] == {"early": 10_000_000}
    assert [o["name"] for o in result["outcomes"]] == ["early", "late"]
    assert result["outcomes"][1]["status"] == "skipped"


def test_equal_priority_breaks_by_creation_order():
    rules = [
        fixed("first_created", 60_000, priority=1),
        fixed("second_created", 60_000, priority=1),
    ]
    result = run_split(100_000 * NAIRA, rules)

    assert result["allocations"] == {"first_created": 6_000_000}
    assert result["outcomes"][1]["name"] == "second_created"
    assert result["outcomes"][1]["status"] == "skipped"


# ---------------------------------------------------- insufficient funds

def test_two_rules_both_fit():
    rules = [
        fixed("big", 400_000, priority=1),
        fixed("small", 100_000, priority=2),
    ]
    result = run_split(600_000 * NAIRA, rules)
    # both fit: 400k + 100k = 500k from 600k
    assert result["status"] == "successful"
    assert result["remaining"] == 100_000 * NAIRA


def test_skip_does_not_partially_pay():
    rules = [fixed("big", 700_000)]
    result = run_split(600_000 * NAIRA, rules)

    assert result["allocations"] == {}
    assert result["remaining"] == 600_000 * NAIRA
    assert result["outcomes"][0]["requested"] == 70_000_000
    assert result["outcomes"][0]["allocated"] == 0
    assert result["outcomes"][0]["reason"] == "insufficient_funds"


def test_skip_then_smaller_rule_still_fits():
    rules = [
        fixed("big", 700_000, priority=1),
        fixed("small", 50_000, priority=2),
    ]
    result = run_split(600_000 * NAIRA, rules)

    assert result["allocations"] == {"small": 5_000_000}
    assert result["remaining"] == 550_000 * NAIRA
    assert result["status"] == "partially_completed"


def test_all_rules_skip_means_failed():
    rules = [fixed("a", 900_000), fixed("b", 800_000)]
    result = run_split(600_000 * NAIRA, rules)

    assert result["allocations"] == {}
    assert result["status"] == "failed"


# ------------------------------------------------------- percentages

def test_percentage_uses_original_salary():
    rules = [pct("tithe", 10)]
    result = run_split(600_000 * NAIRA, rules)

    assert result["allocations"] == {"tithe": 6_000_000}


def test_percentage_base_does_not_shrink():
    # 50% + 50% of the *original* salary, so the second must still ask 300k
    # and fit exactly in what's left.
    rules = [pct("a", 50, priority=1), pct("b", 50, priority=2)]
    result = run_split(600_000 * NAIRA, rules)

    assert result["allocations"] == {"a": 30_000_000, "b": 30_000_000}
    assert result["remaining"] == 0


def test_percentage_over_100_still_fund_checked():
    rules = [pct("a", 80, priority=1), pct("b", 80, priority=2)]
    result = run_split(600_000 * NAIRA, rules)

    assert result["allocations"] == {"a": 48_000_000}
    assert result["outcomes"][1]["status"] == "skipped"


def test_percentage_floors_fractional_kobo():
    # 33% of 30_000_001 = 9_900_000.33 -> 9_900_000
    result = run_split(30_000_001, [pct("a", 33)])

    assert result["allocations"] == {"a": 9_900_000}


def test_rounding_never_exceeds_salary():
    rules = [pct("a", 33), pct("b", 33), pct("c", 33)]
    salary = 30_000_001
    result = run_split(salary, rules)

    total = sum(result["allocations"].values())
    assert total <= salary
    assert result["remaining"] >= 0


def test_fractional_percentage_is_parsed_exactly():
    # 0.1% of 1_000_000 kobo = 1000 kobo exactly (float would drift)
    result = run_split(1_000_000, [pct("a", "0.1")])
    assert result["allocations"] == {"a": 1_000}


def test_percentage_accepts_string_values():
    result = run_split(600_000 * NAIRA, [pct("a", "12.5")])
    assert result["allocations"] == {"a": 7_500_000}


# ---------------------------------------------------------- validation

def test_duplicate_rule_names_rejected():
    with pytest.raises(RuleError):
        run_split(100_000 * NAIRA, [fixed("mother", 1_000),
                                    fixed("mother", 2_000)])


def test_unknown_method_rejected():
    with pytest.raises(RuleError):
        run_split(100_000 * NAIRA,
                  [{"name": "x", "method": "magic", "value": 5}])


def test_missing_name_rejected():
    with pytest.raises(RuleError):
        run_split(100_000 * NAIRA, [{"method": "fixed", "value": 5}])


def test_negative_fixed_value_rejected():
    with pytest.raises(RuleError):
        run_split(100_000 * NAIRA, [{"name": "x", "method": "fixed",
                                     "value": -1}])


def test_percentage_over_100_rejected():
    with pytest.raises(RuleError):
        run_split(100_000 * NAIRA, [pct("x", 101)])


def test_negative_salary_rejected():
    with pytest.raises(RuleError):
        run_split(-1, [fixed("x", 1)])


def test_float_salary_rejected():
    with pytest.raises(RuleError):
        run_split(100_000.0, [fixed("x", 1)])
