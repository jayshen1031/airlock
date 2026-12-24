import copy
import subprocess
import sys

import pytest

from airlock.coverage import obligations, verify_coverage
from airlock.inventory import PlannedWorkspace, digest, freeze, strict_json
from airlock.provider_errors import ProviderErrorKind, classify_provider_error
from airlock.adapters.base import ProviderError


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root).decode().strip()


def example(root):
    git(root, "init", "-q")
    git(root, "config", "user.name", "Synthetic")
    git(root, "config", "user.email", "synthetic@example.invalid")
    (root / ".airlock").mkdir()
    (root / ".airlock/config.toml").write_text(
        f'[gates.tests]\ncommand=["{sys.executable}", "-c", "print(42)"]\n')
    for name in ("shared", "read", "other"):
        (root / name).write_text("old")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    (root / "shared").write_text("changed")
    return dict(version=1, base=git(root, "rev-parse", "HEAD"), task="synthetic task",
                author="writer", reviewers={"fake": "model-A"}, policy="v1", grant="scope-1",
                batch_bytes=100000, requirements={"R": "keep data"}, history={"H": "old issue"},
                units=[dict(id=p, paths=[p], question="Check " + p, requirements=["R"],
                            history=["H"] if p == "shared" else [],
                            requires=["shared"] if p == "read" else []) for p in ("shared", "read", "other")])


@pytest.mark.parametrize("fault", ["missing", "duplicate", "extra", "stale", "history", "failed", "conflict"])
def test_reconcile_exact_sets(tmp_path, fault):
    plan = example(tmp_path)
    plan["reviewers"]["second"] = "v1"
    scope = freeze(PlannedWorkspace(tmp_path), plan)
    test = dict(command=list(scope.test.command), passed=True, exit_code=0, timed_out=False,
                error=None, duration_seconds=0.1, stdout="42", stderr="", output_truncated=False)
    rows = [dict(candidate=scope.candidate, reviewer=r, unit=u["id"], covered=obligations(u),
                 test=digest(test), result=dict(verdict="approve", summary="ok", findings=[], reasonable=[]))
            for r in plan["reviewers"] for u in plan["units"]]
    assert len(verify_coverage(scope, plan, rows, test)["required"]) == 6
    if fault == "missing":
        rows.pop()
    elif fault == "duplicate":
        rows[2] = copy.deepcopy(rows[0])
    elif fault == "extra":
        rows[0]["unit"] = "foreign"
    elif fault == "stale":
        rows[0]["candidate"] = "other"
    elif fault == "history":
        rows[0]["covered"].remove("history/H")
    elif fault == "failed":
        test["exit_code"] = 1
    else:
        rows[-1]["result"]["verdict"] = "blocked"
    with pytest.raises(ValueError):
        verify_coverage(scope, plan, rows, test)


def test_freeze_inventory(tmp_path):
    plan = example(tmp_path)
    ws = PlannedWorkspace(tmp_path)
    (tmp_path / "other").unlink()
    git(tmp_path, "add", "-u")
    assert freeze(ws, plan).identity["changes"] == ["other", "shared"]
    (tmp_path / "new").write_text("untracked")
    with pytest.raises(ValueError, match="missing changes"):
        freeze(ws, plan)
    plan["units"][0]["paths"].append("new")
    assert freeze(ws, plan).evidence["new"]["before"] is None
    (tmp_path / "new").write_bytes(b"\0binary")
    with pytest.raises(ValueError, match="binary"):
        freeze(ws, plan)
    (tmp_path / "new").unlink()
    (tmp_path / "new").symlink_to("read")
    with pytest.raises(ValueError, match="linked"):
        freeze(ws, plan)


def test_inventory_rejects_cycles_and_unmapped_history(tmp_path):
    plan = example(tmp_path)
    ws = PlannedWorkspace(tmp_path)
    plan["units"][0]["requires"] = ["read"]
    with pytest.raises(ValueError, match="cyclic"):
        freeze(ws, plan)
    plan["history"]["missing"] = "old refusal"
    with pytest.raises(ValueError, match="unmapped"):
        freeze(ws, plan)
    with pytest.raises(ValueError, match="duplicate"):
        strict_json('{"x":0,"x":1}')


@pytest.mark.parametrize(("data", "reason"), [
    ({"stderr": "some schema text\nERROR: This content was flagged for possible cybersecurity risk.\ntokens used\n10"}, "policy_block"),
    ({"stderr": "reviewing file\nsource says HTTP 503"}, "unclassified"),
    ({"output": "HTTP 429"}, "unclassified"),
    ({"category": "permission", "http_status": 503}, "permission"),
    ({"http_status": 401}, "authentication"),
    ({"stderr": "HTTP 503 permission denied"}, "permission"),
    ({"canceled": True}, "canceled"),
    ({"timed_out": True}, "timeout"),
    ({"outcome_unknown": True, "http_status": 429}, "outcome_unknown"),
])
def test_error_categories(data, reason):
    assert classify_provider_error(ProviderError("synthetic", data)) == (ProviderErrorKind.PERMANENT, reason)
