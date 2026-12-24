"""Only the two approval blockers from review seven. All providers are synthetic."""
import json
import sys

import pytest

from airlock.cli import main
from airlock.inventory import encode
from airlock.models import Verdict
from airlock.planned_provider import output
from airlock.schema import parse_review_json
from test_inventory import git
from test_planned import result
from test_review_acceptance import Scenario, executable


@pytest.mark.parametrize("change", ["create", "modify", "cache"])
def test_ignored_gate_input(tmp_path, change):
    s = Scenario(tmp_path)
    s.mode.write_text("packet")
    (s.root / ".git/info/exclude").write_text("policy.py\n__pycache__/\n")
    if change != "create":
        (s.root / "policy.py").write_text("original")
    # The gate really consumes the ignored input. Observe reruns outside
    # the candidate rather than relying on the final verdict alone.
    events = tmp_path / "gate-reads"
    program = f"""from pathlib import Path
source = Path('policy.py')
with Path({str(events)!r}).open('a') as f:
    print(source.read_text() if source.exists() else 'absent', file=f)
"""
    (s.root / ".airlock/config.toml").write_text(
        "[gates.tests]\ncommand=" + json.dumps([sys.executable, "-c", program]) + "\n")
    git(s.root, "add", ".airlock/config.toml")
    git(s.root, "commit", "-qm", "synthetic gate input")
    s.plan.write_text(encode(dict(json.loads(s.plan.read_text()), base=git(s.root, "rev-parse", "HEAD"))))
    target = "__pycache__/cache.pyc" if change == "cache" else "policy.py"
    executable(tmp_path / "codex", f"""from pathlib import Path
with Path({str(s.events)!r}).open('a') as events:
    print('writer', file=events)
Path('read').write_text('planned edit')
target = Path({target!r})
target.parent.mkdir(exist_ok=True)
target.write_text('changed')
Path({str(s.mode)!r}).write_text('approve')
""")
    if change == "cache":
        run = s.run(0)
        assert json.loads((run / "review.json").read_text())["result"]["verdict"] == "approve"
        assert events.read_text().splitlines() == ["original", "original"]
    else:
        run = s.run(2)
        assert s.run(2, "--resume", run.name) == run
        assert events.read_text().splitlines() == ["absent" if change == "create" else "original"]
        assert s.events.read_text().splitlines() == ["packet", "writer"]
        assert not (run / "review.json").exists()
        calls = json.loads((run / "metrics.json").read_text())["calls"]
        assert calls[-1]["error"] == "workspace_mutation"
        assert (s.root / "policy.py").read_text() == "changed"
    assert (s.root / "read").read_text() == "planned edit"


@pytest.mark.parametrize("verb", ["review", "repair"])
@pytest.mark.parametrize("field", ["structured_output", "result"])
def test_legacy_error_envelope(tmp_path, monkeypatch, verb, field):
    s = Scenario(tmp_path)
    monkeypatch.setenv("PATH", s.env["PATH"])
    envelope = {"type": "result", "is_error": True, "subtype": "error",
                field: result() if field == "structured_output" else encode(result())}
    raw = encode(envelope)
    with pytest.raises(ValueError):
        output({"output": raw})
    executable(tmp_path / "claude", f"print({raw!r})")
    args = [verb, "--cwd", str(s.root), "--task", "check", "--reviewer", "claude"]
    if verb == "repair":
        args.extend(["--writer", "codex"])
    code = main(args)
    s.check([])
    assert code == 2
    receipts = list(s.runs.glob("*/review.json"))
    assert len(receipts) == 1 and json.loads(receipts[0].read_text())["verdict"] == "blocked"
    assert all(json.loads(p.read_text())["status"] == "blocked" for p in s.runs.glob("*/state.json"))
    envelope.update(is_error=False, subtype="success")
    assert parse_review_json(encode(envelope)).verdict is Verdict.APPROVE
