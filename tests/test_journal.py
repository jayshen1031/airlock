import sqlite3
import sys

import pytest

from airlock.adapters.base import ProviderError
from airlock.batching import plan_batches, resolve_impact
from airlock.execution import execute, run_child
from airlock.inventory import PlannedWorkspace, freeze, strict_json
from airlock.journal import Halt, cancel, lease, restore
from airlock.models import AgentRequest
from airlock.provider_errors import classify_provider_error
from airlock.run_store import RunStore
from test_inventory import example, git


def test_journal_handoff_and_response_gap(tmp_path):
    store = RunStore(tmp_path)
    with lease(store, create=True) as run:
        with pytest.raises(Halt, match="active"):
            with lease(store):
                pytest.fail()
        run.put("x/intent", {"input": 1})
        run.put("x/response", {"output": 2})
        run.put("y/intent", {})
    with lease(RunStore(tmp_path, resume=store.run_id)) as run:
        assert restore(run, "x", {"input": 1}) == {"output": 2}
        with pytest.raises(Halt, match="unknown"):
            restore(run, "y", {})
        with pytest.raises(ValueError, match="identity"):
            restore(run, "x", {})
        run.conn.execute("UPDATE owner SET token='new'")
        run.conn.commit()
        with pytest.raises(ValueError, match="stale"):
            run.put("a", {})
    with lease(store, readonly=True) as run:
        assert restore(run, "x", {"input": 1}) == {"output": 2}
        with pytest.raises(ValueError, match="replay"):
            restore(run, "z", {})
    with sqlite3.connect(store.path / "journal.sqlite3") as conn:
        conn.execute("UPDATE log SET body='{}' WHERE seq=2")
    with pytest.raises(ValueError, match="invalid checkpoint"):
        with lease(store):
            pytest.fail()


def test_attempt_budget_survives_restart_and_cancel(tmp_path):
    git(tmp_path, "init", "-q")
    store = RunStore(tmp_path)
    calls = []
    def failed(key):
        calls.append(key)
        raise ProviderError("failed", {"http_status": 503})
    def interrupt(_):
        raise KeyboardInterrupt
    with lease(store, create=True) as run, pytest.raises(KeyboardInterrupt):
        execute(run, "unit", {}, failed, lambda: None, retry=True, sleep=interrupt)
    with lease(store) as run:
        with pytest.raises(Halt, match="http_503"):
            execute(run, "unit", {}, failed, lambda: None, retry=True, sleep=lambda _: None)
        assert calls == ["unit/1", "unit/2", "unit/3"]
        with pytest.raises(Halt):
            execute(run, "write", {}, failed, lambda: None)
        assert calls[-1] == "write/1"
        cancel(tmp_path, store.run_id)
        with pytest.raises(Halt, match="canceled"):
            run.put("later", {})
    with pytest.raises(Halt, match="canceled"):
        with lease(store):
            pytest.fail()


def test_transport_child_and_policy(tmp_path):
    with lease(RunStore(tmp_path), create=True) as run:
        request = AgentRequest("hello", tmp_path, None, 3)
        command = [sys.executable, "-c", "print(input())"]
        assert run_child(run, "ok", request, command)["output"] == "hello\n"
        assert run.records["ok/child"]["pid"] > 0
        with pytest.raises(ProviderError) as error:
            run_child(run, "bad", AgentRequest("", tmp_path, None, .05),
                      [sys.executable, "-c", "import time;time.sleep(5)"])
        assert classify_provider_error(error.value)[1] == "timeout"
    error = ProviderError("failed", {"stderr": "ERROR: policy block\nERROR: HTTP 503"})
    assert classify_provider_error(error)[1] == "policy_block"


def test_joint_budget_and_transitive_inputs(tmp_path):
    plan = example(tmp_path)
    scope = freeze(PlannedWorkspace(tmp_path), plan)
    batches = plan_batches(scope, plan)
    assert len(batches) == 3
    assert set(strict_json(batches[-1])["input"]["files"]) == {"shared", "read"}
    (tmp_path / "shared").write_text("updated")
    changed = plan_batches(freeze(PlannedWorkspace(tmp_path), plan), plan)
    impacts = resolve_impact(dict(enumerate(batches)), dict(enumerate(changed)))
    assert list(impacts.values()).count("reuse") == 1
    plan["batch_bytes"] = 200
    with pytest.raises(ValueError, match="budget"):
        plan_batches(scope, plan)
