"""Only concordant, complete provider failures authorize a bounded retry."""
from __future__ import annotations

import json
import re
from enum import Enum


class ProviderErrorKind(str, Enum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"


_DENIALS = (
    ("policy_block", r"flagged for possible cybersecurity risk|policy (?:block|violation)|content.filter"),
    ("authentication", r"authentication|unauthorized|invalid (?:api key|token)|\b401\b"),
    ("permission", r"authorization|permission denied|access denied|forbidden|\b403\b"),
    ("invalid_output", r"invalid json|malformed (?:response|output)|schema"),
    ("timeout", r"timed out|timeout"),
    ("canceled", r"cancel(?:l)?ed"),
)
_HTTP = re.compile(
    r"(?:http(?:/\d(?:\.\d)?)?|(?:response )?status(?: code)?)\s*[:=]?\s*"
    r"(\d{3})(?:\s*:?\s+([a-z ]+))?", re.I,
)
_REASONS = {429: "too many requests", 502: "bad gateway", 503: "service unavailable"}
_CONNECTION = re.compile(
    r"connection (?:aborted|closed|interrupted|refused|reset(?: by peer)?|terminated)|"
    r"broken pipe(?: while reading response)?|stream disconnected|remote end closed|"
    r"server disconnected|network connection was lost", re.I,
)


def _signal(text):
    """Consume the entire diagnostic. An unexplained suffix vetoes retries."""
    diagnostic = text.removeprefix("ERROR:").strip()
    if _CONNECTION.fullmatch(diagnostic):
        return "connection_interrupted"
    match = _HTTP.fullmatch(diagnostic)
    if match:
        status = int(match[1])
        if status in _REASONS and (not match[2] or match[2].lower() == _REASONS[status]):
            return f"http_{status}"
    return None


def classify_provider_error(error: BaseException) -> tuple[ProviderErrorKind, str]:
    from airlock.adapters.base import ProviderError

    permanent = ProviderErrorKind.PERMANENT
    unknown = permanent, "unclassified"
    if not isinstance(error, ProviderError):
        return unknown
    evidence = error.evidence
    for key, label in (("timed_out", "timeout"), ("canceled", "canceled"),
                       ("mutated", "workspace_mutation"), ("outcome_unknown", "outcome_unknown")):
        if evidence.get(key) is True:
            return permanent, label
    kind = evidence.get("category")
    if kind is not None and kind not in ("transport", "http"):
        return permanent, kind if isinstance(kind, str) and kind in dict(_DENIALS) else "unclassified"

    # Ordinary output never supplies a positive retry signal. A service
    # envelope can give a more precise permanent reason.
    output = evidence.get("output")
    if output:
        try:
            envelope = json.loads(output)
        except (TypeError, ValueError, RecursionError):
            return unknown
        if (isinstance(envelope, dict) and envelope.get("type") == "result"
                and envelope.get("is_error") is True and envelope.get("terminal_reason") == "api_error"):
            code = envelope.get("api_error_status")
            if code == 401:
                return permanent, "authentication"
            if code == 403:
                return permanent, "permission"
        return unknown

    code = evidence.get("exit_code")
    if "exit_code" in evidence and (type(code) is not int or code <= 0):
        return unknown
    status = evidence.get("http_status")
    if "http_status" in evidence and (type(status) is not int or status not in _REASONS):
        if type(status) is int:
            return permanent, {401: "authentication", 403: "permission"}.get(status, "unclassified")
        return unknown

    # Strip only the known adapter prefix, leaving every diagnostic subject
    # to the same full-message check. Never scan argv or the task body.
    command = evidence.get("command")
    prefix = f"{command[0]} exited with {code}: " if isinstance(command, (list, tuple)) and command else ""
    messages = set()
    for field in (str(error), evidence.get("stderr", ""), evidence.get("error", "")):
        if not isinstance(field, str):
            return unknown
        value = field.removeprefix(prefix).strip()
        if value and value not in ("provider failed", "failed"):
            messages.add(value)
    for label, pattern in _DENIALS:
        if any(re.search(pattern, message, re.I) for message in messages):
            return permanent, label
    signals = {_signal(text) for text in messages}
    if status is not None:
        signals.add(f"http_{status}")
    if len(signals) != 1 or None in signals:
        return unknown
    return ProviderErrorKind.TRANSIENT, signals.pop()
