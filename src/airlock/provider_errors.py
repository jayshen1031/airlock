"""Only explicit provider failures can authorize a bounded transport retry."""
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
_STATUS = re.compile(r"(?:http(?:/\d(?:\.\d)?)?|(?:response )?status(?: code)?)\s*[:=]?\s*(\d{3})\b", re.I)
_CONNECTION = re.compile(
    r"(?:connection (?:aborted|closed|interrupted|refused|reset|terminated)|"
    r"broken pipe|stream disconnected|remote end closed|server disconnected|"
    r"network connection was lost)\b", re.I,
)


def classify_provider_error(error: BaseException) -> tuple[ProviderErrorKind, str]:
    from airlock.adapters.base import ProviderError

    permanent = ProviderErrorKind.PERMANENT
    if not isinstance(error, ProviderError):
        return permanent, "unclassified"
    evidence = error.evidence
    for key, label in (("timed_out", "timeout"), ("canceled", "canceled"),
                       ("mutated", "workspace_mutation")):
        if evidence.get(key) is True:
            return permanent, label
    # Never scan arbitrary stdout, task bodies or echoed commands for retry signals.
    # A CLI diagnostic can end in counters or hooks after its final ERROR line.
    stderr = str(evidence.get("stderr", ""))
    diagnostics = [m.strip() for m in re.findall(r"^ERROR:\s*(.+)$", stderr, re.M)]
    if diagnostics:
        detail = "\n".join(diagnostics)
    elif stderr:
        detail = stderr.strip() if len(stderr.strip().splitlines()) == 1 else ""
    else:
        detail = str(error).strip() if not evidence.get("output") else ""
    kind = evidence.get("category")
    if kind is not None and kind not in ("transport", "http"):
        return permanent, kind if kind in dict(_DENIALS) else "unclassified"
    # Contradictory diagnostics can veto a retry but never authorize one.
    explicit = str(evidence.get("error") or "").strip()
    veto = "\n".join((stderr, explicit, str(error)))
    for label, pattern in _DENIALS:
        if re.search(pattern, detail, re.I) or (label != "invalid_output"
                                              and re.search(pattern, veto, re.I)):
            return permanent, label
    if evidence.get("outcome_unknown") is True:
        return permanent, "outcome_unknown"
    status = evidence.get("http_status")
    output = evidence.get("output")
    if output:
        # A CLI may emit a decision before returning nonzero. Only an explicit
        # service error envelope supplies diagnostic status, never a new sample.
        try:
            envelope = json.loads(output)
        except (TypeError, ValueError):
            envelope = None
        if (isinstance(envelope, dict) and envelope.get("type") == "result"
                and envelope.get("is_error") is True and envelope.get("terminal_reason") == "api_error"):
            code = envelope.get("api_error_status")
            if code == 401:
                return permanent, "authentication"
            if code == 403:
                return permanent, "permission"
        return permanent, "unclassified"
    if "exit_code" in evidence:
        code = evidence["exit_code"]
        if type(code) is not int or code <= 0:
            return permanent, "unclassified"
    if len(stderr.strip().splitlines()) > 1:
        return permanent, "unclassified"
    if explicit and stderr.strip() and explicit != stderr.strip():
        # Legacy adapters attach a copy of the same diagnostic with an exit prefix.
        prefix = f"{(evidence.get('command') or [''])[0]} exited with {evidence.get('exit_code')}: "
        if explicit != prefix + stderr.strip():
            return permanent, "unclassified"
    statuses = {int(m[1]) for m in _STATUS.finditer(veto)}
    if status is not None:
        if type(status) is not int:
            return permanent, "unclassified"
        statuses.add(status)
    if len(statuses) > 1:
        return permanent, "unclassified"
    if statuses:
        status = statuses.pop()
        if status in (429, 502, 503) and not _STATUS.match(detail) and (
                stderr.strip() or explicit or "http_status" not in evidence):
            return permanent, "unclassified"
        if status in (429, 502, 503):
            return ProviderErrorKind.TRANSIENT, f"http_{status}"
        return permanent, {401: "authentication", 403: "permission"}.get(status, "unclassified")
    if _CONNECTION.match(detail):
        return ProviderErrorKind.TRANSIENT, "connection_interrupted"
    return permanent, "unclassified"
