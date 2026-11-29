"""TOML basic-string quoting shared by every module that writes a TOML file by hand (the standard library has no TOML writer)."""

from __future__ import annotations

# TOML basic strings forbid raw control characters (U+0000-U+001F except tab, and U+007F): escape them all, with the backslash and
# the quote. Everything else, non-BMP characters included, is valid UTF-8 in a basic string and is written as is.
_ESCAPES = {code: f"\\u{code:04X}" for code in (*range(0x20), 0x7F)} | {ord("\\"): "\\\\", ord('"'): '\\"'}


def quote(value: str) -> str:
    return '"' + value.translate(_ESCAPES) + '"'
