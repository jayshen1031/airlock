"""Pure eligibility checks shared by capture, execution, recovery and review."""
from __future__ import annotations

import math

from .adapters.base import ProviderError

MAX_CAPTURE_CHARS = 20_000
_TEST = {"command", "exit_code", "duration_seconds", "stdout", "stderr",
         "timed_out", "error", "output_truncated", "passed"}
_FLAGS = {"outcome_unknown", "canceled", "mutated", "invalid_encoding"}
_PROVIDER = _FLAGS | {"command", "exit_code", "duration_seconds", "output", "stderr",
                      "timed_out", "error", "pid"}


def _text(value):
    if type(value) is not str:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _command(argv):
    return type(argv) is list and bool(argv) and all(_text(s) and s and "\0" not in s for s in argv)


def _duration(value):
    return (type(value) in (int, float) and value >= 0
            and (type(value) is int or math.isfinite(value)))


def verify_outcome(evidence, *, operation="call"):
    """Check transport completion. A valid result can still be a rejection."""
    if operation == "writer":
        if (type(evidence) is not dict or set(evidence) != {"next", "evidence"}
                or type(evidence["next"]) is not dict):
            return "invalid"
        evidence = evidence["evidence"]
    elif operation != "call":
        return "invalid"
    if type(evidence) is not dict or not evidence.keys() <= _PROVIDER:
        return "invalid"
    if evidence.get("outcome_unknown") is True or evidence.get("timed_out") is True:
        return "unknown"
    if (type(evidence.get("exit_code")) is not int or evidence.get("timed_out") is not False
            or any(evidence.get(k, False) is not False for k in _FLAGS)
            or not _text(evidence.get("output")) or not _text(evidence.get("stderr", ""))
            or not _duration(evidence.get("duration_seconds", 0))
            or ("command" in evidence and not _command(evidence["command"]))
            or ("pid" in evidence and (type(evidence["pid"]) is not int or evidence["pid"] <= 0))):
        return "invalid"
    if evidence["exit_code"] != 0 or evidence.get("error") is not None:
        return "failed"
    return "complete"


def verify_test(evidence, command):
    """Only an intact, normally exited nonzero test is a repairable failure."""
    if type(evidence) is not dict or evidence.keys() != _TEST:
        return "blocked"
    code = evidence["exit_code"]
    if (type(code) is not int or code < 0 or evidence["passed"] is not (code == 0)
            or evidence["timed_out"] is not False or evidence["error"] is not None
            or evidence["output_truncated"] is not False or not _duration(evidence["duration_seconds"])
            or not _command(evidence["command"]) or type(command) not in (tuple, list)
            or evidence["command"] != list(command)
            or any(not _text(evidence[k]) or len(evidence[k]) > MAX_CAPTURE_CHARS
                   for k in ("stdout", "stderr"))):
        return "blocked"
    return "passed" if code == 0 else "failed"


def run_adapter(adapter, request):
    """Legacy adapters return AgentResult or raise, never a journal receipt."""
    result = adapter.run(request)
    data = {"timed_out": False, **vars(result)}
    if type(data.get("command")) is tuple:
        data["command"] = list(data["command"])
    if verify_outcome(data) != "complete":
        raise ProviderError("invalid adapter outcome", {"outcome_unknown": True})
    return result
