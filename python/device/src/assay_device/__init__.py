# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Talk to an assay device over its RPC."""

from .client import Claim, Client, Event, Hello
from .description import Description, Field, Group, Method, Param
from .device import Device, Result, read_description
from .errors import (
    AssayError,
    BadParameter,
    BadState,
    Busy,
    CallTimeout,
    ConnectionLost,
    DescriptionMismatch,
    DeviceError,
    Failed,
    NoMethod,
    NotFound,
    NotSupported,
    OutOfRange,
    ProtocolError,
    Refused,
    SessionLost,
    TooLarge,
)
from .transport import TcpTransport, Transport

__all__ = [
    "AssayError",
    "BadParameter",
    "BadState",
    "Busy",
    "CallTimeout",
    "Claim",
    "Client",
    "ConnectionLost",
    "Description",
    "DescriptionMismatch",
    "Device",
    "DeviceError",
    "Event",
    "Failed",
    "Field",
    "Group",
    "Hello",
    "Method",
    "NoMethod",
    "NotFound",
    "NotSupported",
    "OutOfRange",
    "Param",
    "ProtocolError",
    "Refused",
    "Result",
    "SessionLost",
    "TcpTransport",
    "TooLarge",
    "Transport",
    "read_description",
]
