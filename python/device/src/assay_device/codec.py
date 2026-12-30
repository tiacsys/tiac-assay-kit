# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""CBOR form of the messages of the RPC service, see rpc.cddl."""

from __future__ import annotations

import struct
from typing import Any

import cbor2

# The first item of each message
OPEN, HELLO, CALL, RESULT, ERROR, DESCRIBE, DESCRIPTION, ALIVE, BYE, EVENT = range(10)

VERSION = 1


class F32:
    """A float that goes into a message with 32 bits."""

    def __init__(self, value: float) -> None:
        self.value = value

    def __repr__(self) -> str:
        return f"F32({self.value!r})"


def fround(value: float) -> float:
    """Round to 32 bits, as the device does. Raise OverflowError if the value does not fit."""
    return float(struct.unpack(">f", struct.pack(">f", value))[0])


def shortest_f32(value: float) -> float:
    """Return the shortest number that is the same 32-bit float, for example 95.3."""
    try:
        narrow = fround(value)
    except OverflowError:
        return value
    for digits in range(1, 10):
        short = float(f"{value:.{digits}g}")
        try:
            if fround(short) == narrow:
                return short
        except OverflowError:
            continue
    return value


def _default(encoder: Any, value: Any) -> None:
    if not isinstance(value, F32):
        raise TypeError(f"Cannot encode {type(value).__name__}")
    encoder.write(b"\xfa" + struct.pack(">f", value.value))


def encode(message: list[Any]) -> bytes:
    return cbor2.dumps(message, default=_default)


def decode(data: bytes) -> list[Any]:
    """Decode one message. Raise ValueError if it is not a list that starts with a number."""
    try:
        message = cbor2.loads(data)
    except Exception as error:
        raise ValueError(f"Not a CBOR message: {error}") from error
    if not isinstance(message, list) or not message or not isinstance(message[0], int):
        raise ValueError("Not a message of the RPC service")
    return message
