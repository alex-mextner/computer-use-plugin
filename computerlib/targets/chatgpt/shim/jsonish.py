"""Narrowing of untrusted parsed JSON: the shim reads bodies it does not control, so every access goes through these."""

from __future__ import annotations

import json
from typing import cast


def as_object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def as_list(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


def loads(data: str | bytes) -> object:
    """`json.loads` whose only failure is ValueError: nesting past the interpreter's recursion limit raises RecursionError, and a few KB
    of `[` are enough to trigger it from an unauthenticated request."""
    try:
        return json.loads(data)
    except RecursionError as error:
        raise ValueError("JSON nested too deeply") from error


def parse_object(body: bytes) -> dict[str, object]:
    try:
        return as_object(loads(body))
    except ValueError:
        return {}
