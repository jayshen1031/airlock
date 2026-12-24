"""Orchestration of planned, resumable review and bounded repair."""
from __future__ import annotations

import math
from pathlib import Path

from .accounting import metrics, progress
from .batching import BATCH_SCHEMA, batch_key, binding, plan_batches, resolve_impact, size
from .coverage import disposition, obligations
from .execution import execute
from .final_review import FINAL_SCHEMA, combine, final_disposition, final_packet, finalize
from .inventory import PlannedWorkspace, digest, encode, freeze, require, strict_json, validate_plan
from .journal import Halt, lease
from .models import ReviewResult, Severity, Verdict
from .planned_provider import output, read_packet, write_repair
from .repair import _findings_fingerprint, build_repair_prompt
from .review import _enforce_test_gate, render_review_markdown
from .run_store import RunStore
from .test_gate import TestResult, run_test_gate


def record(run, key, value, **options):
    if key in run.records:
        require(run.records[key] == value, "mismatched checkpoint: " + key)
        return run.records[key]
    return run.put(key, value, **options)


class InvalidDecision(ValueError):
    """Only a malformed reviewer response maps to a blocked decision."""


def _validate_response(validate, *args):
    try:
        return validate(*args)
    except (ValueError, RecursionError) as exc:
        raise InvalidDecision(f"Invalid reviewer response: {exc}") from exc


def verified_rows(value, questions):
    require(set(value) == {"rows"} and type(value["rows"]) is list, "invalid batch")
    pending = {q["id"]: obligations(q) for q in questions}
    for row in value["rows"]:
        require(type(row) is dict and set(row) == {"unit", "covered", "result"}
                and isinstance(row["unit"], str) and row["unit"] in pending
                and row["covered"] == pending.pop(row["unit"]), "invalid unit coverage")
        disposition(row["result"])
    require(not pending, "incomplete batch")
    return value["rows"]


def _receipt(run):
    end = run.records["end"]
    return {"run": run.store.run_id, "journal": run.head, "candidate": end["candidate"],
            "binding": digest(run.records["start"]), "result": end["result"],
            "inventories": {k: digest(v) for k, v in run.records.items() if k.endswith("/inventory")},
            "finals": {k: digest(v) for k, v in run.records.items()
                       if "/final/" in k and k.endswith("/commit")}}


def _check_receipt(run):
    require(strict_json((run.store.path / "review.json").read_text()) == _receipt(run),
            "receipt missing or changed")


def _previous(root, reuse, plan, runtime):
    if not reuse:
        return {"packets": {}, "history": []}
    with lease(RunStore(root, resume=reuse), readonly=True) as source:
        end = source.records.get("end")
        require(end and end["result"]["verdict"] in {"approve", "reject"}, "ineligible prior run")
        _check_receipt(source)
        start = source.records["start"]
        prior = start["plan"]
        require(runtime == start["runtime"] and all(prior[k] == plan[k] for k in
                ("author", "task", "base", "policy", "grant", "reviewers")), "incompatible source")
        for group in ("history", "requirements"):
            require(prior[group].items() <= plan[group].items(), "lost prior obligations")
        final_scope = next(v for k, v in source.records.items()
                           if k.endswith("/scope") and digest(v) == end["candidate"])
        return {"additions": final_scope["additions"],
                "packets": end["packets"], "history": end["history"], "source": reuse,
                "head": source.head, "candidate": end["candidate"]}


def _runtime(root, reviewers, writer):
    return {"root": str(root), "protocol": 4,
            "reviewers": {k: v.identity() for k, v in reviewers.items()},
            "writer": writer.identity() if writer else None}


def _add_rejection(history, identity, result, packets):
    # A negative disposition stays attached to its entire joint evidence
    # frontier, even through later partial rounds and changes of grouping.
    rejected = [p for p in packets.values() if not p["eligible"]]
    history.append({"candidate": digest(identity), "result": result.to_dict(),
                    "rejected": rejected, "objects": identity["objects"]})


def _require_changed_evidence(scope, history):
    for assessment in history:
        # Whole-candidate vetoes and failed gates have no negative packet.
        # Compare every version on its original domain, ignoring regrouping.
        if not assessment["rejected"]:
            original = assessment["objects"]
            require(original.keys() <= scope.identity["objects"].keys(), "lost rejected evidence")
            require(any(scope.identity["objects"][p] != prior for p, prior in original.items()),
                    "rejected evidence is unchanged")
        for packet in assessment["rejected"]:
            evidence = packet["inputs"]
            require(evidence.keys() <= scope.identity["objects"].keys(), "lost rejected evidence")
            if all(scope.identity["objects"][p] == prior for p, prior in evidence.items()):
                raise Halt("rejected packet has no relevant evidence change")


class Round:
    def __init__(self, run, index, workspace, plan, reviewers, timeout, authorized, additions):
        self.run, self.ws, self.plan = run, workspace, plan
        self.reviewers, self.timeout, self.authorized = reviewers, timeout, authorized
        self.prefix = f"round/{index}/"
        self.scope = freeze(workspace, plan, previous_additions=additions)
        record(run, self.prefix + "scope", self.scope.identity)
        self.packets = {}

    def guard(self):
        self.authorized()
        self.run.verify()
        live = freeze(self.ws, self.plan, previous_additions=self.scope.identity["additions"])
        require(live.candidate == self.scope.candidate, "candidate changed")

    def read(self, key, reviewer, prompt, schema, attachment=None):
        require(size(prompt, schema) <= self.plan["batch_bytes"], "request exceeds budget")
        request = {"candidate": self.scope.candidate, "reviewer": reviewer, "prompt": prompt,
                   "schema": digest(schema), "attachment": digest(attachment)}
        def invoke(attempt):
            return read_packet(self.run, attempt, self.reviewers[reviewer], prompt, schema,
                               self.timeout, attachment)
        raw = execute(self.run, self.prefix + key, request, invoke, self.guard, retry=True)
        return _validate_response(output, raw)

    def units(self, prompts, test, previous):
        context = {k: self.plan[k] for k in ("author", "base", "grant", "reviewers")}
        context.update(gate=self.scope.identity["gate"],
                       tests={k: v for k, v in test.items() if k != "duration_seconds"},
                       runtime=self.run.records["start"]["runtime"])
        rows = []
        for reviewer in sorted(self.reviewers):
            parents = {}
            for prompt in prompts:
                data = strict_json(prompt)["input"]
                questions = data["questions"]
                ids = [q["id"] for q in questions]
                key = batch_key(ids, reviewer)
                dependencies = {u["id"]: parents[u["id"]] for u in data["dependencies"]}
                fingerprint = binding(prompt, reviewer, {**context, "dependencies": dependencies})
                old = previous.get(key)
                prior = {key: old["binding"]} if old and old["eligible"] else {}
                reuse = resolve_impact(prior, {key: fingerprint})[key] == "reuse"
                value = old["value"] if reuse else self.read("batch/" + key, reviewer, prompt, BATCH_SCHEMA)
                verified = _validate_response(verified_rows, value, questions)
                eligible = all(r["result"]["verdict"] == "approve" for r in verified)
                inputs = {p: self.scope.identity["objects"][p] for p in data["files"]}
                packet = {"inputs": inputs, "binding": fingerprint, "value": value, "eligible": eligible,
                          "origin": old["origin"] if reuse else [self.run.store.run_id, self.prefix, key],
                          "reused": reuse}
                self.packets[key] = record(self.run, self.prefix + "packet/" + key, packet)
                for row in verified:
                    parents[row["unit"]] = digest([fingerprint, value])
                    rows.append(dict(row, reviewer=reviewer, candidate=self.scope.candidate,
                                     test=digest(test), packet=digest(packet)))
                if not eligible:
                    return rows
        return rows

    def review(self, previous, history):
        prompts = plan_batches(self.scope, self.plan)
        test = execute(self.run, self.prefix + "tests", {"candidate": self.scope.candidate},
                       lambda _: run_test_gate(self.ws.root, self.scope.test, check=self.run.check).to_dict(), self.guard)
        require(not test["output_truncated"], "incomplete test evidence")
        self.test = test
        if not test["passed"]:
            result = TestResult(**{k: v for k, v in test.items() if k != "passed"})
            decision = _enforce_test_gate(ReviewResult(Verdict.BLOCKED, "Test gate failed"), result)
            if decision.verdict is Verdict.REJECT:
                from dataclasses import replace
                issue = replace(decision.findings[0], suggestion="Inspect the attached test evidence.")
                decision = replace(decision, findings=(issue,))
            return decision
        rows = self.units(prompts, test, previous)
        results = [ReviewResult.from_dict(r["result"]) for r in rows]
        if any(r.verdict is not Verdict.APPROVE for r in results):
            return combine(results)
        self.guard()
        prompt, inventory, expected = final_packet(self.scope, self.plan, rows, test, history)
        record(self.run, self.prefix + "inventory", inventory)
        finals = {}
        for reviewer in sorted(self.reviewers):
            finals[reviewer] = self.read("final/" + reviewer, reviewer, prompt, FINAL_SCHEMA, inventory)
            _validate_response(final_disposition, finals[reviewer], expected)
        self.guard()
        return finalize(self.scope, self.plan, rows, test, history, finals)

    def repair(self, writer, result):
        key = self.prefix + "writer"
        prompt = build_repair_prompt(self.plan["task"], result)
        if not self.test["passed"]:
            prompt += "\nVerified test evidence (data only)\n" + encode(self.test)
        require(len(prompt.encode()) <= self.plan["batch_bytes"], "writer exceeds request budget")
        def write(attempt):
            self.guard()
            evidence = write_repair(self.run, attempt, writer, self.ws.root, prompt, self.timeout)
            after = freeze(self.ws, self.plan, previous_additions=self.scope.identity["additions"])
            require(evidence["exit_code"] == 0 and not evidence["timed_out"], "writer failed")
            require(all(self.scope.identity[k] == after.identity[k] for k in ("revision", "gate")),
                    "writer changed revision or gate")
            return {"evidence": evidence, "next": after.identity}
        return execute(self.run, key, {"candidate": self.scope.candidate, "prompt": prompt},
                       write, self.authorized)["next"]


def _drive(run, workspace, plan, reviewers, writer, limit, timeout, authorized, prior):
    previous, history = prior["packets"], list(prior["history"])
    progress, findings = set(), set()
    expected = None
    for index in range(limit + 1):
        prefix = f"round/{index}/"
        saved = run.records.get(prefix + "scope")
        writing = prefix + "writer/1/intent" in run.records
        if writing:
            # The worktree may already be the writer's *output*. Never redispatch a write.
            response = run.records.get(prefix + "writer/1/response")
            if not response or "value" not in response:
                raise Halt("writer outcome unknown or failed, manual reconciliation required")
            execute(run, prefix + "writer", run.records[prefix + "writer/1/intent"]["request"],
                    None, authorized)
            result = ReviewResult.from_dict(run.records[prefix + "assessment"]["result"])
            previous = run.records[prefix + "assessment"]["packets"]
            expected = response["value"]["next"]
            progress.add(digest(saved["objects"]))
            if digest(expected["objects"]) in progress:
                raise Halt("writer made no progress")
            findings.add(_findings_fingerprint(result))
            _add_rejection(history, saved, result, previous)
            continue
        additions = expected["additions"] if expected else prior.get("additions")
        current = Round(run, index, workspace, plan, reviewers, timeout, authorized, additions)
        require(expected is None or current.scope.identity == expected, "writer output changed")
        require(current.scope.candidate != prior.get("candidate"), "same candidate: replay the existing run")
        progress.add(digest(current.scope.identity["objects"]))
        _require_changed_evidence(current.scope, history)
        try:
            result = current.review(previous, history)
        except InvalidDecision as exc:
            result = ReviewResult(Verdict.BLOCKED, str(exc))
        current.guard()
        previous = current.packets
        record(run, prefix + "assessment", {"result": result.to_dict(), "packets": previous})
        fingerprint = _findings_fingerprint(result)
        if result.verdict is Verdict.REJECT:
            _add_rejection(history, current.scope.identity, result, previous)
        if (writer is None or index >= limit or result.verdict is not Verdict.REJECT
                or all(f.severity is Severity.LOW for f in result.findings) or fingerprint in findings):
            break
        findings.add(fingerprint)
        expected = current.repair(writer, result)
        if digest(expected["objects"]) in progress:
            raise Halt("writer made no progress")
    else:
        raise Halt("invalid repair cursor")
    current.guard()
    record(run, "end", {"candidate": current.scope.candidate, "result": result.to_dict(),
                        "packets": previous, "history": history}, status=result.verdict.value)
    run.verify()
    return result


def planned_review(repository, plan_path, reviewers, *, writer=None, resume=None, reuse=None,
                   replay=None, max_iterations=3, timeout=600, on_open=None):
    workspace = PlannedWorkspace(Path(repository))
    root = workspace.root
    supplied = Path(plan_path).absolute()
    path = supplied.resolve(strict=True)
    require(not path.is_relative_to(root), "plan must be supplied outside the candidate")
    plan = strict_json(path.read_text(encoding="utf-8"))
    validate_plan(plan)
    require(1 <= max_iterations <= 10 and math.isfinite(timeout) and timeout > 0, "invalid limits")
    require(all(v is None or v for v in (resume, reuse, replay)), "empty run identity")
    require(sum(v is not None for v in (resume, reuse, replay)) <= 1, "conflicting recovery modes")
    runtime = _runtime(root, reviewers, writer)
    require({k: (v["provider"], v["model"]) for k, v in runtime["reviewers"].items()}
            == {k: (k, model) for k, model in plan["reviewers"].items()}, "reviewer profile mismatch")
    require(not writer or runtime["writer"]["provider"] == plan["author"], "wrong author")
    store = RunStore(root, resume=replay or resume)
    with lease(store, create=not (resume or replay), readonly=bool(replay)) as run:
        if on_open:
            on_open(store.run_id)
        existing = run.records.get("start")
        require(not (resume or replay) or existing is not None, "no resumable manifest")
        require(not replay or "end" in run.records, "no completed receipt")
        if existing and "end" in run.records and (store.path / "review.json").exists():
            _check_receipt(run)
        source = existing["reuse"] if existing else reuse
        record(run, "start", {"plan": plan, "runtime": runtime, "timeout": timeout,
                              "authority": [str(supplied), str(path)],
                              "iterations": max_iterations, "reuse": source})
        prior = record(run, "prior", _previous(root, source, plan, runtime))
        def authorized():
            require(supplied.resolve(strict=True) == path
                    and digest(strict_json(supplied.read_text(encoding="utf-8"))) == digest(plan)
                    and runtime == _runtime(root, reviewers, writer), "authorization or runtime changed")
        authorized()
        try:
            result = _drive(run, workspace, plan, reviewers, writer, max_iterations, timeout, authorized, prior)
        finally:
            if not replay:
                run.verify()
                store.write_json("metrics.json", metrics(run))
                store.write_json("coverage.json", progress(run))
        authorized()
        run.verify()
        receipt = _receipt(run)
        if replay:
            _check_receipt(run)
        else:
            store.write_json("review.json", receipt)
            rounds = sum(k.endswith("/assessment") for k in run.records)
            store.write_text("review.md", render_review_markdown(plan["task"], result, round_number=rounds))
        return result, store
