"""JSON schema and strict parsing for reviewer output."""

from __future__ import annotations

from typing import Any

from airlock.inventory import require, strict_json
from airlock.models import ReviewResult


REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "summary", "reasonable", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "reject", "blocked"]},
        "summary": {"type": "string", "minLength": 1},
        "reasonable": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "severity",
                    "file",
                    "line",
                    "issue",
                    "suggestion",
                ],
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["critical", "high", "medium", "low"],
                    },
                    "file": {"type": ["string", "null"]},
                    "line": {"type": ["integer", "null"], "minimum": 1},
                    "issue": {"type": "string", "minLength": 1},
                    "suggestion": {"type": ["string", "null"]},
                },
            },
        },
    },
}


def parse_provider_payload(output: str) -> dict[str, Any]:
    """Validate the outer status before either review path uses the decision."""
    value = strict_json(output)
    require(type(value) is dict, "invalid provider response")
    if "structured_output" not in value and not isinstance(value.get("result"), str):
        return value  # Direct protocol object. The exact packet schema is checked by the caller.
    metadata = {
        "type", "subtype", "is_error", "duration_ms", "duration_api_ms", "num_turns",
        "stop_reason", "session_id", "total_cost_usd", "usage", "modelUsage", "uuid",
        "permission_denials", "terminal_reason", "fast_mode_state", "fast_mode_disabled_reason",
        "api_error_status", "result", "structured_output",
    }
    require(value.keys() <= metadata and value.get("type", "result") == "result"
            and value.get("subtype", "success") == "success"
            and value.get("is_error", False) is False and value.get("api_error_status") is None
            and value.get("terminal_reason") in (None, "success", "completed", "end_turn")
            and value.get("stop_reason") in (None, "end_turn", "stop_sequence", "tool_use")
            and not value.get("permission_denials"), "invalid provider envelope")
    if "structured_output" in value:
        require(value.get("result") in (None, ""), "contradictory decisions")
        payload = value["structured_output"]
    else:
        payload = strict_json(value["result"])
    require(type(payload) is dict, "invalid object")
    return payload


def parse_review_json(output: str) -> ReviewResult:
    """Legacy decisions may omit reasonable. Envelope rules are shared."""
    return ReviewResult.from_dict(parse_provider_payload(output))
