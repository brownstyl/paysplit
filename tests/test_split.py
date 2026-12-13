from paysplit.engine.split import run_split

def test_one_fixed_rule_is_paid():
    salary_kobo = 30_000_000   # 300,000 naira x 100 kobo
    rules = [
        {"name": "mother", "method": "fixed", "value": 10_000_000, "priority": 1},
    ]

    result = run_split(salary_kobo, rules)
    

    assert result["allocations"]["mother"] == 10_000_000
    assert result["remaining"] == 20000000