"""Synthetic invariants for dispatch, writes and approvals in #40."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from airlock import cli
from airlock.adapters.base import ProviderError
from airlock.capabilities import invoke
from airlock.coverage import obligations
from airlock.execution import execute, run_child
from airlock.inventory import PlannedWorkspace, digest, encode, freeze
from airlock.journal import Halt, lease
from airlock.models import AgentMode, AgentRequest, ReviewResult, Verdict
from airlock.planned import _add_rejection, _require_changed_evidence
from airlock.review import review_repository
from airlock.run_store import RunStore
from test_inventory import example, git
from test_planned import case, result


@pytest.mark.parametrize("flag", ["--replay", "--resume", "--reuse"])
@pytest.mark.parametrize("verb", ["repair", "review"])
def test_invalid_recovery_never_executes(tmp_path, monkeypatch, flag, verb):
    calls = []
    def forbidden(**kwargs):
        calls.append(verb)
        (tmp_path / "wrote").touch()
        return ReviewResult(Verdict.APPROVE, "unexpected"), RunStore(tmp_path)
    monkeypatch.setattr(cli, verb + "_repository", forbidden)
    args = [verb, "--cwd", str(tmp_path), "--reviewer", "claude", "--task", "synthetic", flag, ""]
    if verb == "repair":
        args += ["--writer", "codex"]
    try:
        code = cli.main(args)
    except SystemExit as error:
        code = error.code
    assert (calls, (tmp_path / "wrote").exists(), code) == ([], False, 2)


@pytest.mark.parametrize("message,fields", [
    ("invalid JSON", {"stderr": "HTTP 503"}),
    ("HTTP 503", {"error": "malformed response"}),
    ("failed", {"stderr": "connection reset after response 400"}),
    ("failed", {"stderr": "HTTP 503 after status_code=400"}),
    ("failed", {"stderr": "connection reset and unknown outcome"}),
    ("failed", {"stderr": "HTTP 429 followed by denial"}),
    ("failed", {"stderr": "HTTP 502", "error": "HTTP 403"}),
])
def test_conflicting_diagnostics(tmp_path, message, fields):
    example(tmp_path)
    calls = []
    class Failing:
        executable = "synthetic"
        def run(self, request):
            calls.append(request)
            raise ProviderError(message, fields)
    provider = Failing()
    verdict, _ = review_repository(tmp_path, "review", provider, sleep=lambda _: None)
    assert (verdict.verdict, len(calls)) == (Verdict.BLOCKED, 1)
    with lease(RunStore(tmp_path), create=True) as run:
        for _ in range(2):
            with pytest.raises(Halt):
                execute(run, "batch", {}, provider.run, lambda: None, retry=True, sleep=lambda _: None)
        assert len(calls) == 2


def test_complete_delayed_input(tmp_path):
    data = "测" * 33000 + "\nEND\n"
    program = "import sys,time;time.sleep(.45);sys.stdout.buffer.write(sys.stdin.buffer.read())"
    with lease(RunStore(tmp_path), create=True) as run:
        raw = run_child(run, "call", AgentRequest(data, tmp_path, None, 3),
                        [sys.executable, "-c", program])
        assert raw["output"].encode() == data.encode()
        assert list(run.records) == ["call/child"]


@pytest.mark.parametrize("whole", [False, True])
def test_removal_identity(case, whole):
    root, path, reviewer, review = case
    plan = json.loads(path.read_text())
    plan["units"][0]["paths"].append("extra")
    path.write_text(encode(plan))
    ws = PlannedWorkspace(root)
    def removed(text):
        (root / "extra").write_text(text)
        present = freeze(ws, plan)
        (root / "extra").unlink()
        return freeze(ws, plan, previous_additions=present.identity["additions"])
    first = removed("version one")
    second = removed("version two")
    assert first.evidence["extra"]["removed_addition"] != second.evidence["extra"]["removed_addition"]
    history = []
    packets = {} if whole else {"p": {"eligible": False, "inputs": first.identity["objects"]}}
    _add_rejection(history, first.identity, ReviewResult.from_dict(result("reject")), packets)
    with pytest.raises((ValueError, Halt), match="rejected"):
        _require_changed_evidence(second, history)
    assert first.identity["objects"] == second.identity["objects"] and not reviewer.calls


def test_committed_deletion_with_ignored_copy(case):
    root, _, reviewer, review = case
    git(root, "rm", "other")
    git(root, "commit", "-qm", "remove path after base")
    (root / ".git/info/exclude").write_text("other\n")
    (root / "other").write_text("old")
    with pytest.raises(ValueError, match="delet|inventory|ignored"):
        review()
    assert not reviewer.calls


def test_controller_loss(tmp_path):
    # Run a real writer under a disposable controller. Only the synthetic
    # controller we created is stopped. No process from a stored PID is used.
    store = RunStore(tmp_path)
    with lease(store, create=True):
        pass
    writer = ("import time,pathlib;pathlib.Path('started').touch();"
              "time.sleep(.9);pathlib.Path('late').touch()")
    program = """
import sys
from pathlib import Path
from airlock.execution import execute, run_child
from airlock.journal import lease
from airlock.models import AgentMode, AgentRequest
from airlock.run_store import RunStore
with lease(RunStore(Path.cwd(), resume=sys.argv[1])) as run:
    request = AgentRequest("write", Path.cwd(), None, 6, AgentMode.WRITE)
    execute(run, "writer", {}, lambda k:run_child(
        run, k, request, [sys.executable, "-c", sys.argv[2]]), run.check)
"""
    with subprocess.Popen([sys.executable, "-c", program, store.run_id, writer], cwd=tmp_path,
                          env={**os.environ, "PYTHONPATH": str(Path("src").resolve())}) as controller:
        try:
            for _ in range(100):
                if (tmp_path / "started").exists():
                    break
                time.sleep(.04)
            assert (tmp_path / "started").exists()
        finally:
            controller.kill()
            controller.wait()
    with lease(store) as run, pytest.raises(Halt, match="unknown"):
        execute(run, "writer", {}, lambda _: pytest.fail("redispatched"), run.check)
    time.sleep(1)
    assert not (tmp_path / "late").exists()


def _bad_response(case, monkeypatch, fault, final):
    root, path, fake, _ = case
    fake.name = "claude"
    plan = json.loads(path.read_text())
    plan["reviewers"] = {"claude": fake.model}
    # A single joint question keeps the same source and history obligations.
    plan["units"] = [dict(plan["units"][0], paths=["shared", "read", "other"])]
    path.write_text(encode(plan))
    original = fake.invoke
    def respond(*args):
        raw = original(*args)
        if final == ("checked" in json.loads(raw["output"])):
            raw["output"] = fault(raw["output"])
        return raw
    fake.invoke = respond
    monkeypatch.setattr(cli, "LocalProvider", lambda *_: fake)
    before = {name: (root / name).read_bytes() for name in ("shared", "read", "other")}
    args = ["review", "--cwd", str(root), "--plan", str(path)]
    assert cli.main(args) == 2
    store = next((root / ".airlock/runs").iterdir())
    receipt = (store / "review.json").read_bytes()
    assert json.loads(receipt)["result"]["verdict"] == "blocked"
    for flag in ("--resume", "--replay"):
        assert cli.main(args + [flag, store.name]) == 2
        assert receipt == (store / "review.json").read_bytes()
    assert len(fake.calls) == (2 if final else 1)
    assert before == {name: (root / name).read_bytes() for name in before}


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_nonfinite_decisions(case, monkeypatch, number):
    def malformed(raw):
        return '{"structured_output":' + raw + ',"total_cost_usd":' + number + '}'
    _bad_response(case, monkeypatch, malformed, number in ("NaN", "1e999"))


@pytest.mark.parametrize("deep", [True, False])
def test_invalid_serialization(case, monkeypatch, deep):
    def malformed(raw):
        if deep:
            return "[" * 25000 + raw + "]" * 25000
        return raw.replace("checked both contracts", "\\ud800")
    _bad_response(case, monkeypatch, malformed, not deep)


def test_coverage_evidence(case):
    root, path, _, _ = case
    plan = json.loads(path.read_text())
    scope = freeze(PlannedWorkspace(root), plan)
    test = dict(command=list(scope.test.command), passed=True, exit_code=0, timed_out=False,
                error=None, stdout="", stderr="", duration_seconds=0.1, output_truncated=False)
    def verify(item):
        rows = [dict(candidate=scope.candidate, reviewer="fake", unit=u["id"],
                     covered=obligations(u), test=digest(item), result=result()) for u in plan["units"]]
        return invoke("review.coverage.verify", scope, plan, rows, item)
    assert verify(test)["status"] == "checked"
    for key in test:
        with pytest.raises(ValueError):
            verify({k: v for k, v in test.items() if k != key})
    for key, value in (("stdout", 42), ("stderr", []), ("duration_seconds", True),
                       ("duration_seconds", -1), ("timed_out", 0), ("output_truncated", 0),
                       ("passed", 1), ("exit_code", False), ("error", False), ("command", "test")):
        with pytest.raises(ValueError):
            verify({**test, key: value})
