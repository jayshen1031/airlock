"""Durable invocation shared by planned reviews, tests, and explicit writes."""
from __future__ import annotations

import os
import signal
import subprocess
import time
import sys
import tempfile
from pathlib import Path

from .adapters.base import ProviderError
from .inventory import digest, require
from .journal import Halt, commit, restore
from .provider_errors import ProviderErrorKind, classify_provider_error


def execute(run, key, request, call, guard, *, retry=False, sleep=time.sleep):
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
                guard()
            except (ValueError, RuntimeError, OSError, Halt):
                outcome = {"error": "workspace_or_binding_changed", "retryable": False,
                           "evidence": outcome}
            run.put(attempt + "/response", outcome)
            commit(run, attempt, intent, outcome)
        if "value" in outcome:
            return outcome["value"]
        if not retry or not outcome["retryable"] or number == 3:
            raise Halt(f"{attempt}: {outcome['error']}")
        previous = digest(outcome)


def run_child(run, attempt, request, command):
    """Own one child process group. An external cancel never acts on a persisted PID."""
    started = time.monotonic()
    run.check()
    with tempfile.TemporaryFile() as channel:
        owner = [sys.executable, "-I", "-S", str(Path(__file__).with_name("_provider_group.py").resolve()),
                 str(channel.fileno()), *command]
        with subprocess.Popen(owner, cwd=request.cwd, start_new_session=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              pass_fds=(channel.fileno(),)) as child:
            out, err, timed_out = _communicate(run, attempt, request, command, child, started)
        run.check()
        channel.seek(0)
        status = channel.read().split()
        complete = child.returncode == -signal.SIGKILL and len(status) == 2
        pid, exit_code = map(int, status) if complete else (None, None)
    evidence = {"command": command, "pid": pid, "exit_code": exit_code,
                "duration_seconds": time.monotonic() - started, "timed_out": timed_out,
                "outcome_unknown": not complete,
                "output": out.decode(errors="replace"), "stderr": err.decode(errors="replace")}
    if timed_out or exit_code != 0:
        raise ProviderError("provider failed", evidence)
    if request.schema_path is not None:
        try:
            out.decode()
        except UnicodeDecodeError:
            evidence["invalid_encoding"] = True
    return evidence


def _communicate(run, attempt, request, command, child, started):
    timed_out = False
    try:
        run.put(attempt + "/child", {"pid": child.pid, "command": command,
                                     "owner": run.token, "started": time.time()})
        data = request.prompt.encode()
        while True:
            run.check()
            remaining = request.timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                timed_out = True
                os.killpg(child.pid, signal.SIGKILL)
                out, err = child.communicate()
                break
            try:
                out, err = child.communicate(data, timeout=min(remaining, 0.2))
                break
            except subprocess.TimeoutExpired:
                data = None
    finally:
        # Do not reap the session leader before signaling. While our own child
        # is unreaped its PID cannot be recycled, even if a launcher exited
        # and only a descendant is keeping the output pipe open.
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
    return out, err, timed_out
