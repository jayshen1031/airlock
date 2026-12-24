import json
import os
import sys

import pytest

from airlock.capabilities import REGISTRY, invoke, register
from airlock.cli import main
from airlock.inventory import PlannedWorkspace, encode
from airlock.journal import Halt, Journal
from airlock.models import Verdict
from airlock.planned import planned_review
from test_inventory import example, git
from test_planned import Synthetic, result


def test_public_registry_composes(tmp_path, capsys):
    registered = {}
    def consume(spec, fn):
        assert set(spec["requires"]) <= registered.keys()
        assert spec["inputs"] and spec["output"] and spec["effect"]
        registered[spec["id"]] = fn
    register(consume)
    assert len(registered) == len(REGISTRY) == 12
    assert main(["capabilities"]) == 0
    assert {s["id"] for s in json.loads(capsys.readouterr().out)} == registered.keys()
    plan = example(tmp_path)
    scope = registered["review.scope.freeze"](PlannedWorkspace(tmp_path), plan)
    assert len(invoke("review.batch.plan", scope, plan)) == 3
    with pytest.raises(ValueError):
        invoke("review.batch.plan", scope, plan, version="2")


def test_cli_subprocess_and_replay(tmp_path, monkeypatch, capsys):
    root = tmp_path / "repo"
    root.mkdir()
    plan = example(root)
    plan.update(author="codex", reviewers={"claude": "synthetic-v1"})
    path = tmp_path / "plan"
    path.write_text(encode(plan))
    binary = tmp_path / "claude"
    binary.write_text("#!" + sys.executable + "\n" + """
import json, sys
from pathlib import Path
assert sys.argv[-2:] == ["--model", "synthetic-v1"]
assert "dontAsk" in sys.argv and "--no-session-persistence" in sys.argv
data = json.load(sys.stdin)
result = {"verdict":"approve", "summary":"checked sources", "findings":[], "reasonable":[]}
if "input" in data:
    out = {"rows":[{"unit":q["id"], "covered":q["covered"], "result":result}
                   for q in data["input"]["questions"]]}
else:
    assert json.loads(Path("inventory.json").read_text())["tests"]["passed"]
    out = dict(data, result=result)
    del out["instruction"]
print(json.dumps({"structured_output":out, "usage":{"input_tokens":50}}))
""")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    args = ["review", "--plan", str(path), "--cwd", str(root)]
    assert main(args) == 0
    run = next((root / ".airlock/runs").iterdir())
    metrics = json.loads((run / "metrics.json").read_text())
    assert metrics["dispatch_intents"] == 4 and metrics["calls"][0]["usage"]["input_tokens"] == 50
    assert main(args + ["--replay", run.name]) == 0
    assert "no new approval" in capsys.readouterr().out
    (run / "review.json").write_text("{}")
    assert main(args + ["--replay", run.name]) != 0


def test_six_units_same_evidence_full_incremental_resume(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    plan = example(root)
    for name in ("source", "register", "dedup", "recovery", "cite", "contract"):
        (root / name).write_text("v1")
    git(root, "add", ".")
    git(root, "commit", "-qm", "synthetic six units")
    plan["base"] = git(root, "rev-parse", "HEAD")
    (root / "source").write_text("v2")
    deps = {"source": [], "register": ["source"], "dedup": ["source"],
            "recovery": [], "cite": ["source"], "contract": ["register", "cite"]}
    plan["units"] = [dict(id=k, question=k, paths=[k], requires=v, history=["H"] if not v else [],
                          requirements=["R"]) for k, v in deps.items()]
    path = tmp_path / "plan"
    path.write_text(encode(plan))
    model = Synthetic()
    def review(**args):
        return planned_review(root, path, {"fake": model}, **args)
    put = Journal.put
    def crash(self, name, value, **options):
        saved = put(self, name, value, **options)
        if "/packet/" in name and len(model.calls) == 3:
            raise KeyboardInterrupt
        return saved
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(Journal, "put", crash)
        review()
    run = next((root / ".airlock/runs").iterdir())
    assert review(resume=run.name)[0].verdict == Verdict.APPROVE
    assert len(set(model.calls)) == len(model.calls) == 7
    (root / "recovery").write_text("v2")
    model.calls.clear()
    _, revised = review(reuse=run.name)
    assert model.calls == ["recovery", "final"]
    (root / "source").write_text("v3")
    model.final = result("reject")
    model.calls.clear()
    incremental, _ = review(reuse=revised.run_id)
    assert set(model.calls) == set(deps) - {"recovery"} | {"final"}
    assert len(model.calls) == 6
    model.calls.clear()
    full, _ = review()
    assert full == incremental and full.verdict == Verdict.REJECT
    assert len(model.calls) == 7
    model.calls.clear()
    def lost(_):
        if len(model.calls) == 4:
            raise KeyboardInterrupt
    model.hook = lost
    before = set(run.parent.iterdir())
    with pytest.raises(KeyboardInterrupt):
        review()
    pending, = set(run.parent.iterdir()) - before
    with pytest.raises(Halt, match="unknown"):
        review(resume=pending.name)
    assert len(model.calls) == 4


def test_rejected_evidence_and_broken_receipt_are_not_transferable(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    plan = example(root)
    path = tmp_path / "plan"
    path.write_text(encode(plan))
    model = Synthetic()
    model.final = result("reject", "low")
    verdict, store = planned_review(root, path, {"fake": model})
    assert verdict.verdict == Verdict.REJECT
    git(root, "commit", "--allow-empty", "-qm", "identity only")
    model.calls.clear()
    with pytest.raises(ValueError, match="rejected evidence"):
        planned_review(root, path, {"fake": model}, reuse=store.run_id)
    (root / "shared").write_text("v3")
    (store.path / "review.json").write_text("{}")
    with pytest.raises(ValueError, match="receipt"):
        planned_review(root, path, {"fake": model}, reuse=store.run_id)
    assert not model.calls
