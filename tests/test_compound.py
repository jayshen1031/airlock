"""Sixth report. Compound failures observed across the same durable runs."""
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from airlock.accounting import metrics
from airlock.capabilities import invoke
from airlock.cli import main
from airlock.inventory import PlannedWorkspace, encode, freeze
from airlock.journal import Halt, Journal, lease
from airlock.models import Verdict
from airlock.planned import _writer_next
from airlock.run_store import RunStore
from test_convergence import joint
from test_inventory import example, git
from test_planned import Synthetic, case, result
from test_review_acceptance import Scenario, executable


def audit(root, run):
    return invoke("review.checkpoint.inspect", root, run.name)


def test_intermediate_removal(tmp_path):
    plan = example(tmp_path)
    plan["units"][0]["paths"].append("extra")
    workspace = PlannedWorkspace(tmp_path)
    item = tmp_path / "extra"
    item.write_text("one")
    added = freeze(workspace, plan)
    item.unlink()
    removed = freeze(workspace, plan, previous_additions=added.identity["additions"])
    item.write_text("intermediate")
    git(tmp_path, "add", "extra")
    git(tmp_path, "commit", "-qm", "new content")
    item.unlink()
    with pytest.raises(ValueError, match="index"):
        freeze(workspace, plan, previous_additions=removed.identity["additions"])


def test_drift_then_restore(case, monkeypatch):
    root, path, reviewer, review = case
    joint(path)
    writer = Synthetic("writer")
    reviewer.final = result("reject")
    original = Journal.put

    def interrupt(self, key, value, **options):
        saved = original(self, key, value, **options)
        if key.endswith("writer/1/response"):
            raise KeyboardInterrupt
        return saved

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(Journal, "put", interrupt)
        review(writer=writer)
    run = next((root / ".airlock/runs").iterdir())
    reviewer.final = result()
    item = root / "read"
    item.write_text("drift")
    with pytest.raises(ValueError, match="writer output changed"):
        review(writer=writer, resume=run.name)
    with lease(RunStore(root, resume=run.name), readonly=True) as saved:
        assert "round/1/scope" not in saved.records
    assert writer.calls == ["writer"] and reviewer.calls == ["shared", "final"]
    item.write_text("repaired")
    assert review(writer=writer, resume=run.name)[0].verdict is Verdict.APPROVE
    assert audit(root, run)["coverage"]["final_receipt"]
    assert writer.calls == ["writer"] and reviewer.calls == ["shared", "final"] * 2


@pytest.mark.parametrize("stage", ["writer", "gate"])
def test_cancel_suspended(tmp_path, stage):
    s = Scenario(tmp_path)
    marker = tmp_path / "active"
    program = f"""import time
from pathlib import Path
Path({str(marker)!r}).touch()
time.sleep(.9)
Path('read').write_text('late')
"""
    if stage == "writer":
        s.mode.write_text("packet")
        executable(tmp_path / "codex", program)
    else:
        config = s.root / ".airlock/config.toml"
        config.write_text("[gates.tests]\ncommand=" + json.dumps([sys.executable, "-c", program]) + "\n")
        git(s.root, "add", ".airlock/config.toml")
        git(s.root, "commit", "-qm", "synthetic gate")
        s.plan.write_text(encode(dict(json.loads(s.plan.read_text()), base=git(s.root, "rev-parse", "HEAD"))))
    with s.spawn("--timeout", "8") as controller:
        try:
            for _ in range(400):
                if marker.exists() or controller.poll() is not None:
                    break
                time.sleep(.02)
            assert marker.exists()
            controller.send_signal(signal.SIGSTOP)
            run = next(s.runs.iterdir())
            stop = subprocess.run([sys.executable, "-m", "airlock.cli", "cancel", run.name],
                                  env=s.env, cwd=s.root, capture_output=True, timeout=6)
            assert stop.returncode == 0
            time.sleep(1)
            assert (s.root / "read").read_text() == "old"
        finally:
            if controller.poll() is None:
                controller.send_signal(signal.SIGCONT)
            controller.communicate(timeout=8)
        assert controller.returncode == 2
    report = audit(s.root, run)
    assert report["canceled"] and not report["coverage"]["final_receipt"]
    if stage == "writer":
        assert report["metrics"]["calls"][-1]["outcome_unknown"]
    assert not (run / "review.json").exists()
    s.check(["packet"] if stage == "writer" else [])


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_writer_encoding(tmp_path, stream):
    s = Scenario(tmp_path)
    s.mode.write_text("packet")
    executable(tmp_path / "codex", f"""import sys
from pathlib import Path
with Path({str(s.events)!r}).open('a') as events:
    print('writer', file=events)
Path("read").write_text("edited")
sys.{stream}.buffer.write(bytes([255]))
""")
    run = s.run(2)
    assert s.run(2, "--resume", run.name) == run
    with lease(RunStore(s.root, resume=run.name), readonly=True) as saved:
        assert saved.records["round/0/writer/1/response"]["value"]["evidence"]["invalid_encoding"]
    assert audit(s.root, run)["metrics"]["calls"][-1]["outcome_unknown"]
    assert (s.root / "read").read_text() == "edited"
    assert s.events.read_text().splitlines() == ["packet", "writer"]
    assert not (run / "review.json").exists()


@pytest.mark.parametrize("evidence", [None, {}, {"outcome_unknown": False},
    {"timed_out": False, "output": "", "exit_code": 0, "outcome_unknown": 0},
    {"timed_out": 0, "output": "", "exit_code": 0}])
def test_writer_accounting(tmp_path, evidence):
    example(tmp_path)
    store = RunStore(tmp_path)
    value = {"evidence": evidence, "next": {}}
    with pytest.raises(Halt):
        _writer_next(value)
    with lease(store, create=True) as run:
        run.put("round/0/writer/1/intent", {})
        run.put("round/0/writer/1/response", {"value": value})
        before = metrics(run)
    assert before == audit(tmp_path, store.path)["metrics"]
    assert before["calls"][0]["outcome_unknown"] is True


def test_receipt_gap(case, monkeypatch):
    root, path, reviewer, review = case
    joint(path)
    original = RunStore.write_json

    def crash(self, name, value):
        if name == "review.json":
            raise KeyboardInterrupt
        return original(self, name, value)

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(RunStore, "write_json", crash)
        review()
    run = next((root / ".airlock/runs").iterdir())
    gap = audit(root, run)
    assert gap["status"] == "approve" and not gap["coverage"]["final_receipt"]
    assert not json.loads((run / "coverage.json").read_text())["final_receipt"]
    assert review(resume=run.name)[0].verdict is Verdict.APPROVE
    assert json.loads((run / "coverage.json").read_text())["final_receipt"]
    receipt = run / "review.json"
    raw = receipt.read_bytes()
    for value in (None, b"{}", b"\xff", raw):
        if value is None:
            receipt.unlink()
        else:
            receipt.write_bytes(value)
        inspected = audit(root, run)
        assert inspected["head"] == gap["head"]
        assert inspected["coverage"]["final_receipt"] is (value == raw)
        if value != raw:
            with pytest.raises(ValueError, match="receipt"):
                review(replay=run.name)
    assert reviewer.calls == ["shared", "final"]


@pytest.mark.parametrize("verb", ["review", "repair"])
def test_timeout_identity(tmp_path, monkeypatch, verb):
    s = Scenario(tmp_path)
    monkeypatch.setenv("PATH", s.env["PATH"])
    args = [verb, "--cwd", str(s.root), "--plan", str(s.plan)]
    if verb == "repair":
        args += ["--writer", "codex"]
    explicit = ["--timeout", "600"]
    first, second = ([], explicit) if verb == "review" else (explicit, [])
    assert main(args + first) == 0
    run = next(s.runs.iterdir())
    for option in ("--resume", "--replay"):
        assert main(args + second + [option, run.name]) == 0
    s.check(["packet", "final"])
