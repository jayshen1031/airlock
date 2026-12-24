"""The ten independent review findings on 52d6cc2, all using synthetic data."""
import json
import os
import subprocess
import sys
import time

import pytest

from airlock.adapters.base import ProviderError
from airlock.execution import execute, run_child
from airlock.inventory import PlannedWorkspace, encode, freeze
from airlock.journal import Halt, cancel, lease
from airlock.models import AgentRequest, Verdict
from airlock.provider_errors import ProviderErrorKind, classify_provider_error
from airlock.review import review_repository
from airlock.run_store import RunStore
from test_inventory import example, git
from test_planned import Synthetic, case, result


def test_no_rejected_unit_resampling(case):
    root, _, reviewer, review = case
    def reject_other(value):
        if "rows" in value and value["rows"][0]["unit"] == "other":
            value["rows"][0]["result"] = result("reject")
    reviewer.hook = reject_other
    first, store = review()
    assert first.verdict == Verdict.REJECT
    reviewer.hook = None
    reviewer.calls.clear()
    (root / "shared").write_text("unrelated change")
    with pytest.raises(Halt, match="rejected"):
        review(reuse=store.run_id)
    assert not reviewer.calls
    (root / "other").write_text("fixed")
    assert review(reuse=store.run_id)[0].verdict == Verdict.APPROVE


@pytest.mark.parametrize("evidence", [
    {"stderr": "ERROR: HTTP 503\npermission denied"},
    {"stderr": "HTTP 503", "output": encode(result("reject"))},
    {"stderr": "ERROR: HTTP 503\nERROR: HTTP 401"},
    {"stderr": "HTTP 429", "output": "incomplete result"},
    {"http_status": 503, "stderr": "unexpected error"},
])
def test_ambiguous_transport_does_not_repeat(tmp_path, evidence):
    failure = ProviderError("failed", evidence)
    assert classify_provider_error(failure)[0] == ProviderErrorKind.PERMANENT
    example(tmp_path)
    class Provider:
        executable = "synthetic"
        calls = 0
        def run(self, request):
            self.calls += 1
            raise failure
    provider = Provider()
    verdict, _ = review_repository(tmp_path, "check", provider, sleep=lambda _: None)
    assert verdict.verdict == Verdict.BLOCKED and provider.calls == 1
    with lease(RunStore(tmp_path), create=True) as run, pytest.raises(Halt):
        execute(run, "call", {}, provider.run, lambda: None, retry=True, sleep=lambda _: None)
    assert provider.calls == 2


@pytest.mark.parametrize("ignored", [False, True])
def test_recreated_index_deletion(tmp_path, ignored):
    plan = example(tmp_path)
    git(tmp_path, "rm", "--cached", "other")
    if ignored:
        (tmp_path / ".git/info/exclude").write_text("other\n")
    with pytest.raises(ValueError, match="staged"):
        freeze(PlannedWorkspace(tmp_path), plan)


def test_test_failure_evidence_and_truncation(case):
    root, path, reviewer, review = case
    config = root / ".airlock/config.toml"
    plan = json.loads(path.read_text())
    plan["units"][0]["paths"].append(".airlock/config.toml")
    path.write_text(encode(plan))
    class Writer(Synthetic):
        def invoke(self, run, key, request):
            self.prompt = request.prompt
            return super().invoke(run, key, request)
    writer = Writer("writer")
    original = config.read_text()
    config.write_text(original.replace("print(42)", "print('test failed unexpectedly');exit(1)"))
    assert review(writer=writer, max_iterations=1)[0].verdict == Verdict.REJECT
    assert "test failed unexpectedly" in writer.prompt and not reviewer.calls
    config.write_text(original.replace("print(42)", "print('x'*50000);exit(1)"))
    verdict, store = review(writer=writer)
    assert verdict.verdict is Verdict.BLOCKED
    assert json.loads((store.path / "review.json").read_text())["result"]["verdict"] == "blocked"
    assert writer.calls == ["writer"]


@pytest.mark.parametrize("which", ["rows", "checked"])
def test_incomplete_planned_schema(case, which):
    _, _, reviewer, review = case
    def malformed(value):
        if which in value:
            target = value["rows"][0] if which == "rows" else value
            del target["result"]["reasonable"]
    reviewer.hook = malformed
    verdict, _ = review()
    assert verdict.verdict == Verdict.BLOCKED and "schema" in verdict.summary


def test_cancellation_after_launcher_exit(tmp_path):
    example(tmp_path)
    store = RunStore(tmp_path)
    child_script = "import time,pathlib;time.sleep(1);pathlib.Path('late').touch()"
    launcher = ("import subprocess,sys,pathlib;"
                f"subprocess.Popen([sys.executable,'-c',{child_script!r}]);"
                "pathlib.Path('started').touch()")
    with lease(store, create=True) as run:
        check = run.check
        def interrupt():
            if (tmp_path / "started").exists():
                time.sleep(.1)
                cancel(tmp_path, store.run_id)
            check()
        run.check = interrupt
        with pytest.raises(Halt, match="canceled"):
            run_child(run, "writer", AgentRequest("", tmp_path, None, 5),
                      [sys.executable, "-c", launcher])
    time.sleep(1.1)
    assert not (tmp_path / "late").exists()


def test_oversize_writer_not_dispatched(case):
    root, _, reviewer, review = case
    reviewer.final = result("reject")
    reviewer.final["summary"] = "x" * 100001
    writer = Synthetic("writer")
    with pytest.raises(ValueError, match="budget"):
        review(writer=writer)
    assert not writer.calls


def test_removed_addition_repair_and_resume(case):
    root, path, reviewer, review = case
    plan = json.loads(path.read_text())
    plan["units"][-1]["paths"].append("extra")
    path.write_text(encode(plan))
    with pytest.raises(ValueError, match="missing evidence"):
        review()
    (root / "extra").write_text("remove this")
    reviewer.final = result("reject")
    class Writer(Synthetic):
        def invoke(self, run, key, request):
            self.calls.append("writer")
            (root / "extra").unlink()
            reviewer.final = result()
            return {"exit_code": 0, "timed_out": False, "output": "removed"}
    writer = Writer("writer")
    verdict, store = review(writer=writer)
    assert verdict.verdict == Verdict.APPROVE
    assert reviewer.inventories[-1]["files"]["extra"]["removed_addition"]
    assert review(writer=writer, resume=store.run_id)[0] == verdict
    assert review(writer=writer, replay=store.run_id)[0] == verdict
    assert writer.calls == ["writer"]


def test_legacy_cli_import_without_fcntl():
    code = """import sys
sys.modules['fcntl'] = None
from airlock import cli
from pathlib import Path
from airlock.models import ReviewResult,Verdict
from types import SimpleNamespace
cli.review_repository=lambda **kw:(ReviewResult(Verdict.APPROVE,'ok'),SimpleNamespace(artifact_path=Path.cwd()))
assert cli.main(['review','--reviewer','codex'])==0
"""
    subprocess.run([sys.executable, "-c", code], check=True,
                   env={**os.environ, "PYTHONPATH": os.path.abspath("src")})


def test_nested_cancel(tmp_path):
    example(tmp_path)
    nested = tmp_path / "nested"
    nested.mkdir()
    store = RunStore(tmp_path)
    with lease(store, create=True) as run:
        cancel(nested, store.run_id)
        with pytest.raises(Halt, match="canceled"):
            run.check()


def test_conflicting_status_and_structured_denial():
    denied = encode({"type": "result", "terminal_reason": "api_error",
                     "api_error_status": 403, "is_error": True})
    permanent = ProviderErrorKind.PERMANENT
    assert classify_provider_error(ProviderError("cli", {"output": denied})) == (permanent, "permission")
    conflict = ProviderError("failed", {"stderr": "HTTP 503 after HTTP 400"})
    assert classify_provider_error(conflict)[0] == permanent
