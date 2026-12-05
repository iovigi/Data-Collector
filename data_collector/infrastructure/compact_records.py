"""Mongo expression for bounded discovery rows without large field values."""

from __future__ import annotations

from typing import Any

# Keep low-cost ordinary data in the result. List omitted top-level keys explicitly.
# A page of 100 rows remains bounded even when every source document has a large blob.
_VALUES = {"$objectToArray": {"$ifNull": ["$data", {}]}}
_SELECTED: dict[str, Any] = {
    "$slice": [
        {
            "$filter": {
                "input": _VALUES,
                "as": "field",
                "cond": {
                    "$and": [
                        {"$lte": [{"$bsonSize": {"value": "$$field.v"}}, 4096]},
                        {"$ne": [{"$type": "$$field.v"}, "binData"]},
                        {
                            "$not": [
                                {
                                    "$regexMatch": {
                                        "input": "$$field.k",
                                        "regex": r"(?:^|[_-])(?:base64|b64|binary)(?:$|[_-])",
                                        "options": "i",
                                    }
                                }
                            ]
                        },
                    ]
                },
            }
        },
        24,
    ],
}


def compact_stage(sort_expression: str | None = None) -> dict[str, Any]:
    def names(values: Any) -> dict[str, Any]:
        return {"$map": {"input": values, "as": "field", "in": "$$field.k"}}

    stage: dict[str, Any] = {
        "data": {"$arrayToObject": _SELECTED},
        "omitted_fields": {"$setDifference": [names(_VALUES), names(_SELECTED)]},
    }
    if sort_expression is not None:
        stage["_dc_cursor_value"] = sort_expression
    return {"$set": stage}
