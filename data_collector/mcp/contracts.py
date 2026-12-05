"""MCP structured error mapping, output size capping, and response envelopes."""

from __future__ import annotations

import json
from typing import Any

from data_collector.domain.exceptions import DomainError


def map_domain_error(exc: Exception) -> dict[str, Any]:
    """Map DomainError or unexpected error to structured MCP error object."""
    if isinstance(exc, DomainError):
        return {
            "ok": False,
            "error": {
                "code": exc.mcp_code,
                "message": exc.message,
                "details": exc.details,
            },
        }
    return {
        "ok": False,
        "error": {
            "code": "TEMPORARY_UNAVAILABLE",
            "message": "Operation failed",
            "details": [],
        },
    }


def cap_tool_response(payload: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Reject oversized payloads atomically so a cursor cannot silently skip entries."""
    if max_bytes <= 0:
        return payload
    size = 0
    encoder = json.JSONEncoder(default=str, ensure_ascii=False, indent=2)
    for part in encoder.iterencode(payload):
        size += len(part.encode("utf-8"))
        if size > max_bytes:
            return {
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": f"Response exceeds JSON budget of {max_bytes} bytes. "
                    "Select fewer fields or rows, read field chunks, or request a download URL.",
                    "details": [{"max_bytes": max_bytes, "reason": "response_budget"}],
                },
            }
    return payload
