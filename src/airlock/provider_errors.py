"""Only explicit provider failures can authorize a bounded transport retry."""
from __future__ import annotations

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
    for label, pattern in _DENIALS:
        if re.search(pattern, detail, re.I):
            return permanent, label
    if evidence.get("outcome_unknown") is True:
        return permanent, "outcome_unknown"
    if len(set(diagnostics)) > 1:
        return permanent, "unclassified"
    status = evidence.get("http_status")
    match = _STATUS.match(detail)
    if status is None and match:
        status = int(match[1])
    if status is not None:
        if type(status) is not int or match and int(match[1]) != status:
            return permanent, "unclassified"
        if status in (429, 502, 503):
            return ProviderErrorKind.TRANSIENT, f"http_{status}"
        return permanent, {401: "authentication", 403: "permission"}.get(status, "unclassified")
    if _CONNECTION.match(detail):
        return ProviderErrorKind.TRANSIENT, "connection_interrupted"
    return permanent, "unclassified"
