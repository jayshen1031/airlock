"""Observable dispatch, writes and receipts for the fourth #40 review."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from airlock import planned_provider, test_gate
from airlock.accounting import metrics
from airlock.adapters.base import ProviderError
from airlock.execution import execute
from airlock.inventory import encode, strict_json
from airlock.journal import Halt, lease
from airlock.models import AgentMode, AgentRequest, Verdict
from airlock.planned_provider import LocalProvider
from airlock.review import review_repository
from airlock.run_store import RunStore
from test_inventory import example, git
from test_planned import Synthetic, case, result


@pytest.mark.parametrize("fields", [
    {"api_error_status": 403}, {"status_code": 400}, {"result": "reject"},
    {"outcome_unknown": 1}, {"canceled": 0}, {"mutated": None}, {"timed_out": "false"},
    {"extra": ""}, {"category": "transport"}, {"output": False}, {"command": [42]},
    {"pid": False}, {"duration_seconds": -1}, {"invalid_encoding": True},
])
def test_closed_diagnostic(tmp_path, fields):
    example(tmp_path)
    calls = []

    class Failed:
        executable = "synthetic"

        def run(self, request):
            calls.append(request)
            raise ProviderError("failed", dict(stderr="HTTP 503", **fields))

    provider = Failed()
    verdict, _ = review_repository(tmp_path, "review", provider, sleep=lambda _: None)
    legacy = len(calls)
    store = RunStore(tmp_path)
    for first in (True, False):
        with lease(store, create=first) as run, pytest.raises(Halt):
            execute(run, "batch", {}, provider.run, run.check, retry=True, sleep=lambda _: None)
    assert (verdict.verdict, legacy, len(calls)) == (Verdict.BLOCKED, 1, 2)


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_capture_failure(case, monkeypatch, exit_code, failure):
    root, path, reviewer, review = case
    config = root / ".airlock/config.toml"
    config.write_text(config.read_text().replace("print(42)", f"exit({exit_code})"))
    git(root, "add", ".airlock/config.toml")
    git(root, "commit", "-qm", "synthetic gate")
    path.write_text(encode(dict(json.loads(path.read_text()), base=git(root, "rev-parse", "HEAD"))))
    writer = Synthetic("writer")
    original = test_gate._drain_stream

    class Broken:
        def read(self, size):
            raise failure("incomplete pipe")

    monkeypatch.setattr(test_gate, "_drain_stream", lambda stream, *args: original(Broken(), *args))
    verdict, store = review(writer=writer, max_iterations=1)
    assert verdict.verdict is Verdict.BLOCKED
    assert json.loads((store.path / "review.json").read_text())["result"]["verdict"] == "blocked"
    evidence = json.loads((store.path / "coverage.json").read_text())["tests"]["value"]
    assert evidence["error"] and not evidence["passed"] and evidence["exit_code"] == exit_code
    assert not writer.calls and not reviewer.calls and (root / "read").read_text() == "old"


@pytest.mark.parametrize("during", [False, True])
def test_unlisted_mode(case, during):
    root, path, reviewer, review = case
    git(root, "config", "core.fileMode", "false")
    file = root / "unlisted"
    file.write_text("synthetic")
    git(root, "add", "unlisted")
    git(root, "commit", "-qm", "unlisted path")
    path.write_text(encode(dict(json.loads(path.read_text()), base=git(root, "rev-parse", "HEAD"))))
    if during:
        reviewer.hook = lambda _: file.chmod(0o755)
    else:
        file.chmod(0o755)
    with pytest.raises((Halt, ValueError), match="mode|index|workspace|missing changes"):
        review()
    assert len(reviewer.calls) == int(during)
    assert not list((root / ".airlock/runs").glob("*/review.json"))


def executable(path, text):
    path.write_text(f"#!{sys.executable}\n" + text)
    path.chmod(0o700)


@pytest.mark.parametrize("in_place", [False, True])
def test_writer_launch_identity(tmp_path, monkeypatch, in_place):
    binary = tmp_path / "codex"
    executable(binary, "print('verified')")
    monkeypatch.setenv("PATH", str(tmp_path))
    writer = LocalProvider("codex")
    identity = writer.identity()
    original = planned_provider.run_child

    def replace(*args, **kwargs):
        target = binary if in_place else tmp_path / "replacement"
        executable(target, "open('unexpected-write','w').close()")
        if not in_place:
            target.replace(binary)
        return original(*args, **kwargs)

    monkeypatch.setattr(planned_provider, "run_child", replace)
    with lease(RunStore(tmp_path), create=True) as run:
        raw = writer.invoke(run, "write", AgentRequest("fix", tmp_path, None, 4, AgentMode.WRITE))
    assert not (tmp_path / "unexpected-write").exists()
    assert raw["command"][0] == identity["path"] and raw["output"].strip() == "verified"


def test_reopen_invalid_record(tmp_path):
    value = strict_json("[" * 128 + "0" + "]" * 128)
    store = RunStore(tmp_path)
    calls = []
    with lease(store, create=True) as run:
        run.put("prior", {"keep": True})
        with pytest.raises(ValueError):
            run.put("bad", {"value": value})
        assert run.conn.execute("SELECT count(*) FROM log").fetchone()[0] == 1
    for _ in range(2):
        with lease(store) as run, pytest.raises(Halt, match="invalid_call_evidence"):
            execute(run, "writer", {}, lambda key: calls.append(key) or value, run.check)
    with lease(store, readonly=True) as run:
        assert run.records["prior"]["keep"] and "bad" not in run.records
        assert "writer/1/commit" in run.records and metrics(run)["calls"][0]["outcome_unknown"]
    assert calls == ["writer/1"]


@pytest.mark.parametrize("mode", ["lost", "timeout", "nested", "success"])
def test_unknown_metrics(tmp_path, mode):
    store = RunStore(tmp_path)
    with lease(store, create=True) as run:
        def call(_):
            if mode == "lost":
                raise Halt("lost")
            if mode == "success":
                return {"evidence": {"outcome_unknown": False, "exit_code": 0,
                                     "timed_out": False, "output": ""}, "next": {}}
            raise ProviderError("timeout", {"timed_out": True, "outcome_unknown": True})

        def guard():
            if mode == "nested" and run.records:
                raise ValueError("changed")
        if mode == "success":
            execute(run, "writer", {}, call, guard)
        else:
            with pytest.raises(Halt):
                execute(run, "writer", {}, call, guard)
    with lease(store, readonly=True) as run:
        assert metrics(run)["calls"][0]["outcome_unknown"] is (mode != "success")


class Scenario:
    """Each real CLI uses only the two executables in its synthetic bin directory."""

    def __init__(self, folder, extra=False):
        root = self.root = folder / "candidate"
        root.mkdir()
        plan = example(root)
        paths = ["shared", "read", "other"] + (["extra"] if extra else [])
        plan.update(author="codex", reviewers={"claude": "synthetic"},
                    units=[dict(plan["units"][0], paths=paths)])
        self.plan = folder / "plan"
        self.plan.write_text(encode(plan))
        self.runs = root / ".airlock/runs"
        self.mode = folder / "mode"
        self.mode.write_text("approve")
        self.events = folder / "events"
        self.events.touch()
        self.late = folder / "late"
        self.env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                        PATH=str(folder) + os.pathsep + os.environ["PATH"])
        setup = f"""from pathlib import Path
import sys,json,time
folder = Path({str(folder)!r})
def event(name):
    with (folder / 'events').open('a') as stream:
        print(name, file=stream)
"""
        executable(folder / "codex", setup + "event('writer')\nPath('read').write_text('edited')")
        executable(folder / "claude", setup + f"""
data = json.load(sys.stdin)
phase = "packet" if "input" in data else "final"
event(phase)
mode = (folder / "mode").read_text()
if mode == "delay":
    time.sleep(1.4)
    (folder / "late").touch()
decision = {result('reject')!r} if phase == mode else {result()!r}
if phase == "packet":
    reply = dict(rows=[dict(unit=q["id"],covered=q["covered"],result=decision)
                       for q in data["input"]["questions"]])
else:
    reply = dict(data, result=decision)
    del reply["instruction"]
raw = json.dumps(reply).encode()
if mode == "invalid":
    raw = raw.replace(b"checked", b"\\xffchecked")
sys.stdout.buffer.write(raw)
""")

    def spawn(self, *args):
        return subprocess.Popen([sys.executable, "-m", "airlock.cli", "repair", "--writer", "codex",
                                 "--cwd", str(self.root), "--plan", str(self.plan), "--timeout", "1",
                                 *args], env=self.env, cwd=self.root, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def run(self, code, *args):
        with self.spawn(*args) as proc:
            out, err = proc.communicate(timeout=25)
        assert proc.returncode == code, (out, err)
        return self.runs / err.split("Run: ")[1].splitlines()[0]

    def check(self, events):
        assert self.events.read_text().splitlines() == events
        assert (self.root / "read").read_text() == "old" and not self.late.exists()


def interrupt(scenario, marker, *, kill):
    with scenario.spawn() as proc:
        try:
            for _ in range(250):
                if marker() or proc.poll() is not None:
                    break
                time.sleep(.02)
            assert marker()
            if kill:
                proc.kill()
                proc.wait(timeout=4)
            else:
                proc.send_signal(signal.SIGSTOP)
            time.sleep(1.65)
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGCONT)
            out, err = proc.communicate(timeout=10)
        assert proc.returncode == (-signal.SIGKILL if kill else 2), (out, err)
    return next(scenario.runs.iterdir())


@pytest.mark.parametrize("kill", [True, False])
def test_gate_lifecycle(tmp_path, kill):
    s = Scenario(tmp_path)
    first = tmp_path / "first"
    command = [sys.executable, "-c", (
        f"import time,pathlib;pathlib.Path({str(first)!r}).open('a').write('gate');"
        f"time.sleep(1.4);pathlib.Path({str(s.late)!r}).touch()")]
    (s.root / ".airlock/config.toml").write_text(
        f"[gates.tests]\ncommand={json.dumps(command)}\ntimeout_seconds=1\n")
    git(s.root, "add", ".airlock/config.toml")
    git(s.root, "commit", "-qm", "synthetic gate")
    s.plan.write_text(encode(dict(json.loads(s.plan.read_text()), base=git(s.root, "rev-parse", "HEAD"))))
    run = interrupt(s, first.exists, kill=kill)
    assert not s.late.exists()
    assert s.run(2, "--resume", run.name) == run
    assert first.read_text() == "gate"
    if kill:
        assert not (run / "review.json").exists()
    else:
        assert json.loads((run / "review.json").read_text())["result"]["verdict"] == "blocked"
    s.check([])


@pytest.mark.parametrize("mode", ["delay", "invalid", "packet", "final"])
def test_real_cli(tmp_path, mode):
    s = Scenario(tmp_path, extra=mode in ("packet", "final"))
    if mode == "delay":
        s.mode.write_text(mode)
        run = interrupt(s, lambda: s.events.stat().st_size, kill=False)
        s.run(2, "--resume", run.name)
        assert not (run / "review.json").exists()
        assert json.loads((run / "metrics.json").read_text())["calls"][0]["outcome_unknown"]
        s.check(["packet"])
    elif mode == "invalid":
        s.mode.write_text(mode)
        run = s.run(2)
        receipt = (run / "review.json").read_bytes()
        assert json.loads(receipt)["result"]["verdict"] == "blocked"
        for flag in ("--resume", "--replay"):
            assert s.run(2, flag, run.name) == run
            assert (run / "review.json").read_bytes() == receipt
        s.check(["packet"])
    else:
        # A low-severity veto avoids authorizing a repair for these two cases.
        binary = tmp_path / "claude"
        binary.write_text(binary.read_text().replace("'high'", "'low'"))
        extra = s.root / "extra"
        events, previous = [], None
        for version, disposition in (("one", "approve"), (None, "reject"), ("two", "approve")):
            if version:
                extra.write_text(version)
            else:
                extra.unlink()
            s.mode.write_text("approve" if version else mode)
            previous = s.run(0 if version else 1, *(["--reuse", previous.name] if previous else []))
            assert json.loads((previous / "review.json").read_text())["result"]["verdict"] == disposition
            events += ["packet", "final"] if version or mode == "final" else ["packet"]
            s.check(events)
        extra.unlink()
        refused = s.run(2 if mode == "packet" else 3, "--reuse", previous.name)
        assert not (refused / "review.json").exists()
        assert json.loads((refused / "metrics.json").read_text())["dispatch_intents"] == 0
        s.check(events)
