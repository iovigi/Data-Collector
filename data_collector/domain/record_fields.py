"""Record read paths and content classification, independent of query indexes."""

from __future__ import annotations

import re
from typing import Any

from data_collector.domain.exceptions import AuthorizationError, ValidationError

_BLOCKED_SEGMENTS = {"__proto__", "constructor", "prototype"}
_BLOB_NAME = re.compile(r"(?:^|[_-])(?:base64|b64|binary)(?:$|[_-])", re.I)
_BASE64_DATA = re.compile(r"[A-Za-z0-9+/_=-]{96,}\Z")


def read_path(field: str) -> str:
    if (
        not isinstance(field, str)
        or len(field) > 256
        or any(
            not segment
            or segment.startswith("$")
            or segment in _BLOCKED_SEGMENTS
            or any(ord(char) < 32 for char in segment)
            for segment in field.split(".")
        )
    ):
        raise ValidationError("Invalid record field path")
    return field


def is_attachment_name(field: str) -> bool:
    return bool(_BLOB_NAME.search(field))


def is_attachment_value(value: Any) -> bool:
    return (
        isinstance(value, bytes)
        or (
            isinstance(value, dict)
            and (value.get("storage") == "gridfs" or "content_base64" in value or "base64" in value)
        )
        or (isinstance(value, str) and (value.startswith("data:") and ";base64," in value[:256]))
    )


def is_encoded_content(value: str) -> bool:
    # Bounded detection also covers older records with no attachment naming convention.
    sample = value[:1024]
    if _BASE64_DATA.fullmatch(sample):
        return True
    lines = sample.splitlines()
    return (
        len(lines) >= 2 and len(lines[0]) in {64, 76} and len(lines[0]) == len(lines[1])
        and bool(_BASE64_DATA.fullmatch(lines[0] + lines[1]))
    )


def field_readable(collection: dict[str, Any], path: str) -> bool:
    schema = collection.get("schema_json") or {}
    for part in path.split("."):
        if not isinstance(schema, dict):
            return True
        item = schema.get("items")
        if isinstance(item, dict):
            schema = item
            if schema.get("writeOnly") or schema.get("x-sensitive"):
                return False
            if part.isascii() and part.isdecimal():
                continue
        properties = schema.get("properties") or {}
        schema = (properties.get(part) or {}) if isinstance(properties, dict) else {}
        if isinstance(schema, dict) and (schema.get("writeOnly") or schema.get("x-sensitive")):
            return False
    return True


def value_at(data: Any, path: str) -> Any:
    first, separator, rest = path.partition(".")
    if isinstance(data, dict):
        value = data.get(first)
    elif isinstance(data, list):
        if first.isascii() and first.isdecimal() and len(first) < 8:
            index = int(first)
            value = data[index] if index < len(data) else None
        else:
            return [value_at(item, path) for item in data]
    else:
        return None
    return value_at(value, rest) if separator else value


def checked_path(collection: dict[str, Any], field: str) -> str:
    path = read_path(field)
    if not field_readable(collection, path):
        raise AuthorizationError("Record field is not readable")
    return path


def redact_data(collection: dict[str, Any], value: Any, path: str = "") -> Any:
    if isinstance(value, dict):
        return {
            key: redact_data(collection, child, child_path)
            for key, child in value.items()
            if key not in _BLOCKED_SEGMENTS
            and field_readable(collection, child_path := f"{path}.{key}" if path else key)
        }
    if isinstance(value, list):
        return [
            redact_data(collection, item, indexed)
            if field_readable(collection, indexed := f"{path}.{index}" if path else str(index))
            else None
            for index, item in enumerate(value)
        ]
    return value


def compact_data(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Remove attachment values from list results, preserving an explicit field manifest."""
    omitted: list[str] = []

    def compact(value: Any, path: str) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, child in value.items():
                child_path = f"{path}.{key}" if path else key
                if (
                    is_attachment_name(key)
                    or is_attachment_value(child)
                    or isinstance(child, str)
                    and (len(child) > 8192 or is_encoded_content(child))
                ):
                    omitted.append(child_path)
                else:
                    result[key] = compact(child, child_path)
            return result
        if isinstance(value, list):
            # An omitted element makes the entire array ambiguous. Omit the array atomically.
            shortened = len(omitted)
            items = [compact(item, path) for item in value]
            if len(omitted) != shortened or any(
                is_attachment_value(item)
                or isinstance(item, str)
                and (len(item) > 8192 or is_encoded_content(item))
                for item in value
            ):
                omitted[shortened:] = [path]
                return None
            return items
        return value

    result = compact(data, "")
    return result, sorted(set(omitted))
