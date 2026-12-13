def run_split(salary_kobo, rules):

    allocations ={}
    remaining = salary_kobo

    for rule in rules:
        amount = rule["value"]

        allocations[rule["name"]] = amount

        remaining = remaining - amount

    return {"allocations": allocations, "remaining": remaining}