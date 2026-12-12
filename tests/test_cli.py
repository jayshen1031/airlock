from pathlib import Path

import pytest

from airlock import cli
from airlock.models import ReviewResult, Verdict


class Store:
    path = Path("/tmp/airlock-test-run")
    artifact_path = path


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (Verdict.APPROVE, cli.EXIT_APPROVED),
        (Verdict.REJECT, cli.EXIT_REJECTED),
        (Verdict.BLOCKED, cli.EXIT_BLOCKED),
    ],
)
def test_cli_exit_codes(monkeypatch, verdict: Verdict, expected: int) -> None:
    findings = ()
    if verdict is Verdict.REJECT:
        from airlock.models import Finding, Severity

        findings = (Finding(Severity.HIGH, "broken"),)
    monkeypatch.setattr(
        cli,
        "review_repository",
        lambda **kwargs: (ReviewResult(verdict, "summary", findings), Store()),
    )
    assert cli.main(["review", "--reviewer", "codex"]) == expected


def test_cli_prints_recovery_artifact(monkeypatch, capsys, tmp_path: Path) -> None:
    recovery = tmp_path / ".airlock-recovery-random.json"

    class RecoveryStore:
        artifact_path = recovery

    monkeypatch.setattr(
        cli,
        "review_repository",
        lambda **kwargs: (
            ReviewResult(Verdict.BLOCKED, "recovered"),
            RecoveryStore(),
        ),
    )
    assert cli.main(["review", "--reviewer", "codex"]) == cli.EXIT_BLOCKED
    assert f"Artifacts: {recovery}" in capsys.readouterr().out


@pytest.mark.parametrize(("writer", "peer"), [("codex", "agy"), ("agy", "codex")])
@pytest.mark.parametrize("explicit", [True, False])
def test_cli_repair_routes_writer_and_reviewer(monkeypatch, writer, peer, explicit) -> None:
    captured = {}

    def fake_repair(**kwargs):
        captured.update(kwargs)
        return ReviewResult(Verdict.APPROVE, "clean"), Store()

    monkeypatch.setattr(cli, "repair_repository", fake_repair)
    assert (
        cli.main(
            [
                "repair",
                "--writer", writer,
                *(["--reviewer", peer] if explicit else []),
                "--task",
                "fix it",
                "--max-iterations",
                "2",
            ]
        )
        == cli.EXIT_APPROVED
    )
    assert captured["writer"].executable == writer
    assert captured["reviewer"].executable == peer
    assert captured["max_iterations"] == 2

@pytest.mark.parametrize(("writer", "peer"), [("codex", "agy"), ("agy", "codex")])
def test_review_known_author_runs_only_peer_without_repair(monkeypatch, writer, peer):
    calls = []
    def review(**kwargs):
        calls.append(kwargs["adapter"].executable)
        return ReviewResult(Verdict.BLOCKED, "peer unavailable"), Store()

    monkeypatch.setattr(cli, "review_repository", review)
    assert cli.main(["review", "--writer", writer]) == cli.EXIT_BLOCKED
    assert calls == [peer]


@pytest.mark.parametrize("args", [
    ["review", "--writer", "claude"],
    ["review", "--writer", "agy", "--reviewer", "agy"],
    ["repair", "--writer", "claude", "--task", "repair"],
    ["repair", "--writer", "agy", "--reviewer", "claude", "--task", "repair"],
])
def test_cross_review_rejects_incompatible_roles(args):
    with pytest.raises(SystemExit):
        cli.main(args)
