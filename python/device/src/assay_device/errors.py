# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""The exceptions of this package."""

from __future__ import annotations


class AssayError(Exception):
    """Base class of all errors of this package."""


class CallError(AssayError):
    """An error that can leave a call without a known end.

    "sent" is true if the call went to the device. Then the method can have run, or can still run.
    Ask the device for its state before you send the call again.
    """

    def __init__(self, message: str, *, sent: bool = False) -> None:
        super().__init__(message)
        self.sent = sent


class ConnectionLost(CallError):
    """The device does not answer, and the client cannot connect again."""


class SessionLost(CallError):
    """The session ended. The device stops a script of this session."""


class Refused(AssayError):
    """The device or the telemetry has another client."""


class ProtocolError(CallError):
    """A message did not agree with the contract, or the versions differ."""


class CallTimeout(CallError):
    """The device answers signs of life, but not the call.

    With "sent", the call stays open: the next one waits until the device answers or the session
    ends.
    """


class DescriptionMismatch(AssayError):
    """The device has another description than the one that the program was made for."""


class NotSupported(AssayError):
    """The device does not offer a method that this function needs."""


class DeviceError(AssayError):
    """An error that the device returns for a call.

    The same classes are also raised for a parameter that this library rejects before it sends
    the call.
    """

    code = 0

    def __init__(self, reason: str, parameter: str | None = None, code: int | None = None) -> None:
        if code is not None:
            self.code = code
        self.reason = reason
        self.parameter = parameter
        super().__init__(f"{reason} (parameter {parameter!r})" if parameter else reason)


class NoMethod(DeviceError):
    code = 5


class BadParameter(DeviceError):
    code = 6


class OutOfRange(DeviceError):
    code = 7


class Busy(DeviceError):
    code = 8


class NotFound(DeviceError):
    code = 9


class BadState(DeviceError):
    code = 10


class Failed(DeviceError):
    """The device has a fault. Unknown error codes also give this class."""

    code = 11


class TooLarge(DeviceError):
    """The answer does not fit into a message. The method did run."""

    code = 12


_BY_CODE = {
    cls.code: cls
    for cls in (NoMethod, BadParameter, OutOfRange, Busy, NotFound, BadState, Failed, TooLarge)
}


def device_error(code: int, reason: str, parameter: str | None) -> DeviceError:
    return _BY_CODE.get(code, Failed)(reason, parameter, code)
