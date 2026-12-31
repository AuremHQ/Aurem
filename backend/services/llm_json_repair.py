"""Lossless repair of model-written tool-call arguments.

A model sometimes sends tool arguments that are almost JSON: wrapped in a
code fence, followed by prose, with a trailing comma, python-style quotes,
or one closing brace short. Those are repaired here. Anything that would
require INVENTING data (above all a string that was cut off mid-way, such
as a file body) is NOT repaired: the caller gets an error and the model is
asked to send the arguments again.

Pure, no I/O, linear time.
"""
from __future__ import annotations

import ast
import json
from typing import Any

MAX_ARGS_CHARS = 2_000_000
_VALUE_END = set('0123456789"}]el')   # last char of a complete value (… true/false/null)


def _first_object(text: str) -> tuple[str, list[str], bool] | None:
    """Return (candidate, still-open closers, ended_inside_string) for the
    first '{' in text. Single linear, string-aware scan."""
    start = text.find("{")
    if start < 0:
        return None
    stack: list[str] = []
    in_str = False
    quote = ""
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in "\"'":
            in_str, quote = True, ch
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack[-1] != ch:
                return text[start:i], stack[:], False
            stack.pop()
            if not stack:
                return text[start:i + 1], [], False
    return text[start:], stack, in_str


def _drop_trailing_commas(s: str) -> str:
    out: list[str] = []
    in_str = False
    quote = ""
    esc = False
    for ch in s:
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in "\"'":
            in_str, quote = True, ch
            out.append(ch)
        elif ch in "}]":
            j = len(out) - 1
            while j >= 0 and out[j] in " \t\r\n":
                j -= 1
            if j >= 0 and out[j] == ",":
                del out[j]
            out.append(ch)
        else:
            out.append(ch)
    return "".join(out)


def _as_object(value: Any) -> dict | None:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        return None
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return None
    return value


def _load(candidate: str) -> dict | None:
    try:
        return _as_object(json.loads(candidate))
    except (json.JSONDecodeError, RecursionError, ValueError):
        pass
    if "'" in candidate:
        try:                                    # literals only, never code
            return _as_object(ast.literal_eval(candidate))
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            return None
    return None


def parse_tool_arguments(raw: Any) -> tuple[dict, str | None, bool]:
    """Return (arguments, error, repaired).

    error is None on success; otherwise it is one plain-English sentence
    meant for the model (and safe to show a user): no exception class, no
    traceback, no parser position."""
    if raw is None or not isinstance(raw, str):
        return {}, "the tool arguments were missing or not text", False
    text = raw.strip()
    if not text:
        return {}, None, False
    if len(text) > MAX_ARGS_CHARS:
        return {}, "the tool arguments were too large to read", False
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, RecursionError, ValueError):
        value = None
    else:
        obj = _as_object(value)
        if obj is None:
            return {}, "the tool arguments must be one JSON object", False
        return obj, None, False

    if text.startswith("```"):
        text = text.strip("`")
        if text[:4].lower() == "json":
            text = text[4:]
    found = _first_object(text)
    if found is None:
        return {}, "the tool arguments were not a JSON object", False
    candidate, closers, in_str = found
    if in_str:
        return {}, "the JSON was cut off inside a string, so it cannot be repaired safely", False
    if closers:
        tail = candidate.rstrip()
        if not tail or tail[-1] not in _VALUE_END:
            return {}, "the JSON ended in the middle of a value", False
        candidate = candidate.rstrip().rstrip(",") + "".join(reversed(closers))
    obj = _load(_drop_trailing_commas(candidate))
    if obj is None:
        return {}, "the tool arguments were not valid JSON", False
    return obj, None, True
