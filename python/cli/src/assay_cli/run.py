# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Run one script on the device and save its data."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from types import FrameType
from typing import Any

from assay_device import (
    AssayError,
    BadParameter,
    BadState,
    Busy,
    CallTimeout,
    ConnectionLost,
    Device,
    NotFound,
    Recorder,
    RunId,
    RunResult,
    Scripts,
    SessionLost,
    TelemetryReader,
)
from assay_device import telemetry as tm

RECORDING = "recording.cbor"
RECORD = "run.json"

# The exit code from the result of the script
EXIT_CODES = {"done": 0, "failed": 1, "stopped": 3, "aborted": 4, "refused": 6}
EXIT_UNKNOWN = 5

_POLL = 0.3  # seconds between two questions for the result
_END_WAIT = 3.0  # how long the telemetry can be behind the result


class _Follower:
    """Print the output of the script, and find its end in the telemetry."""

    def __init__(self) -> None:
        self.number: int | None = None
        self.ended = threading.Event()
        self.boot: int | None = None
        self.times: tuple[int | None, int | None] = (None, None)  # start and end of the run
        self._current: int | None = None
        self._restarted = False
        self._early: list[str] = []
        self._runs: dict[int, list[int | None]] = {}
        self._lock = threading.Lock()

    def follow(self, number: int) -> None:
        """Set the number of the run, when start returns. Messages can be there already."""
        with self._lock:
            self.number = number
            if self._current == number:
                for line in self._early:
                    print(line, flush=True)
            self._early.clear()
            self._apply()

    def message(self, message: tm.Message) -> None:
        body = message.body
        with self._lock:
            if isinstance(body, tm.Hello):
                if self.boot is not None and body.boot != self.boot:
                    # The numbers of the runs begin again. Nothing more belongs to this run.
                    self._restarted = True
                if self._restarted:
                    return
                self.boot = body.boot
                for event in body.states:
                    self._event(event)
            elif isinstance(body, tm.Event) and not self._restarted:
                self._event(body)

    def _event(self, event: tm.Event) -> None:
        if event.source != "script":
            return
        if event.kind == "run" and isinstance(event.value, int):
            if event.value != self._current:
                self._early.clear()
            self._current = event.value
            self._runs.setdefault(event.value, [event.at, None])
        elif event.kind == "print" and self._current is not None:
            if self.number is None:
                self._early.append(str(event.value))
            elif self.number == self._current:
                print(event.value, flush=True)
        elif event.kind == "end" and event.value is not None and self._current is not None:
            self._runs[self._current][1] = event.at
        self._apply()

    def _apply(self) -> None:
        if self.number is not None and self.number in self._runs:
            start, end = self._runs[self.number]
            self.times = (start, end)
            if end is not None:
                self.ended.set()


@dataclass
class _Interrupts:
    count: int = 0


@contextmanager
def _interrupts() -> Iterator[_Interrupts]:
    """Count Ctrl-C and SIGTERM. The third one ends the program."""
    state = _Interrupts()

    def handle(number: int, frame: FrameType | None) -> None:
        state.count += 1
        if state.count >= 3:
            raise KeyboardInterrupt

    if threading.current_thread() is not threading.main_thread():
        yield state
        return
    old = {s: signal.signal(s, handle) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield state
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _write_record(path: Path, record: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", "utf-8")
    os.replace(temporary, path)


def script_name(device: Device, path: Path, name: str | None) -> str:
    """The name of the script on the device: the file name without its suffix."""
    result = name or path.stem
    begin = device.description.method("script.begin")
    for param in begin.params if begin else ():
        if param.name == "name":
            try:
                param.check(result)
            except BadParameter as error:
                raise BadParameter(f"{error.reason}. Set a name with --name.", "name") from error
    return result


def run_script(
    device: Device,
    telemetry_url: str | None,
    path: Path,
    values: dict[str, Any],
    out: Path,
    name: str | None = None,
) -> int:
    """Upload, start, follow and save. Return the exit code.

    Without "telemetry_url" there is no recording and no output of the script.
    """
    scripts = Scripts(device)
    text = path.read_bytes()
    if not text:
        raise AssayError(f"The script {path} is empty")
    name = script_name(device, path, name)
    if (out / RECORD).exists() or (out / RECORDING).exists():
        raise AssayError(f"{out} already has a run. Use another folder.")

    reader = None
    if telemetry_url is not None:
        reader = TelemetryReader(telemetry_url)
        try:
            reader.open()
        except ConnectionLost as error:
            raise ConnectionLost(
                f"{error}. For a firmware without telemetry, use --no-telemetry."
            ) from error
    created = not out.exists()
    follower = _Follower()
    outcome = _Outcome()
    recorder = None
    try:
        out.mkdir(parents=True, exist_ok=True)
        if reader is None:
            _run(scripts, path, name, text, values, out, outcome, follower)
        else:
            with (out / RECORDING).open("xb") as file:
                recorder = Recorder(reader, file, follower.message)
                recorder.start()
                try:
                    _run(scripts, path, name, text, values, out, outcome, follower)
                    if outcome.result is not None and recorder.error is None:
                        follower.ended.wait(_END_WAIT)
                finally:
                    recorder.stop()
    finally:
        if reader is not None:
            reader.close()
        if outcome.record is None:
            # Nothing ran: leave no folder that looks like a run.
            (out / RECORDING).unlink(missing_ok=True)
            if created and out.exists() and not any(out.iterdir()):
                out.rmdir()

    record, result, run = outcome.record, outcome.result, outcome.run
    assert record is not None and run is not None
    record["end"] = _now()
    record["result"] = result.result if result else "unknown"
    record["error"] = result.error if result else outcome.note
    record["duration_ms"] = result.duration_ms if result else None
    record["session_lost"] = outcome.session_lost
    complete = True
    if recorder is not None and reader is not None:
        complete = follower.ended.is_set() and not recorder.lost and not reader.reconnects
        complete = complete and recorder.error is None
        record["device"]["telemetry_boot"] = follower.boot
        record["device_time_us"] = {"start": follower.times[0], "end": follower.times[1]}
        record["recording"] = {
            "file": RECORDING,
            "messages": recorder.messages,
            "bytes": recorder.bytes,
            "lost": recorder.lost,
            "reconnects": reader.reconnects,
            "has_end": follower.ended.is_set(),
            "error": str(recorder.error) if recorder.error else None,
        }
    _write_record(out / RECORD, record)

    if record["result"] == "refused":
        print(f"Run {run.number}: refused, setup() and main() did not run.", file=sys.stderr)
        print(f"The values do not fit: {record['error']}", file=sys.stderr)
    else:
        why = f": {record['error']}" if record["error"] else ""
        print(f"Run {run.number}: {record['result']}{why}", file=sys.stderr)
    if not complete:
        print(f"The recording has gaps or no end, see {out / RECORD}", file=sys.stderr)
    if follower.boot not in (None, run.boot):
        print("The telemetry comes from another start of a device than the run", file=sys.stderr)
    return EXIT_CODES.get(record["result"], EXIT_UNKNOWN)


@dataclass
class _Outcome:
    record: dict[str, Any] | None = None  # None: nothing ran
    run: RunId | None = None
    result: RunResult | None = None
    note: str | None = None  # why the result is unknown
    session_lost: bool = False


def _run(
    scripts: Scripts,
    path: Path,
    name: str,
    text: bytes,
    values: dict[str, Any],
    out: Path,
    outcome: _Outcome,
    follower: _Follower,
) -> None:
    """Upload, start and wait for the result."""
    with _interrupts() as interrupts:
        try:
            scripts.upload(name, text)
            if interrupts.count:
                raise KeyboardInterrupt
            start = _now()
            try:
                run = scripts.start(name, values)
            except (CallTimeout, ConnectionLost, SessionLost) as error:
                if not isinstance(error, SessionLost) or error.sent:
                    record = _new_record(scripts.device, path, name, text, values, start)
                    record["result"] = "unknown"
                    record["error"] = f"Nobody knows if the script started: {error}"
                    outcome.record = record
                    _write_record(out / RECORD, record)
                raise
        except Busy as error:
            raise Busy(
                f"Another script runs: {error.reason}. To end it, use: assay stop", code=error.code
            ) from error
        outcome.run = run
        outcome.record = _new_record(scripts.device, path, name, text, values, start)
        outcome.record["run"] = {"boot": run.boot, "number": run.number}
        _write_record(out / RECORD, outcome.record)
        print(f"Run {run.number} of {name!r} started", file=sys.stderr)
        follower.follow(run.number)  # prints the lines that are there already
        _follow(scripts, run, interrupts, outcome)


def _new_record(
    device: Device,
    path: Path,
    name: str,
    text: bytes,
    values: dict[str, Any],
    start: str,
) -> dict[str, Any]:
    hello = device.client.hello
    return {
        "run": None,
        "device": {"name": hello.device, "description": f"{hello.checksum:#010x}"},
        "client": {"name": "assay", "version": version("tiacsys-assay-cli")},
        "start": start,
        "end": None,
        "result": None,
        "error": None,
        "values": values,
        "script": {
            "name": name,
            "file": path.name,
            "sha256": hashlib.sha256(text).hexdigest(),
            "lines": text.decode("utf-8", "replace").splitlines(),
        },
    }


def _follow(scripts: Scripts, run: RunId, interrupts: _Interrupts, outcome: _Outcome) -> None:
    """Wait for the result. Without one, set the reason why it is unknown."""
    handled = 0
    try:
        while True:
            try:
                if scripts.device.client.hello.boot != run.boot:
                    outcome.note = "The device started again during the run"
                    return
                if interrupts.count > handled:
                    handled = interrupts.count
                    what, end = "Stop", scripts.stop
                    if handled > 1:
                        what, end = "Abort", scripts.abort
                    print(f"{what} the script", file=sys.stderr)
                    try:
                        end(run)
                    except NotFound:
                        pass  # It ended already: the result says how.
                outcome.result = scripts.result(run)
                if outcome.result is not None:
                    return
            except SessionLost:
                outcome.session_lost = True
                # After a new start of the device, the note says what happened.
                if scripts.device.client.hello.boot == run.boot:
                    print(
                        "The session with the device was lost, so the device stops the script.",
                        file=sys.stderr,
                    )
            except (BadState, NotFound) as error:
                outcome.note = error.reason
                return
            except AssayError as error:
                outcome.note = str(error)
                return
            time.sleep(_POLL)
    except KeyboardInterrupt:
        outcome.note = "Interrupted by the user"
