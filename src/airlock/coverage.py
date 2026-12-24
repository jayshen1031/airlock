"""Reconcile exact reviewer obligations independently of dispatch order."""
from __future__ import annotations

import math

from airlock.inventory import digest, require
from airlock.models import ReviewResult, Verdict


def obligations(unit):
    return sorted(f"{key}/{item}" for key in ("paths", "history", "requirements", "requires")
                  for item in unit[key])


def disposition(value):
    require(type(value) is dict and "reasonable" in value, "incomplete planned result schema")
    return ReviewResult.from_dict(value)


def verify_coverage(scope, plan, receipts, test):
    require(digest(plan) == scope.identity["plan"], "plan drift")
    fields = {"command", "exit_code", "duration_seconds", "passed", "timed_out", "error",
              "stdout", "stderr", "output_truncated"}
    require(type(test) is dict and set(test) == fields, "incomplete test receipt")
    elapsed = test["duration_seconds"]
    require(type(elapsed) in (int, float) and elapsed >= 0
            and (type(elapsed) is int or math.isfinite(elapsed))
            and all(type(test[k]) is str for k in ("stdout", "stderr"))
            and test["command"] == list(scope.test.command)
            and test["output_truncated"] is False and test["passed"] is True
            and type(test["exit_code"]) is int and test["exit_code"] == 0
            and test["timed_out"] is False and test["error"] is None,
            "required test evidence is invalid or not passing")
    required = {(r, u["id"]): obligations(u) for r in plan["reviewers"] for u in plan["units"]}
    seen = {}
    failures = []
    for row in receipts:
        pair = row["reviewer"], row["unit"]
        require(pair in required and pair not in seen, "duplicate or extra disposition")
        require(row["candidate"] == scope.candidate and row["test"] == digest(test)
                and row["covered"] == required[pair], "stale or incomplete unit evidence")
        result = disposition(row["result"])
        require(result.verdict is Verdict.APPROVE, "unresolved unit")
        seen[pair] = row
    require(seen.keys() == required.keys(), "missing reviewer or unit")
    checked = {i for row in receipts for i in row["covered"]}
    for kind, names in [("paths", scope.identity["changes"]), ("requirements", plan["requirements"]),
                        ("history", plan["history"])]:
        if any(f"{kind}/{i}" not in checked for i in names):
            failures.append(kind)
    require(not failures, "missing coverage: " + repr(failures))
    return {"candidate": scope.candidate, "test": digest(test), "status": "checked",
            "required": sorted([r, k] for r, k in required), "checked": sorted(checked),
            "dispositions": [seen[pair] for pair in sorted(seen)]}
