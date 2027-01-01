# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Parse name=value from the command line."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from assay_device import BadParameter, Method


def split(items: Sequence[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in items:
        name, equals, value = item.partition("=")
        if not equals or not name:
            raise BadParameter(f"Write name=value, not {item!r}")
        if name in result:
            raise BadParameter(f"{name!r} is there two times", name)
        result[name] = value
    return result


def guess(text: str) -> bool | int | float | str:
    """For a value of a script, where the description has no type.

    true, false and numbers keep their type. A value in double quotes is always a text.
    """
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1]
    if text in ("true", "false"):
        return text == "true"
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return text
    return number if math.isfinite(number) else text


def typed(method: Method, items: Sequence[str]) -> dict[str, Any]:
    """Convert each text to the type of the parameter."""
    types = {p.name: p.type for p in method.params}
    result: dict[str, Any] = {}
    for name, text in split(items).items():
        kind = types.get(name)
        try:
            if kind in ("i32", "u32", "i64"):
                result[name] = int(text, 0)
            elif kind == "f32":
                result[name] = float(text)
            elif kind == "bool":
                result[name] = {"true": True, "false": False}[text]
            elif kind == "bytes":
                result[name] = bytes.fromhex(text)
            elif kind == "values":
                parts = split(text.split(",")) if text else {}
                result[name] = {key: guess(value) for key, value in parts.items()}
            else:
                result[name] = text
        except (ValueError, KeyError):
            forms = {"bool": "true or false", "bytes": "hex digits", "f32": "a number"}
            form = forms.get(kind or "", "a whole number")
            raise BadParameter(f"{name}: {text!r} is not {form}", name) from None
    return result
