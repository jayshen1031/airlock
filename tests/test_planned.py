import json

import pytest

from airlock.inventory import encode, strict_json
from airlock.journal import Halt, Journal
from airlock.models import AgentMode, Verdict
from airlock.planned import planned_review
from test_inventory import example


def result(verdict="approve", severity="high"):
    return {"verdict": verdict, "summary": "checked both contracts", "reasonable": [],
            "findings": [] if verdict != "reject" else [
                dict(issue="contract mismatch", severity=severity, file="read", line=1, suggestion="align")]}


class Synthetic:
    def __init__(self, name="fake", model="model-A"):
        self.name, self.model = name, model
        self.calls = []
        self.final = result()
        self.hook = None
        self.inventories = []

    def identity(self):
        return {"provider": self.name, "model": self.model}

    def invoke(self, run, key, request):
        if request.mode == AgentMode.WRITE:
            self.calls.append("writer")
            (request.cwd / "read").write_text("repaired")
            value = {}
        else:
            data = strict_json(request.prompt)
            if "input" in data:
                questions = data["input"]["questions"]
                self.calls.append("+".join(q["id"] for q in questions))
                value = {"rows": [dict(unit=q["id"], covered=q["covered"], result=result())
                                  for q in questions]}
            else:
                self.calls.append("final")
                self.inventories.append(strict_json((request.cwd / "inventory.json").read_text()))
                value = {k: v for k, v in data.items() if k != "instruction"}
                value["result"] = self.final
        if self.hook:
            self.hook(value)
        return {"exit_code": 0, "timed_out": False, "output": encode(value), "duration_seconds": 0.01}


@pytest.fixture
def case(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    plan = example(root)
    path = tmp_path / "plan.json"
    path.write_text(encode(plan))
    fake = Synthetic()
    def review(**kwargs):
        return planned_review(root, path, {"fake": fake}, **kwargs)
    return root, path, fake, review


def test_whole_incremental_replay_and_final_conflict(case):
    root, path, provider, review = case
    verdict, store = review()
    assert verdict.verdict == Verdict.APPROVE
    assert len(provider.calls) == 4
    logs = store.path / "journal.sqlite3"
    before = logs.read_bytes()
    assert review(replay=store.run_id)[0] == verdict
    assert before == logs.read_bytes() and len(provider.calls) == 4
    (root / "other").write_text("only other")
    with pytest.raises(ValueError):
        review(replay=store.run_id)
    provider.calls.clear()
    _, second = review(reuse=store.run_id)
    assert provider.calls == ["other", "final"]
    provider.calls.clear()
    (root / "shared").write_text("new dependency")
    provider.final = result("reject", "low")
    rejected, third = review(reuse=second.run_id)
    assert rejected.verdict == Verdict.REJECT
    assert provider.calls == ["shared", "read", "final"]
    provider.calls.clear()
    with pytest.raises(ValueError, match="same candidate"):
        review(reuse=third.run_id)
    assert not provider.calls
    (root / "read").write_text("aligned")
    provider.final = result()
    assert review(reuse=third.run_id)[0].verdict == Verdict.APPROVE
    assert provider.inventories[-1]["prior_reviews"][0]["result"]["findings"]


def test_only_confirmed_responses_resume(case, monkeypatch):
    root, _, provider, review = case
    original = Journal.put
    def crash(self, name, value, **options):
        saved = original(self, name, value, **options)
        if "/batch/" in name and name.endswith("/response"):
            raise KeyboardInterrupt
        return saved
    with monkeypatch.context() as m:
        m.setattr(Journal, "put", crash)
        with pytest.raises(KeyboardInterrupt):
            review()
    run = next((root / ".airlock/runs").iterdir()).name
    assert review(resume=run)[0].verdict == Verdict.APPROVE
    assert len(provider.calls) == len(set(provider.calls)) == 4


def test_bounded_writer_restarts_after_durable_edit(case, monkeypatch):
    root, path, provider, review = case
    provider.final = result("reject")
    writer = Synthetic("writer")
    original = Journal.put
    def crash(self, name, value, **options):
        saved = original(self, name, value, **options)
        if name.endswith("writer/1/response"):
            raise KeyboardInterrupt
        return saved
    with monkeypatch.context() as m:
        m.setattr(Journal, "put", crash)
        with pytest.raises(KeyboardInterrupt):
            review(writer=writer)
    run = next((root / ".airlock/runs").iterdir()).name
    provider.final = result()
    assert review(writer=writer, resume=run)[0].verdict == Verdict.APPROVE
    assert writer.calls == ["writer"] and provider.calls[4:] == ["read", "final"]
    assert review(writer=writer, replay=run)[0].verdict == Verdict.APPROVE
    assert writer.calls == ["writer"] and len(provider.calls) == 6


@pytest.mark.parametrize("failure", ["test", "mutation", "grant", "incomplete", "wrong_final", "unknown"])
def test_no_false_approval(case, failure):
    root, path, provider, review = case
    def fault(value):
        if failure == "mutation":
            (root / "other").write_text("changed by provider")
        elif failure == "grant":
            path.write_text("{}")
        elif failure == "incomplete":
            value["rows"].clear()
        elif failure == "wrong_final" and "inventory" in value:
            value["checked"].remove("cross_batch")
        elif failure == "unknown":
            raise KeyboardInterrupt
    provider.hook = fault
    if failure == "test":
        config = root / ".airlock/config.toml"
        config.write_text(config.read_text().replace("print(42)", "exit(1)"))
        plan = strict_json(path.read_text())
        plan["units"][0]["paths"].append(".airlock/config.toml")
        path.write_text(encode(plan))
        assert review()[0].verdict == Verdict.REJECT
        assert not provider.calls
        return
    if failure in ("incomplete", "wrong_final"):
        assert review()[0].verdict == Verdict.BLOCKED
        return
    if failure == "unknown":
        with pytest.raises(KeyboardInterrupt):
            review()
        run = next((root / ".airlock/runs").iterdir()).name
        with pytest.raises(Halt, match="unknown"):
            review(resume=run)
        assert len(provider.calls) == 1
        return
    with pytest.raises((Halt, ValueError)):
        review()


def test_second_reviewer_can_veto(case):
    root, path, provider, _ = case
    plan = json.loads(path.read_text())
    plan["reviewers"]["second"] = "model-A"
    path.write_text(encode(plan))
    second = Synthetic("second")
    second.final = result("blocked")
    verdict, _ = planned_review(root, path, {"fake": provider, "second": second})
    assert verdict.verdict == Verdict.BLOCKED
    assert provider.calls[-1] == second.calls[-1] == "final"
