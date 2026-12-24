"""Durable invocation shared by planned reviews, tests, and explicit writes."""
from __future__ import annotations

import subprocess
import time
import tempfile

from .adapters.base import ProviderError
from .inventory import digest
from .owned_process import owned_process
from .journal import Halt, InvalidRecord, commit, restore
from .provider_errors import ProviderErrorKind, classify_provider_error


def execute(run, key, request, call, guard, *, after=None, retry=False, sleep=time.sleep):
    """guard() checks the *live* identity. Never retry a write or an unknown dispatch."""
    previous = None
    for number in range(1, 4):
        attempt = f"{key}/{number}"
        intent = {"request": request, "previous": previous, "attempt": number}
        outcome = restore(run, attempt, intent)
        if outcome is None:
            if number > 1:
                sleep(2 ** (number - 2))
            guard()
            run.put(attempt + "/intent", intent)
            try:
                value = call(attempt)
            except ProviderError as exc:
                kind, reason = classify_provider_error(exc)
                outcome = {"error": reason, "retryable": kind is ProviderErrorKind.TRANSIENT,
                           "evidence": exc.evidence}
            else:
                outcome = {"value": value}
            run.verify()
            try:
                (after or guard)()
            except (ValueError, RuntimeError, OSError, Halt):
                outcome = {"error": "workspace_or_binding_changed", "retryable": False,
                           "evidence": outcome}
            try:
                outcome = run.put(attempt + "/response", outcome)
            except InvalidRecord:
                outcome = run.put(attempt + "/response", {
                    "error": "invalid_call_evidence", "retryable": False,
                    "evidence": {"outcome_unknown": True},
                })
            commit(run, attempt, intent, outcome)
        if "value" in outcome:
            return outcome["value"]
        if not retry or not outcome["retryable"] or number == 3:
            raise Halt(f"{attempt}: {outcome['error']}")
        previous = digest(outcome)


def run_child(run, attempt, request, command, *, launch=None):
    """Own one child process group. An external cancel never acts on a persisted PID."""
    started = time.monotonic()
    run.check()
    deadline = started + request.timeout_seconds
    with tempfile.TemporaryFile() as prompt:
        # Complete UTF-8 input, independent of polling or a slow reader.
        prompt.write(request.prompt.encode("utf-8"))
        prompt.seek(0)
        run.check()
        with owned_process(command, request.cwd, deadline, stdin=prompt, launch=launch, permit=run.launch) as owner:
            out, err, timed_out = _communicate(run, attempt, command, owner.process, deadline, owner.live)
            run.check()
            pid, exit_code, expired = owner.status()
            timed_out = timed_out or expired
    evidence = {"command": command, "pid": pid, "exit_code": exit_code,
                "duration_seconds": time.monotonic() - started, "timed_out": timed_out,
                "outcome_unknown": exit_code is None or timed_out}
    try:
        evidence.update(output=out.decode("utf-8"), stderr=err.decode("utf-8"))
    except UnicodeDecodeError:
        # Retain diagnostic text but never treat a lossy decode as a result.
        evidence.update(invalid_encoding=True, output=out.decode(errors="replace"),
                        stderr=err.decode(errors="replace"))
    if timed_out or exit_code != 0:
        raise ProviderError("provider failed", evidence)
    return evidence


def _communicate(run, attempt, command, child, deadline, live):
    # Closing the control channel requests cleanup from the session leader.
    # Only that leader signals its group, including at the shared deadline.
    try:
        run.put(attempt + "/child", {"pid": child.pid, "command": command,
                                     "owner": run.token, "started": time.time()})
        while True:
            run.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                live.close()
                try:
                    out, err = child.communicate(timeout=1)
                except subprocess.TimeoutExpired as exc:
                    out, err = exc.output or b"", exc.stderr or b""
                return out, err, True
            try:
                out, err = child.communicate(timeout=min(remaining, 0.2))
                return out, err, False
            except subprocess.TimeoutExpired:
                continue
    finally:
        live.close()
