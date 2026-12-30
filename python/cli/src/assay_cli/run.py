# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Run one script on the device and save its data."""

from __future__ import annotations

import hashlib
import json
import os
import queue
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
from typing import Any, BinaryIO, TextIO

from assay_device import (
    AssayError,
    BadParameter,
    BadState,
    Busy,
    CallError,
    ConnectionLost,
    Device,
    DeviceError,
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
EXIT_INCOMPLETE = 7  # the script is done, but the recording is not complete

_POLL = 0.3  # seconds between two questions for the result
_END_WAIT = 3.0  # how long the telemetry can be behind the result
# The last samples come after the end. Wait for them for this time, or two periods of a slow group.
_TAIL_WAIT = (1.0, 5.0)
_SIZES = {"i16": 2, "i32": 4, "f32": 4}  # bytes of one value in a block


def _write(stream: TextIO, text: str) -> None:
    """Write without a buffer of Python, which would fail again at the end of the program."""
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError, ValueError):
        stream.write(text)
        stream.flush()
        return
    stream.flush()
    data = text.encode(stream.encoding or "utf-8", "replace")
    while data:
        data = data[os.write(descriptor, data) :]


def say(text: str) -> None:
    """Print a message. A closed stderr must not end a run."""
    try:
        _write(sys.stderr, text + "\n")
    except (OSError, ValueError):
        pass


class _Printer:
    """Print in a thread of its own: a slow or closed output must not stop the recording."""

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue[tuple[bool, str] | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, name="assay-print", daemon=True)
        self._thread.start()

    def line(self, text: str) -> None:
        """A line of the script, to stdout."""
        self._queue.put((False, text))

    def note(self, text: str) -> None:
        """A message of the program, to stderr."""
        self._queue.put((True, text))

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(5.0)

    def _run(self) -> None:
        closed: set[bool] = set()
        while (item := self._queue.get()) is not None:
            error, text = item
            if error in closed:
                continue
            try:
                _write(sys.stderr if error else sys.stdout, text + "\n")
            except (OSError, ValueError):
                closed.add(error)


class _Follower:
    """Print the output of the script, and find its end in the telemetry."""

    def __init__(self, printer: _Printer) -> None:
        self.number: int | None = None
        self.ended = threading.Event()
        self.tail = threading.Event()  # samples of each group from after the end are here
        self.boot: int | None = None
        self.times: tuple[int | None, int | None] = (None, None)  # start and end of the run
        self._printer = printer
        self._current: int | None = None
        self._restarted = False
        self._early: list[str] = []
        self._runs: dict[int, list[int | None]] = {}
        self._groups: tuple[tm.Group, ...] = ()
        self._last: dict[int, int] = {}  # the time of the last sample of each group
        self._lock = threading.Lock()

    def follow(self, number: int) -> None:
        """Set the number of the run, when start returns. Messages can be there already."""
        with self._lock:
            self.number = number
            if self._current == number:
                for line in self._early:
                    self._printer.line(line)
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
                self._groups = body.groups
                for event in body.states:
                    self._event(event)
            elif self._restarted:
                return
            elif isinstance(body, tm.Event):
                self._event(body)
            elif isinstance(body, tm.Block) and body.group < len(self._groups):
                group = self._groups[body.group]
                size = _SIZES.get(group.type, 0) * len(group.channels)
                count = len(body.data) // size if size and body.encoding == 0 else 1
                self._last[body.group] = body.at + max(count - 1, 0) * body.period
                self._apply()

    def tail_wait(self) -> float:
        """How long to wait for the last samples. Times of the telemetry are in microseconds."""
        period = max((g.period for g in self._groups), default=0) / 1e6
        return min(max(_TAIL_WAIT[0], 2 * period + 0.5), _TAIL_WAIT[1])

    def tail_missing(self) -> list[str]:
        """The groups that sent samples, but none from after the end."""
        with self._lock:
            end = self.times[1]
            if end is None:
                return []
            return [self._groups[g].name for g, at in self._last.items() if at < end]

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
                self._printer.line(str(event.value))
        elif event.kind == "end" and event.value is not None and self._current is not None:
            self._runs[self._current][1] = event.at
        self._apply()

    def _apply(self) -> None:
        if self.number is not None and self.number in self._runs:
            start, end = self._runs[self.number]
            self.times = (start, end)
            if end is not None:
                self.ended.set()
                if all(self._last.get(g, -1) >= end for g in range(len(self._groups))):
                    self.tail.set()


@dataclass
class _Interrupts:
    count: int = 0
    hold: bool = False  # while the end of the run is saved


@contextmanager
def _interrupts() -> Iterator[_Interrupts]:
    """Count Ctrl-C and SIGTERM. The third one ends the program."""
    state = _Interrupts()

    def handle(number: int, frame: FrameType | None) -> None:
        state.count += 1
        if state.count >= 3 and not state.hold:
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


def _text(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8", "replace")


def _save(file: BinaryIO, data: bytes) -> None:
    file.write(data)
    file.flush()
    os.fsync(file.fileno())


def _claim(path: Path, record: dict[str, Any]) -> None:
    """Make the record of a new run. Only one process can make it."""
    try:
        file = path.open("xb")
    except FileExistsError as error:
        raise AssayError(f"{path.parent} already has a run. Use another folder.") from error
    try:
        with file:
            _save(file, _text(record))
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _write_record(path: Path, record: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as file:
        _save(file, _text(record))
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

    The folder "out" and its run.json exist before the script starts, and stay, however the run
    ends.
    """
    scripts = Scripts(device)
    text = path.read_bytes()
    if not text:
        raise AssayError(f"The script {path} is empty")
    name = script_name(device, path, name)
    start = device.description.method("script.start")
    assert start is not None
    start.check({"name": name, "values": values})
    if (out / RECORD).exists() or (out / RECORDING).exists():
        raise AssayError(f"{out} already has a run. Use another folder.")

    printer = _Printer()
    reader = None
    try:
        if telemetry_url is not None:
            reader = _open_telemetry(device, telemetry_url, printer)
        with _interrupts() as interrupts:
            try:
                scripts.upload(name, text)
            except Busy as error:
                raise _busy(error) from error
            if interrupts.count:
                raise KeyboardInterrupt
            record = _new_record(device, path, name, text, values, _now())
            out.mkdir(parents=True, exist_ok=True)
            _claim(out / RECORD, record)
            return _recorded(scripts, name, values, out, record, reader, printer, interrupts)
    finally:
        if reader is not None:
            reader.close()
        printer.close()


def _busy(error: Busy) -> Busy:
    return Busy(f"Another script runs: {error.reason}. To end it, use: assay stop", code=error.code)


def _open_telemetry(device: Device, url: str, printer: _Printer) -> TelemetryReader:
    def changed(connected: bool, reason: str) -> None:
        if connected:
            printer.note("The telemetry is back")
        else:
            printer.note(f"The telemetry connection is broken: {reason}")
            printer.note("The recording has a gap. Trying again.")

    reader = TelemetryReader(url, on_connection=changed)
    try:
        hello = reader.open()
    except ConnectionLost as error:
        raise ConnectionLost(
            f"{error}. For a firmware without telemetry, use --no-telemetry."
        ) from error
    if hello.boot is not None and hello.boot != device.client.hello.boot:
        reader.close()
        raise AssayError(
            "The telemetry comes from another device, or from another start of it, than the RPC. "
            "Nothing was started."
        )
    return reader


@dataclass
class _Outcome:
    sent: bool = False  # the call "start" can have gone to the device
    run: RunId | None = None
    result: RunResult | None = None
    note: str | None = None  # why the result is unknown
    session_lost: bool = False


def _recorded(
    scripts: Scripts,
    name: str,
    values: dict[str, Any],
    out: Path,
    record: dict[str, Any],
    reader: TelemetryReader | None,
    printer: _Printer,
    interrupts: _Interrupts,
) -> int:
    """The part of a run from the moment its folder exists."""
    outcome = _Outcome()
    follower = _Follower(printer)
    recorder = None
    file = None
    if reader is not None:
        try:
            file = (out / RECORDING).open("xb", buffering=0)
        except BaseException:
            (out / RECORD).unlink(missing_ok=True)  # nothing started, and this file is ours
            raise
        recorder = Recorder(reader, file, follower.message, printer.note)
    failure: BaseException | None = None
    try:
        if recorder is not None:
            recorder.start()
        _run(scripts, name, values, out, record, outcome, follower, interrupts)
        if recorder is not None and outcome.result is not None:
            # The device says "end" at once, and sends the last samples a short time later.
            if follower.ended.wait(_END_WAIT) and outcome.result.result != "refused":
                follower.tail.wait(follower.tail_wait())
    except BaseException as error:
        failure = error
        raise
    finally:
        interrupts.hold = True
        if recorder is not None and file is not None:
            recorder.stop()
            file.close()
        complete = _end_record(record, outcome, failure, follower, recorder)
        _write_record(out / RECORD, record)

    run = outcome.run
    assert run is not None
    printer.close()  # all lines of the script come before the summary
    if record["result"] == "refused":
        say(f"Run {run.number}: refused, setup() and main() did not run.")
        say(f"The values do not fit: {record['error']}")
    else:
        why = f": {record['error']}" if record["error"] else ""
        say(f"Run {run.number}: {record['result']}{why}")
    if not complete:
        say(f"The recording has gaps or no end, see {out / RECORD}")
    if follower.boot not in (None, run.boot):
        say("The telemetry comes from another start of a device than the run")
    if record["result"] == "done" and not complete:
        return EXIT_INCOMPLETE
    return EXIT_CODES.get(record["result"], EXIT_UNKNOWN)


def _end_record(
    record: dict[str, Any],
    outcome: _Outcome,
    failure: BaseException | None,
    follower: _Follower,
    recorder: Recorder | None,
) -> bool:
    """Put the end of the run into the record. Return False if the recording is not complete."""
    result = outcome.result
    record["end"] = _now()
    if result is not None:
        record["result"], record["error"] = result.result, result.error
    elif failure is None:
        record["result"], record["error"] = "unknown", outcome.note
    else:
        why = "Interrupted by the user" if isinstance(failure, KeyboardInterrupt) else str(failure)
        refused = isinstance(failure, DeviceError) or (
            isinstance(failure, CallError) and not failure.sent
        )
        if not outcome.sent or (outcome.run is None and refused):
            record["result"], record["error"] = "not_started", why
        else:
            record["result"] = "unknown"
            started = "" if outcome.run else "Nobody knows if the script started. "
            record["error"] = started + why
    record["duration_ms"] = result.duration_ms if result else None
    record["session_lost"] = outcome.session_lost
    if recorder is None:
        return True
    missing = follower.tail_missing()
    complete = follower.ended.is_set() and not missing and recorder.error is None
    complete = complete and not (recorder.lost or recorder.reader.reconnects or recorder.unreadable)
    record["device"]["telemetry_boot"] = follower.boot
    record["device_time_us"] = {"start": follower.times[0], "end": follower.times[1]}
    record["recording"] = {
        "file": RECORDING,
        "complete": complete,
        "messages": recorder.messages,
        "bytes": recorder.bytes,
        "lost": recorder.lost,
        "reconnects": recorder.reader.reconnects,
        "unreadable": recorder.unreadable,
        "has_end": follower.ended.is_set(),
        "last_samples_missing": missing,
        "error": str(recorder.error) if recorder.error else None,
    }
    return complete


def _run(
    scripts: Scripts,
    name: str,
    values: dict[str, Any],
    out: Path,
    record: dict[str, Any],
    outcome: _Outcome,
    follower: _Follower,
    interrupts: _Interrupts,
) -> None:
    """Start and wait for the result."""
    if interrupts.count:
        raise KeyboardInterrupt
    record["start"] = _now()
    outcome.sent = True
    try:
        run = scripts.start(name, values)
    except Busy as error:
        raise _busy(error) from error
    outcome.run = run
    record["run"] = {"boot": run.boot, "number": run.number}
    try:
        _write_record(out / RECORD, record)
    except OSError as error:  # the script runs: go on, the end can still be saved
        say(f"Cannot write {out / RECORD}: {error}")
    say(f"Run {run.number} of {name!r} started")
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
                    say(f"{what} the script")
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
                    say("The session with the device was lost, so the device stops the script.")
            except (BadState, NotFound) as error:
                outcome.note = error.reason
                return
            except AssayError as error:
                outcome.note = str(error)
                return
            time.sleep(_POLL)
    except KeyboardInterrupt:
        outcome.note = "Interrupted by the user"
