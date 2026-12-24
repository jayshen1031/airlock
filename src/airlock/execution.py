"""Durable invocation shared by planned reviews, tests, and explicit writes."""
from __future__ import annotations

import os
import signal
import subprocess
import time
import sys
import tempfile
from contextlib import ExitStack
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
    deadline = started + request.timeout_seconds
    with ExitStack() as stack:
        channel = stack.enter_context(tempfile.TemporaryFile())
        # Present the entire UTF-8 input at offset zero. Neither polling nor a
        # slow reader can interrupt or restart the transfer after a pipe fills.
        prompt = stack.enter_context(tempfile.TemporaryFile())
        prompt.write(request.prompt.encode("utf-8"))
        prompt.seek(0)
        reader, writer = os.pipe()
        stack.callback(os.close, reader)
        live = stack.enter_context(os.fdopen(writer, "wb"))
        owner = [sys.executable, "-I", "-S", str(Path(__file__).with_name("_provider_group.py").resolve()),
                 str(channel.fileno()), str(reader), str(deadline), *command]
        run.check()
        with subprocess.Popen(owner, cwd=request.cwd, start_new_session=True, stdin=prompt,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              pass_fds=(channel.fileno(), reader)) as child:
            out, err, timed_out = _communicate(run, attempt, command, child, deadline, live)
        run.check()
        channel.seek(0)
        status = channel.read().split()
        complete = child.returncode == -signal.SIGKILL and len(status) == 2
        pid, exit_code = map(int, status) if complete else (None, None)
        timed_out = timed_out or (not complete and time.monotonic() >= deadline)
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
        if child.returncode is None:
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                # A stalled owner cannot observe EOF. Its unreaped PID still
                # reserves the session, so it is safe to stop this group.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
