"""Shared synthetic acceptance cases for both reviews of #40."""
import json
import signal
import sys
import time

import pytest

from airlock.cli import main
from airlock.execution import run_child
from airlock.inventory import PlannedWorkspace, encode, freeze
from airlock.journal import Halt, lease
from airlock.models import AgentRequest, Verdict
from airlock.planned_provider import LocalProvider, output
from airlock.run_store import RunStore
from test_inventory import git
from test_planned import Synthetic, case, result
from test_planned_boundaries import test_ambiguous_transport_does_not_repeat as check_both


# Evidence identity: the original obligation survives replanning, removal and revert.
def test_whole_rejection_survives_revert_and_regrouping(case):
    root, path, reviewer, review = case
    reviewer.final = result("reject")
    _, a = review()
    (root / "shared").write_text("B")
    _, b = review(reuse=a.run_id)
    (root / "shared").write_text("changed")
    reviewer.calls.clear()
    with pytest.raises((ValueError, Halt), match="rejected"):
        review(reuse=b.run_id)
    plan = json.loads(path.read_text())
    plan["units"][0]["paths"].append(".airlock/config.toml")
    path.write_text(encode(plan))
    with pytest.raises((ValueError, Halt), match="rejected"):
        review(reuse=a.run_id)
    assert reviewer.calls == []


def test_removed_addition_cannot_drop_out_of_scope(case):
    root, path, reviewer, review = case
    original = path.read_text()
    plan = json.loads(original)
    plan["units"][0]["paths"].append("extra")
    path.write_text(encode(plan))
    (root / "extra").write_text("added")
    _, store = review()
    (root / "extra").unlink()
    path.write_text(original)
    reviewer.calls.clear()
    with pytest.raises(ValueError, match="addition"):
        review(reuse=store.run_id)
    assert not reviewer.calls


def test_index_mode_cannot_disappear(case):
    root, path, _, _ = case
    git(root, "config", "core.fileMode", "false")
    git(root, "update-index", "--chmod=+x", "other")
    with pytest.raises(ValueError, match="index"):
        freeze(PlannedWorkspace(root), json.loads(path.read_text()))


@pytest.mark.parametrize("retarget", [True, False])
def test_original_grant_path_rechecked(case, retarget):
    _, path, reviewer, review = case
    target = path.with_name("grant")
    path.rename(target)
    path.symlink_to(target)
    def withdraw(_):
        path.unlink()
        if retarget:
            other = path.with_name("other-grant")
            other.write_bytes(target.read_bytes())
            path.symlink_to(other)
    reviewer.hook = withdraw
    with pytest.raises((Halt, ValueError, OSError)):
        review()
    assert len(reviewer.calls) <= 1


def test_invoke_uses_verified_executable(tmp_path, monkeypatch):
    caller, packet = tmp_path / "caller", tmp_path / "packet"
    for folder in (caller, packet):
        folder.mkdir()
        binary = folder / "claude"
        binary.write_text(f"#!{sys.executable}\nprint('{folder.name}')\n")
        binary.chmod(0o700)
    monkeypatch.chdir(caller)
    monkeypatch.setenv("PATH", ".")
    provider = LocalProvider("claude", "v1")
    verified = provider.identity()
    schema = packet / "schema.json"
    schema.write_text("{}")
    with lease(RunStore(tmp_path), create=True) as run:
        evidence = provider.invoke(run, "read", AgentRequest("", packet, schema, 3))
    assert evidence["output"].strip() == "caller"
    assert evidence["command"][0] == verified["path"]


# Execution: one terminal interpretation across review and repair.
@pytest.mark.parametrize("failure", [
    {"stderr": "connection reset after HTTP 400"},
    {"stderr": "HTTP 503", "error": "permission denied"},
    {"stderr": "HTTP 503", "exit_code": -15},
    {"stderr": "broken pipe", "error": "HTTP 500"},
    {"stderr": "HTTP 503", "exit_code": 0},
    {"stderr": "HTTP 503", "error": "ambiguous upstream result"},
])
def test_retry_veto_in_both_paths(tmp_path, failure):
    check_both(tmp_path, failure)


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_incomplete_gate_never_writes(case, sig):
    root, path, reviewer, review = case
    config = root / ".airlock/config.toml"
    plan = json.loads(path.read_text())
    plan["units"][0]["paths"].append(".airlock/config.toml")
    path.write_text(encode(plan))
    config.write_text(config.read_text().replace("print(42)", f"import os;os.kill(os.getpid(),{int(sig)})"))
    writer = Synthetic("writer")
    assert review(writer=writer)[0].verdict == Verdict.BLOCKED
    assert not reviewer.calls and not writer.calls


def test_launcher_exit_cannot_leave_redirected_descendants(tmp_path):
    late = "import time,pathlib;time.sleep(.5);pathlib.Path('unexpected').touch()"
    script = ("import subprocess,sys;d=subprocess.DEVNULL;"
              f"subprocess.Popen([sys.executable,'-c',{late!r}],stdin=d,stdout=d,stderr=d);print('done')")
    with lease(RunStore(tmp_path), create=True) as run:
        value = run_child(run, "call", AgentRequest("", tmp_path, None, 5),
                          [sys.executable, "-c", script])
        assert value["output"].strip() == "done"
    time.sleep(.7)
    assert not (tmp_path / "unexpected").exists()


# Verdict: exactly one complete success representation, for both packet types.
@pytest.mark.parametrize("conflict", [
    {"result": result("blocked")}, {"rows": []}, {"subtype": "error"},
    {"terminal_reason": "api_error"}, {"api_error_status": 403}, {"is_error": True},
    {"result": encode(result("reject"))}, {"error": "blocked"}, {"status": "failed"},
])
def test_conflicting_envelopes_are_invalid(conflict):
    with pytest.raises(ValueError):
        output({"output": encode({"structured_output": {"rows": []}, **conflict})})


@pytest.mark.parametrize("fault", ["json", "field", "binding", "mixed_final", "mixed_batch"])
def test_malformed_decision_is_blocked_and_audited(case, monkeypatch, fault):
    root, path, fake, _ = case
    fake.name = "claude"
    plan = json.loads(path.read_text())
    plan["reviewers"] = {"claude": fake.model}
    path.write_text(encode(plan))
    invoke = fake.invoke
    def respond(*args):
        raw = invoke(*args)
        value = json.loads(raw["output"])
        if fault == "json":
            return dict(raw, output="{")
        if fault == "field" and "rows" in value:
            del value["rows"][0]["result"]["reasonable"]
        if fault == "binding" and "checked" in value:
            value["inventory"] = "other"
        if fault == "mixed_final" and "checked" in value:
            value = dict(value, result=result("blocked"), structured_output=value)
        if fault == "mixed_batch" and "rows" in value:
            value = {"rows": [], "structured_output": value}
        return dict(raw, output=encode(value))
    fake.invoke = respond
    monkeypatch.setattr("airlock.cli.LocalProvider", lambda *_: fake)
    args = ["review", "--plan", str(path), "--cwd", str(root)]
    assert main(args) == 2
    store = next((root / ".airlock/runs").iterdir())
    assert json.loads((store / "review.json").read_text())["result"]["verdict"] == "blocked"
    count = len(fake.calls)
    assert main(args + ["--resume", store.name]) == 2 and len(fake.calls) == count
    assert main(args + ["--replay", store.name]) == 2 and len(fake.calls) == count


def test_legacy_gate_stops_before_review_when_signaled(case):
    from airlock.review import review_repository

    root, _, _, _ = case
    config = root / ".airlock/config.toml"
    config.write_text(config.read_text().replace("print(42)", "import os;os.kill(os.getpid(),15)"))

    class Never:
        executable = "synthetic"
        def run(self, request):
            pytest.fail("a terminated test gate cannot authorize a review")

    decision, _ = review_repository(root, "synthetic", Never())
    assert decision.verdict == Verdict.BLOCKED
    assert "termination" in decision.summary
