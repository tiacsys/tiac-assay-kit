# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Talk to an assay device over its RPC, and read its telemetry."""

from .client import Claim, Client, Event, Hello
from .description import Description, Field, Group, Method, Param
from .device import Device, Result, read_description
from .errors import (
    AssayError,
    BadParameter,
    BadState,
    Busy,
    CallError,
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
from .run import Run, RunCancelled, RunReport
from .scripts import RunId, RunResult, ScriptEntry, Scripts, Status
from .telemetry import Recorder, TelemetryReader, read_recording, telemetry_url
from .transport import TcpTransport, Transport

__all__ = [
    "AssayError",
    "BadParameter",
    "BadState",
    "Busy",
    "CallError",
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
    "Recorder",
    "Refused",
    "Result",
    "Run",
    "RunCancelled",
    "RunReport",
    "RunId",
    "RunResult",
    "ScriptEntry",
    "Scripts",
    "Status",
    "SessionLost",
    "TcpTransport",
    "TelemetryReader",
    "TooLarge",
    "Transport",
    "read_description",
    "read_recording",
    "telemetry_url",
]
