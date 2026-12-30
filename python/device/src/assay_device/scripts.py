# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Scripts over the RPC.

PROVISIONAL: the device does not have these methods yet, see bridle #771. The names and
parameters here are an assumption, from the upload pattern in bridle/rpc/rpc.h. Only this
module knows them.

    script.begin(name, size, crc)   script.write(offset, data)   script.finish()
    script.start(name, values) -> run      script.stop()         script.abort()
    script.result(run) -> result (no value while it runs), error
"""

from __future__ import annotations

import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .device import Device
from .errors import NotSupported

NEEDED = ("begin", "write", "finish", "start", "stop", "abort", "result")

# Space in a message for all of a "write" call except the data
_OVERHEAD = 64


@dataclass(frozen=True)
class RunId:
    """The number of a run begins again after each start of the device."""

    boot: int
    number: int


@dataclass(frozen=True)
class RunResult:
    result: str  # "done", "failed", "stopped" or "aborted"
    error: str | None


class Scripts:
    def __init__(self, device: Device) -> None:
        self.device = device
        missing = [n for n in NEEDED if device.description.method(f"script.{n}") is None]
        if missing:
            names = ", ".join(f"script.{n}" for n in missing)
            raise NotSupported(f"The device cannot run scripts over the RPC: it has no {names}")

    def upload(self, name: str, text: bytes) -> None:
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

    def start(self, name: str, values: Mapping[str, Any]) -> RunId:
        boot = self.device.client.hello.boot
        result = self.device.call("script.start", name=name, values=dict(values))
        return RunId(boot, result["run"])

    def stop(self) -> None:
        self.device.call("script.stop")

    def abort(self) -> None:
        self.device.call("script.abort")

    def result(self, run: RunId) -> RunResult | None:
        """Return None while the script runs. The run must be of this start of the device."""
        answer = self.device.call("script.result", run=run.number)
        if answer["result"] is None:
            return None
        return RunResult(answer["result"], answer.get("error"))
