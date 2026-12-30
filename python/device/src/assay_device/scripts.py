# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Scripts over the RPC: the methods of the group "script".

A script runs on the device with a number of its run. The numbers begin again after each start of
the device, so a run is the number of the start ("boot") and the number of the run. A device
without a file system runs only the scripts of its firmware: it has no upload and no delete.
"""

from __future__ import annotations

import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .device import Device
from .errors import NotFound, NotSupported, ProtocolError

NEEDED = ("list", "start", "stop", "abort", "status", "result")
FILE_METHODS = ("begin", "write", "finish", "delete")

# Space in a message for all of a "write" call except the data
_OVERHEAD = 64


@dataclass(frozen=True)
class RunId:
    """The number of a run begins again after each start of the device."""

    boot: int
    number: int


@dataclass(frozen=True)
class RunResult:
    """How a run ended.

    "result" is "done", "failed", "stopped", "aborted" or "refused". "refused" means that the
    values did not fit the script: setup() and main() did not run. teardown() did run.
    """

    name: str
    result: str
    error: str | None
    duration_ms: int
    version: int | None = None  # CRC-32 of the script that ran, if the device says it


@dataclass(frozen=True)
class Status:
    """The script that runs, or else the number of the last run."""

    running: bool
    run: RunId
    name: str | None


@dataclass(frozen=True)
class ScriptEntry:
    name: str
    file: bool  # False: a script of the firmware
    size: int | None = None
    # CRC-32 of the text. For a script compiled into the firmware: of the compiled form.
    version: int | None = None


class Scripts:
    def __init__(self, device: Device) -> None:
        self.device = device
        missing = [n for n in NEEDED if device.description.method(f"script.{n}") is None]
        if missing:
            names = ", ".join(f"script.{n}" for n in missing)
            raise NotSupported(f"The device cannot run scripts over the RPC: it has no {names}")

    @property
    def has_files(self) -> bool:
        """True if the device can receive and delete scripts."""
        return all(self.device.description.method(f"script.{n}") for n in FILE_METHODS)

    def _need_files(self) -> None:
        if not self.has_files:
            raise NotSupported(
                "The device has no file system for scripts: it can only run the scripts of its "
                "firmware. Upload and delete need a firmware with CONFIG_SCRIPT_FS."
            )

    def upload(self, name: str, text: bytes) -> None:
        """Send a script. It replaces one with the same name only if all of it arrives."""
        self._need_files()
        write = self.device.description.method("script.write")
        assert write is not None
        chunk = self.device.client.hello.size - _OVERHEAD
        for param in write.params:
            if param.name == "data" and param.max is not None:
                chunk = min(chunk, int(param.max))
        self.device.call("script.begin", name=name, size=len(text), crc=zlib.crc32(text))
        for offset in range(0, len(text), chunk):
            self.device.call("script.write", offset=offset, data=text[offset : offset + chunk])
        self.device.call("script.finish")

    def delete(self, name: str) -> None:
        self._need_files()
        self.device.call("script.delete", name=name)

    def list(self) -> list[ScriptEntry]:
        """Return the scripts that start() finds."""
        entries: list[ScriptEntry] = []
        while True:
            try:
                entry = self.device.call("script.list", index=len(entries))
            except NotFound:
                return entries
            entries.append(
                ScriptEntry(
                    _field(entry, "name", str),
                    _field(entry, "file", bool),
                    _field(entry, "size", int, None),
                    _field(entry, "version", int, None),
                )
            )

    def start(self, name: str, values: Mapping[str, Any] | None = None) -> RunId:
        """Start a script.

        The device examines only the number and the length of the values. A wrong name, type or
        value comes later with the result "refused".
        """
        result = self.device.call("script.start", name=name, values=dict(values or {}))
        return RunId(_field(result, "boot", int), _field(result, "run", int))

    def stop(self, run: RunId) -> None:
        """Stop this run, so that its teardown() runs. Raise NotFound if it does not run."""
        self.device.call("script.stop", run=run.number)

    def abort(self, run: RunId) -> None:
        """End this run without teardown(). Raise NotFound if it does not run."""
        self.device.call("script.abort", run=run.number)

    def status(self) -> Status:
        answer = self.device.call("script.status")
        run = RunId(_field(answer, "boot", int), _field(answer, "run", int))
        return Status(_field(answer, "running", bool), run, _field(answer, "name", str, None))

    def result(self, run: RunId) -> RunResult | None:
        """Return None while the script runs.

        Raise NotFound for a run that never was, BadState if the device no longer keeps the
        result, and NotFound if the device started again since the run.
        """
        answer = self.device.call("script.result", run=run.number)
        if _field(answer, "boot", int) != run.boot:
            raise NotFound("The device started again. This number belongs to another run now.")
        if answer.get("result") is None:
            return None
        return RunResult(
            _field(answer, "name", str),
            _field(answer, "result", str),
            _field(answer, "error", str, None),
            _field(answer, "duration", int),
            _field(answer, "version", int, None),
        )


_REQUIRED: Any = object()


def _field(answer: Mapping[str, Any], name: str, kind: type, default: Any = _REQUIRED) -> Any:
    """One field of an answer. Raise ProtocolError if it is missing or has another type."""
    value = answer.get(name)
    if value is None and default is not _REQUIRED:
        return default
    if not isinstance(value, kind):
        raise ProtocolError(f"The answer has no {kind.__name__} {name!r}", sent=True)
    return value
