"""Derived diagnostics only. No reported count or ratio authorizes approval."""
from __future__ import annotations

from .evidence import verify_outcome
from .inventory import strict_json
from .journal import receipt_status


def _call_details(response, *, writer=False):
    # A guard failure may wrap a failed provider response. Never let an
    # outer record turn an uncertain write into a confirmed outcome.
    data, unknown = response, not response
    if writer:
        value = response.get("value") if type(response) is dict else None
        unknown = verify_outcome(value, operation="writer") != "complete"
    while isinstance(data, dict):
        unknown |= (data.get("outcome_unknown") is True or data.get("timed_out") is True
                    or data.get("error") in ("timeout", "outcome_unknown"))
        if "value" not in data and "evidence" not in data:
            return data, unknown
        data = data.get("value", data.get("evidence"))
    return {}, unknown


def metrics(run):
    log = run.records
    times = run.conn.execute("SELECT MIN(created),MAX(created) FROM log").fetchone()
    dispatches = [k.removesuffix("/intent") for k in log if k.endswith("/intent") and "/tests/" not in k]
    packets = [v for k, v in log.items() if "/packet/" in k]
    reused = sum(len(p["value"]["rows"]) for p in packets if p["reused"])
    total = sum(len(p["value"]["rows"]) for p in packets)
    calls = []
    for key in dispatches:
        response = log.get(key + "/response", {})
        data, unknown = _call_details(response, writer=key.rpartition("/")[0].split("/")[-1] == "writer")
        usage = cost = None
        try:
            envelope = strict_json(data.get("output", ""))
            if isinstance(envelope, dict) and "structured_output" in envelope:
                usage = envelope.get("usage")
                cost = envelope.get("total_cost_usd")
        except (TypeError, ValueError, RecursionError, OverflowError):
            usage = cost = None
        calls.append({"key": key, "duration_seconds": data.get("duration_seconds"),
                      "usage": usage, "cost_usd": cost, "error": response.get("error"),
                      "outcome_unknown": unknown})
    return {"canceled": run.canceled, "dispatch_intents": len(calls), "calls": calls, "reused": reused, "units": total,
            "reuse_fraction": reused / total if total else None,
            "first_record": times[0], "last_record": times[1], "elapsed_seconds": times[1] - times[0] if times[0] is not None else None}


def progress(run):
    """Show the most recent scope including missing evidence on a partial stop."""
    scope_keys = [k for k in run.records if k.endswith("/scope")]
    if not scope_keys:
        return {"status": "scope_unknown"}
    prefix = scope_keys[-1].removesuffix("scope")
    plan = run.records["start"]["plan"]
    scope = run.records[scope_keys[-1]]
    packets = [v for k, v in run.records.items() if k.startswith(prefix + "packet/")]
    from .batching import batch_key
    cells = {}
    for reviewer in plan["reviewers"]:
        for unit in plan["units"]:
            cells[reviewer, unit["id"]] = "missing"
        for p in packets:
            rows = p["value"]["rows"]
            if batch_key([r["unit"] for r in rows], reviewer) != p["origin"][2]:
                continue
            for row in rows:
                verdict = row["result"]["verdict"]
                status = "reused" if p["reused"] else "new"
                cells[reviewer, row["unit"]] = status if verdict == "approve" else verdict
    coverage = []
    for reviewer in plan["reviewers"]:
        for unit in plan["units"]:
            coverage.append({"reviewer": reviewer, "unit": unit["id"],
                             "status": cells[reviewer, unit["id"]],
                             **{k: unit[k] for k in ("paths", "requires", "requirements", "history")}})
    receipt = receipt_status(run)
    return {"scope": scope, "units": coverage, "reviewers": sorted(plan["reviewers"]),
            "tests": run.records.get(prefix + "tests/1/response"),
            "complete_inventory": prefix + "inventory" in run.records,
            "receipt_status": receipt, "final_receipt": receipt == "verified"}
