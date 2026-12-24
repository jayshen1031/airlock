"""Fifth report. Observe actual attempts, worktree effects and durable decisions."""
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from airlock import planned, planned_provider
from airlock.adapters.base import ProviderError
from airlock.capabilities import invoke
from airlock.coverage import obligations
from airlock.execution import execute
from airlock.final_review import final_packet
from airlock.inventory import PlannedWorkspace, digest, encode, freeze
from airlock.journal import Halt, commit, lease, restore
from airlock.models import Verdict
from airlock.review import review_repository
from airlock.run_store import RunStore
from airlock.test_gate import MAX_CAPTURE_CHARS
from test_inventory import example, git
from test_planned import Synthetic, case, result
from test_review_acceptance import Scenario, executable


def joint(path):
    plan = json.loads(path.read_text())
    plan["units"] = [dict(plan["units"][0], paths=["shared", "read", "other"])]
    path.write_text(encode(plan))
    return plan


@pytest.mark.parametrize("phase", ["batch", "final", "writer"])
def test_verified_operation(case, phase):
    root, path, reviewer, review = case
    joint(path)
    writer = Synthetic("writer")
    if phase == "writer":
        reviewer.final = result("reject")
    target = writer if phase == "writer" else reviewer
    real = target.invoke

    def uncertain(run, key, request):
        raw = real(run, key, request)
        if f"/{phase}/" in key:
            raw["outcome_unknown"] = True
        return raw

    target.invoke = uncertain
    for first in (True, False):
        opts = {} if first else {"resume": store.name}
        try:
            decision, _ = review(writer=writer, **opts)
            assert decision.verdict is Verdict.BLOCKED
        except Halt:
            pass
        store = next((root / ".airlock/runs").iterdir())
        assert reviewer.calls == (["shared"] if phase == "batch" else ["shared", "final"])
        assert writer.calls == (["writer"] if phase == "writer" else [])
        assert (root / "read").read_text() == ("repaired" if phase == "writer" else "old")
        receipt = store / "review.json"
        assert not receipt.exists() or json.loads(receipt.read_text())["result"]["verdict"] == "blocked"
    for field, value in (("exit_code", False), ("timed_out", 0), ("outcome_unknown", True),
                         ("mutated", True), ("canceled", True), ("error", "denied"), ("unknown", False)):
        raw = {"exit_code": 0, "timed_out": False, "output": "{}", field: value}
        assert invoke("review.outcome.verify", raw) != "complete"


@pytest.mark.parametrize("stage", ["freeze", "executable"])
def test_launch_authority(case, stage, monkeypatch):
    root, path, reviewer, review = case
    joint(path)
    reviewer.final = result("reject")
    binary = root.parent / "codex"
    executable(binary, "open('unexpected', 'w').close()")
    monkeypatch.setenv("PATH", str(root.parent) + os.pathsep + os.environ["PATH"])
    writer = planned_provider.LocalProvider("codex")
    plan = json.loads(path.read_text())
    path.write_text(encode(dict(plan, author="codex")))
    original = planned_provider._verified_launch
    original_freeze = planned.freeze
    armed = False

    def withdraw(*args, **kwargs):
        scope = original_freeze(*args, **kwargs)
        if armed and stage == "freeze" and path.exists():
            path.unlink()
        return scope

    @contextmanager
    def prepare(*args):
        with original(*args) as launch:
            if stage == "executable":
                path.unlink()
            yield launch

    # Arm only after final review, at the start of the writer attempt.
    start = planned.Round.repair
    def repair(*args):
        nonlocal armed
        armed = True
        return start(*args)

    monkeypatch.setattr(planned.Round, "repair", repair)
    monkeypatch.setattr(planned, "freeze", withdraw)
    monkeypatch.setattr(planned_provider, "_verified_launch", prepare)
    with pytest.raises((ValueError, OSError, Halt)):
        review(writer=writer)
    assert not path.exists() and not (root / "unexpected").exists()
    assert not list((root / ".airlock/runs").glob("*/review.json"))


@pytest.mark.parametrize("message,fields", [
    ("connection refused", {"stderr": "connection reset by peer", "error": "broken pipe"}),
    ("failed", {"stderr": "HTTP/2503"}),
])
def test_specific_diagnostic(tmp_path, message, fields):
    example(tmp_path)
    calls = []

    class Fault:
        executable = "synthetic"

        def run(self, request):
            calls.append(request)
            raise ProviderError(message, fields)

    provider = Fault()
    verdict, _ = review_repository(tmp_path, "review", provider, sleep=lambda _: None)
    legacy = len(calls)
    store = RunStore(tmp_path)
    for first in (True, False):
        with lease(store, create=first) as run, pytest.raises(Halt):
            execute(run, "batch", {}, provider.run, run.check, retry=True, sleep=lambda _: None)
    assert (verdict.verdict, legacy, len(calls)) == (Verdict.BLOCKED, 1, 2)


@pytest.mark.parametrize("kind", ["symlink", "binary"])
def test_dirty_index(case, kind):
    root, _, reviewer, review = case
    path = root / "read"
    if kind == "symlink":
        path.unlink()
        path.symlink_to("other")
    else:
        path.write_bytes(b"middle\0version")
    git(root, "add", "read")
    git(root, "commit", "-qm", "unsupported intermediate version")
    path.unlink()
    path.write_text("old")
    with pytest.raises(ValueError, match="index|binary|unsupported"):
        review()
    assert not reviewer.calls and not list((root / ".airlock/runs").glob("*/review.json"))


@pytest.mark.parametrize("other", [True, 1.0])
def test_typed_restore(tmp_path, other):
    store = RunStore(tmp_path)
    saved = {"v": 1}
    wrong = {"v": other}
    with lease(store, create=True) as run:
        run.put("call/intent", saved)
        run.put("call/response", saved)
    with lease(store) as run:
        before = run.head
        for a, b in ((wrong, saved), (saved, wrong)):
            with pytest.raises(ValueError):
                commit(run, "call", a, b)
        with pytest.raises(ValueError):
            restore(run, "call", wrong)
        assert run.head == before and "call/commit" not in run.records
        assert restore(run, "call", saved) == saved
        assert run.records["call/commit"]["request"] == digest(saved)
    with lease(store, readonly=True) as run, pytest.raises(ValueError):
        restore(run, "call", wrong)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_capture_encoding(tmp_path, stream, exit_code):
    s = Scenario(tmp_path)
    cmd = [sys.executable, "-c", f"import sys;sys.{stream}.buffer.write(bytes([255]));sys.exit({exit_code})"]
    (s.root / ".airlock/config.toml").write_text(f"[gates.tests]\ncommand={json.dumps(cmd)}\n")
    plan = json.loads(s.plan.read_text())
    plan["units"][0]["paths"].append(".airlock/config.toml")
    s.plan.write_text(encode(plan))
    run = s.run(2)
    assert json.loads((run / "review.json").read_text())["result"]["verdict"] == "blocked"
    assert json.loads((run / "coverage.json").read_text())["tests"]["value"]["error"]
    s.check([])


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_stream_bound(case, stream):
    root, path, _, _ = case
    plan = joint(path)
    scope = freeze(PlannedWorkspace(root), plan)
    unit = plan["units"][0]
    test = dict(command=list(scope.test.command), exit_code=0, duration_seconds=.1, stdout="", stderr="",
                timed_out=False, error=None, output_truncated=False, passed=True)
    for extra in (0, 1):
        test[stream] = "测" * (MAX_CAPTURE_CHARS + extra)
        rows = [dict(candidate=scope.candidate, reviewer="fake", unit=unit["id"],
                     covered=obligations(unit), test=digest(test), result=result())]
        if not extra:
            _, _, binding = final_packet(scope, plan, rows, test, [])
            final = {"fake": dict(binding, result=result())}
            assert invoke("review.finalize", scope, plan, rows, test, [], final).verdict is Verdict.APPROVE
        else:
            with pytest.raises(ValueError, match="test evidence"):
                invoke("review.coverage.verify", scope, plan, rows, test)
            with pytest.raises(ValueError, match="test evidence"):
                invoke("review.finalize", scope, plan, rows, test, [], final)


def test_cancel_inspection(tmp_path):
    s = Scenario(tmp_path)
    s.mode.write_text("packet")
    executable(tmp_path / "codex", f"""import time
from pathlib import Path
with Path({str(s.events)!r}).open('a') as events:
    print('writer', file=events)
time.sleep(.8)
Path('read').write_text('late')
""")
    def command(verb, run):
        return subprocess.run([sys.executable, "-m", "airlock.cli", verb, run.name, "--cwd", str(s.root)],
                              cwd=s.root, env=s.env, capture_output=True, text=True, timeout=8)
    with s.spawn() as controller:
        for _ in range(250):
            if "writer" in s.events.read_text() or controller.poll() is not None:
                break
            time.sleep(.02)
        run = next(s.runs.iterdir())
        assert s.events.read_text().splitlines() == ["packet", "writer"]
        assert command("cancel", run).returncode == 0
        controller.communicate(timeout=6)
        assert controller.returncode == 2
    assert not (run / "review.json").exists()
    before = {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
    audit = invoke("review.checkpoint.inspect", s.root, run.name)
    assert audit == json.loads(command("inspect", run).stdout)
    assert audit["canceled"] and audit["metrics"]["calls"][-1]["outcome_unknown"]
    assert audit["coverage"]["final_receipt"] is False
    assert json.loads(before["metrics.json"])["calls"][-1]["outcome_unknown"]
    with s.spawn("--resume", run.name) as resumed:
        _, err = resumed.communicate(timeout=8)
        assert resumed.returncode == 2 and "canceled" in err and "Run: " not in err
    time.sleep(.85)  # past the synthetic writer's delayed mutation
    assert before == {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
    assert s.events.read_text().splitlines() == ["packet", "writer"]
    assert (s.root / "read").read_text() == "old"
