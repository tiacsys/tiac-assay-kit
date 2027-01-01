# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Run one script on the device and save its data.

    run = Run(device, "dose.lua", "runs/dose-1", values={"volume": 3}, telemetry=url)
    run.start()
    report = run.wait()

A Run has threads of its own: one follows the script, and two call the functions of the caller.
stop() and abort() can come from any thread.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, BinaryIO

from . import telemetry as tm
from .calls import Dispatcher
from .device import Device
from .errors import (
    AssayError,
    BadParameter,
    BadState,
    Busy,
    CallError,
    DeviceError,
    Failed,
    NotFound,
    SessionLost,
)
from .scripts import RunId, RunResult, Scripts

_LOG = logging.getLogger(__name__)

RECORD = "run.json"
RECORDING = "recording.cbor"
SCRIPT = "script.lua"
# Space that is kept free, so that the result can be saved on a full disk
_RESERVE = ".reserve"
_RESERVE_BYTES = 64 * 1024

_POLL = 0.3  # seconds between two questions for the result
_END_WAIT = 3.0  # how long the telemetry can be behind the result
# The device sends the last samples up to its block time (200 ms by default) after the end.
_TAIL = 1.0  # seconds
_ABORT_WAIT = 3.0  # for the result of a script that the run ends
_MESSAGES_WAITING = 1000  # for on_message
_NO_SPACE = "(error -28)"  # ENOSPC of the device


class RunCancelled(AssayError):
    """stop() came before the script was started. Nothing ran, and nothing was saved."""


@dataclass(frozen=True)
class RunReport:
    """How a run ended.

    "result" is the result of the script ("done", "failed", "stopped", "aborted", "refused"),
    "not_started" or "unknown". "complete" is false if the recording misses data, and
    "same_script" is false if the device ran another script than the file. Both are None if this
    is not known, for example without telemetry. "record" is the content of run.json, and "saved"
    is false if it could not be written. "failure" is the exception that ended the run.
    "messages_dropped" counts the messages that on_message did not get, because it was too slow.
    """

    result: str
    run: RunId | None
    complete: bool | None
    same_script: bool | None
    record: dict[str, Any]
    saved: bool
    failure: BaseException | None
    messages_dropped: int = 0


class Run:
    """One run of a script. Use it once.

    "script" is the Lua file, "out" the folder for the data. "telemetry" is the address of the
    telemetry; without it there is no recording and no output of the script. "on_line" gets each
    line of the script and "on_note" each message about the run, one after the other in a thread
    of the Run. "on_message" gets each telemetry message in another thread, for a live view. The
    recording does not wait for them. No call follows after wait() returned the report.

    "tail" is the time to record after the end of the script, for the last samples. If the Run
    cannot follow the script to its end, or after give_up(), it aborts the script, except with
    "leave_running". With "delete_script", it deletes the script on the device at the end.
    """

    def __init__(
        self,
        device: Device,
        script: str | Path,
        out: str | Path,
        *,
        values: Mapping[str, Any] | None = None,
        name: str | None = None,
        telemetry: str | None = None,
        on_line: Callable[[str], None] | None = None,
        on_note: Callable[[str], None] | None = None,
        on_message: Callable[[tm.Message], None] | None = None,
        client: Mapping[str, str] | None = None,
        tail: float = _TAIL,
        leave_running: bool = False,
        delete_script: bool = False,
    ) -> None:
        self.device = device
        self.script = Path(script)
        self.out = Path(out)
        self.values = dict(values or {})
        self.name = name
        self.telemetry = telemetry
        self.run_id: RunId | None = None
        self._client = dict(client or {})
        self._on_line = on_line
        self._on_note = on_note
        self._on_message = on_message
        self._requested = 0  # 1: stop, 2: abort. Set without a lock, also in a signal handler.
        self._give_up = False
        self._tail = tail
        self._leave_running = leave_running
        self._delete_script = delete_script
        self._uploaded = False
        self._session = 0  # the session that runs the script
        self._record: dict[str, Any] = {}
        self._report: RunReport | None = None
        self._done = threading.Event()
        self._started = False
        self._files: list[Path] = []  # made by this run
        self._reader: tm.TelemetryReader | None = None
        self._recorder: tm.Recorder | None = None
        self._recording: BinaryIO | None = None
        self._lines = Dispatcher("assay-lines")
        self._live = Dispatcher("assay-live", limit=_MESSAGES_WAITING)
        self._follower = _Follower(self._line, self._message)

    # ---- From any thread ----

    def stop(self) -> None:
        """Stop the script, so that its teardown() runs."""
        self._requested = max(self._requested, 1)

    def abort(self) -> None:
        """End the script without teardown()."""
        self._requested = 2

    def give_up(self, *, leave_running: bool | None = None) -> None:
        """Do not wait for the script any more. Abort it, and save what is there.

        With "leave_running", the script goes on at the device. A call that waits for the device
        ends first. To end it at once, close the device.
        """
        if leave_running is not None:
            self._leave_running = leave_running
        self._give_up = True

    def wait(self, timeout: float | None = None) -> RunReport | None:
        """Return the report, or None if the run did not end in this time."""
        if not self._started:
            raise AssayError("The run is not started")
        self._done.wait(timeout)
        return self._report

    # ---- The start, in the thread of the caller ----

    def start(self) -> None:
        """Check, upload, make the folder and start the script.

        An error before the folder exists raises here, and leaves no folder. All later errors are
        in the report.
        """
        if self._started or self._files:
            raise AssayError("A Run can start only once")
        try:
            self._prepare()
        except BaseException:
            self._release()
            self._delete()
            for path in self._files:
                path.unlink(missing_ok=True)
            raise
        self._started = True
        threading.Thread(target=self._work, name="assay-run", daemon=True).start()

    def _prepare(self) -> None:
        # A new run takes the session of now as its own.
        self.device.client.accept_session()
        scripts = Scripts(self.device)
        text = self.script.read_bytes()
        if not text:
            raise AssayError(f"The script {self.script} is empty")
        name = self.name = script_name(self.device, self.script, self.name)
        method = self.device.description.method("script.start")
        assert method is not None
        method.check({"name": name, "values": self.values})
        for file in (RECORD, RECORDING, SCRIPT):
            if (self.out / file).exists():
                raise AssayError(f"{self.out} already has a {file}. Use another folder.")
        if self.telemetry is not None:
            self._reader = self._open_telemetry(self.telemetry)
        try:
            scripts.upload(name, text)
        except Busy as error:
            raise _busy(error) from error
        except Failed as error:
            if _NO_SPACE not in error.reason:
                raise
            raise Failed(
                f"{error.reason}: the file system of the device is full. Delete scripts, or let "
                "each run delete its own (delete_script, or assay-device run --delete-script)",
                code=error.code,
            ) from error
        self._uploaded = True
        sent = zlib.crc32(text)
        for entry in scripts.list():
            if entry.name == name and entry.version not in (None, sent):
                raise AssayError(
                    f"The device has another script {name!r} than the one that was sent. "
                    "Nothing was started."
                )
        if self._requested or self._give_up:
            raise RunCancelled("Stopped before the start")

        self._record = self._new_record(name, text)
        self.out.mkdir(parents=True, exist_ok=True)
        # The record is first: only one process can make it.
        self._create(RECORD, _text(self._record))
        self._create(SCRIPT, text)
        self._create(_RESERVE, bytes(_RESERVE_BYTES))
        if self._reader is not None:
            path = self.out / RECORDING
            self._recording = path.open("xb", buffering=0)
            self._files.append(path)
            self._recorder = tm.Recorder(
                self._reader, self._recording, self._follower.message, self._note
            )
            self._recorder.start()

    def _create(self, file: str, data: bytes) -> None:
        path = self.out / file
        try:
            stream = path.open("xb")
        except FileExistsError as error:
            raise AssayError(f"{self.out} already has a {file}. Use another folder.") from error
        self._files.append(path)
        with stream:
            _save(stream, data)

    def _open_telemetry(self, url: str) -> tm.TelemetryReader:
        def changed(connected: bool, reason: str) -> None:
            if connected:
                self._note("The telemetry is back")
            else:
                self._note(f"The telemetry connection is broken: {reason}")
                self._note("The recording has a gap. Trying again.")

        reader = tm.TelemetryReader(url, on_connection=changed)
        hello = reader.open()
        if hello.boot is not None and hello.boot != self.device.client.hello.boot:
            reader.close()
            raise AssayError(
                "The telemetry comes from another device, or from another start of it, than the "
                "RPC. Nothing was started."
            )
        return reader

    def _new_record(self, name: str, text: bytes) -> dict[str, Any]:
        hello = self.device.client.hello
        record: dict[str, Any] = {
            "run": None,
            "device": {
                "name": hello.device,
                "description": f"{hello.checksum:#010x}",
                "app": hello.app,  # the version of the firmware
            },
            "library": {"name": "tiacsys-assay-device", "version": _library_version()},
            "start": _now(),
            "end": None,
            "result": None,
            "error": None,
            "values": self.values,
            "params": None,  # the values that the script used, with its defaults
            "script": {
                "name": name,
                "file": SCRIPT,
                "source": self.script.name,
                "size": len(text),
                "sha256": hashlib.sha256(text).hexdigest(),
                "crc32": zlib.crc32(text),
                "version": None,  # CRC-32 of the script that ran, as the device reports it
            },
        }
        if self._client:
            record["client"] = self._client
        return record

    # ---- The thread of the run ----

    def _work(self) -> None:
        outcome = _Outcome()
        failure: BaseException | None = None
        saved = False
        complete: bool | None = None
        same: bool | None = None
        try:
            try:
                self._execute(outcome)
            except BaseException as error:
                failure = error
            finally:
                self._release()
                self._delete()
            same = self._check_version(outcome.result)
            complete = self._end_record(outcome, failure)
            saved = self._save_record()
        except BaseException as error:  # the caller must get a report
            _LOG.exception("Cannot end the run")
            failure = failure or error
        finally:
            self._live.close(idle=1.0, total=2.0)
            self._lines.close(idle=5.0)
            self._report = RunReport(
                self._record.get("result") or "unknown",
                self.run_id,
                complete,
                same,
                self._record,
                saved,
                failure,
                self._live.dropped,
            )
            self._done.set()

    def _execute(self, outcome: _Outcome) -> None:
        scripts = Scripts(self.device)
        if self._requested or self._give_up:
            raise RunCancelled("Stopped before the start")
        self._record["start"] = _now()
        self._session = self.device.client.session
        outcome.sent = True
        try:
            run = scripts.start(self._record["script"]["name"], self.values)
        except Busy as error:
            raise _busy(error) from error
        except CallError as error:
            if error.sent:  # the script can run, and nobody else would end it
                self._end_left(scripts, outcome)
            raise
        self._started_as(run)
        try:
            _replace(self.out / RECORD, _text(self._record))
        except OSError as error:  # the script runs: go on, the end can still be saved
            self._note(f"Cannot write {self.out / RECORD}: {error}")
        self._note(f"Run {run.number} of {self._record['script']['name']!r} started")
        self._follower.follow(run.number)  # prints the lines that are there already
        self._follow(scripts, run, outcome)
        if outcome.result is None:
            self._end_left(scripts, outcome)
        if self._recorder is not None and outcome.result is not None:
            self._wait_for_the_last_samples(outcome.result)

    def _started_as(self, run: RunId) -> None:
        self.run_id = run
        self._record["run"] = {"boot": run.boot, "number": run.number}

    def _follow(self, scripts: Scripts, run: RunId, outcome: _Outcome) -> None:
        """Wait for the result. Without one, set the reason why it is unknown."""
        handled = 0
        while not self._give_up:
            try:
                if self.device.client.hello.boot != run.boot:
                    outcome.note = "The device started again during the run"
                    return
                if self.device.client.session != self._session and not outcome.session_lost:
                    outcome.session_lost = True
                    self._note("The session with the device was lost, so it stops the script.")
                if self._requested > handled:
                    handled = self._requested
                    what, end = ("Stop", scripts.stop)
                    if handled > 1:
                        what, end = ("Abort", scripts.abort)
                    self._note(f"{what} the script")
                    # NotFound: it ended already, and the result says how.
                    with contextlib.suppress(NotFound):
                        end(run)
                outcome.result = scripts.result(run)
                if outcome.result is not None:
                    return
            except SessionLost:
                continue  # the check of the session above says it
            except (BadState, NotFound) as error:
                outcome.note = error.reason
                return
            except AssayError as error:
                outcome.note = str(error)
                return
            time.sleep(_POLL)
        outcome.note = "Interrupted by the user"

    def _end_left(self, scripts: Scripts, outcome: _Outcome) -> None:
        """Abort a script that the run cannot follow, and get its result if that works."""
        client = self.device.client
        if self._leave_running or client.session != self._session:
            return  # after a lost session, the device stops the script itself
        try:
            run = self.run_id
            if run is None:  # "start" had no answer
                status = scripts.status()
                if not status.running or status.name != self._record["script"]["name"]:
                    return
                run = status.run
                self._started_as(run)
            if client.hello.boot != run.boot:
                return
            self._note("Abort the script, the run cannot follow it")
            with contextlib.suppress(NotFound):
                scripts.abort(run)
            end = time.monotonic() + _ABORT_WAIT
            while outcome.result is None and time.monotonic() < end:
                outcome.result = scripts.result(run)
                time.sleep(0.05)
        except AssayError as error:
            self._note(f"Cannot end the script, it can still run: {error}")

    def _wait_for_the_last_samples(self, result: RunResult) -> None:
        if not self._follower.ended.wait(_END_WAIT) or result.result == "refused":
            return
        end = time.monotonic() + self._tail
        while time.monotonic() < end and not self._give_up:
            time.sleep(0.05)

    def _delete(self) -> None:
        """Delete the script on the device, if the caller wants that."""
        if not (self._delete_script and self._uploaded):
            return
        self._uploaded = False
        try:
            Scripts(self.device).delete(str(self.name))
        except AssayError as error:
            self._note(f"Cannot delete the script {self.name!r} on the device: {error}")

    def _release(self) -> None:
        """Stop the recording and close the telemetry."""
        if self._recorder is not None:
            self._recorder.stop()
        elif self._reader is not None:
            self._reader.close()
        if self._recording is not None and not self._recording.closed:
            try:
                os.fsync(self._recording.fileno())
            except OSError as error:
                self._note(f"Cannot save the recording: {error}")
                if self._recorder is not None:
                    self._recorder.error = self._recorder.error or error
            self._recording.close()

    def _check_version(self, result: RunResult | None) -> bool | None:
        """Return False if the device ran another script than the file, None if not known."""
        if result is None or not result.version:  # 0: not known yet
            return None
        self._record["script"]["version"] = result.version
        if result.version == self._record["script"]["crc32"]:
            return True
        self._note("The device ran another version of the script than this file")
        return False

    def _end_record(self, outcome: _Outcome, failure: BaseException | None) -> bool | None:
        """Put the end of the run into the record. Return False if data is missing."""
        record, result = self._record, outcome.result
        record["end"] = _now()
        if result is not None:
            record["result"], record["error"] = result.result, result.error
            if result.result == "aborted" and self._give_up:
                record["error"] = "The run was given up"
        elif self._give_up and outcome.sent:
            record["result"], record["error"] = "unknown", "Interrupted by the user"
        elif failure is None:
            record["result"], record["error"] = "unknown", outcome.note
        else:
            interrupted = isinstance(failure, KeyboardInterrupt)
            why = "Interrupted by the user" if interrupted else str(failure)
            refused = isinstance(failure, DeviceError) or (
                isinstance(failure, CallError) and not failure.sent
            )
            if not outcome.sent or (self.run_id is None and refused):
                record["result"], record["error"] = "not_started", why
            else:
                record["result"] = "unknown"
                started = "" if self.run_id else "Nobody knows if the script started. "
                record["error"] = started + why
        record["duration_ms"] = result.duration_ms if result else None
        record["session_lost"] = outcome.session_lost
        record["params"] = self._follower.params or None
        record["params_cut"] = sorted(self._follower.cut)  # too long for the telemetry
        recorder, follower = self._recorder, self._follower
        if recorder is None:
            return None
        if self.run_id is not None and follower.boot not in (None, self.run_id.boot):
            self._note("The telemetry comes from another start of a device than the run")
        complete = follower.ended.is_set() and recorder.error is None
        complete = complete and not (
            recorder.lost or recorder.reader.reconnects or recorder.unreadable
        )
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
            "error": str(recorder.error) if recorder.error else None,
        }
        return complete

    def _save_record(self) -> bool:
        path, reserve = self.out / RECORD, self.out / _RESERVE
        data = _text(self._record)
        _sync_folder(self.out)  # the new files are on the disk before the record says so
        try:
            _replace(path, data)
        except OSError:
            # Perhaps the disk is full: free the space that was kept for this.
            reserve.unlink(missing_ok=True)
            try:
                _replace(path, data)
            except OSError as error:
                self._note(f"Cannot write {path}: {error}. Its content was:")
                self._note(data.decode("utf-8", "replace"))
                return False
        reserve.unlink(missing_ok=True)
        _sync_folder(self.out)
        return True

    # ---- The functions of the caller ----

    def _note(self, text: str) -> None:
        self._lines.put(self._on_note, text)

    def _line(self, text: str) -> None:
        self._lines.put(self._on_line, text)

    def _message(self, message: tm.Message) -> None:
        self._live.put(self._on_message, message)


def script_name(device: Device, path: Path, name: str | None = None) -> str:
    """The name of the script on the device: the file name without its suffix."""
    result = name or path.stem
    begin = device.description.method("script.begin")
    for param in begin.params if begin else ():
        if param.name == "name":
            try:
                param.check(result)
            except BadParameter as error:
                raise BadParameter(f"{error.reason}. Give the script another name.", "name") from (
                    error
                )
    return result


def parse_param(text: str) -> tuple[str, Any, bool]:
    """Read "name=value" as the event "param" of the telemetry has it.

    The last part is True if the device cut a long text: its value ends with "..." there.
    """
    name, _, value = text.partition("=")
    if value in ("true", "false"):
        return name, value == "true", False
    if value.startswith('"'):
        whole = len(value) >= 2 and value.endswith('"')
        body = value[1:-1] if whole else value[1:].removesuffix("...")
        escapes = {"n": "\n", "r": "\r", "t": "\t"}
        result, rest = [], iter(body)
        for char in rest:
            if char == "\\":
                char = next(rest, "")
                if char == "x":
                    code = next(rest, "") + next(rest, "")
                    with contextlib.suppress(ValueError):
                        code = chr(int(code, 16))
                    char = code
                else:
                    char = escapes.get(char, char)
            result.append(char)
        return name, "".join(result), not whole
    for kind in (int, float):
        with contextlib.suppress(ValueError):
            number = kind(value)
            if number - number == 0:  # not "nan" or "inf", which JSON does not have
                return name, number, False
    return name, value, False


def _library_version() -> str:
    return version("tiacsys-assay-device")


def _busy(error: Busy) -> Busy:
    return Busy(f"Another script runs: {error.reason}", code=error.code)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _text(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8", "replace")


def _save(file: BinaryIO, data: bytes) -> None:
    file.write(data)
    file.flush()
    os.fsync(file.fileno())


def _replace(path: Path, data: bytes) -> None:
    """Change a file in one step, so that it is always complete."""
    temporary = path.with_suffix(".tmp")
    try:
        with temporary.open("wb") as file:
            _save(file, data)
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def _sync_folder(folder: Path) -> None:
    """Save the names in a folder, where the system can do this."""
    try:
        descriptor = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError as error:
        _LOG.warning("Cannot save the folder %s: %s", folder, error)
    finally:
        os.close(descriptor)


@dataclass
class _Outcome:
    sent: bool = False  # the call "start" can have gone to the device
    result: RunResult | None = None
    note: str | None = None  # why the result is unknown
    session_lost: bool = False


class _Follower:
    """Find the output, the values and the end of one run in the telemetry."""

    def __init__(
        self, on_line: Callable[[str], None], on_message: Callable[[tm.Message], None]
    ) -> None:
        self.number: int | None = None
        self.ended = threading.Event()
        self.boot: int | None = None
        self.times: tuple[int | None, int | None] = (None, None)  # start and end of the run
        self.params: dict[str, Any] = {}
        self.cut: set[str] = set()  # names of values that the device cut
        self._on_line = on_line
        self._on_message = on_message
        self._current: int | None = None
        self._restarted = False
        self._early: dict[int, list[str]] = {}  # lines before start returned, of each run
        self._runs: dict[int, list[int | None]] = {}
        self._params: dict[int, dict[str, tuple[Any, bool]]] = {}
        self._lock = threading.Lock()

    def follow(self, number: int) -> None:
        """Set the number of the run, when start returns. Messages can be there already."""
        with self._lock:
            self.number = number
            for line in self._early.pop(number, []):
                self._on_line(line)
            self._early.clear()
            self._apply()

    def message(self, message: tm.Message) -> None:
        self._on_message(message)
        body = message.body
        with self._lock:
            if isinstance(body, tm.Hello):
                if self.boot is not None and body.boot != self.boot:
                    # The numbers of the runs begin again. Nothing more belongs to this run.
                    self._restarted = True
                    self.boot = body.boot
                if self._restarted:
                    return
                self.boot = body.boot
                for event in body.states:
                    self._event(event)
            elif self._restarted:
                return
            elif isinstance(body, tm.Event):
                self._event(body)

    def _event(self, event: tm.Event) -> None:
        if event.source != "script":
            return
        if event.kind == "run" and isinstance(event.value, int):
            self._current = event.value
            self._runs.setdefault(event.value, [event.at, None])
        elif event.kind == "param" and self._current is not None:
            name, value, cut = parse_param(str(event.value))
            self._params.setdefault(self._current, {})[name] = (value, cut)
        elif event.kind == "print" and self._current is not None:
            if self.number is None:
                self._early.setdefault(self._current, []).append(str(event.value))
            elif self.number == self._current:
                self._on_line(str(event.value))
        elif event.kind == "end" and event.value is not None and self._current is not None:
            self._runs[self._current][1] = event.at
        self._apply()

    def _apply(self) -> None:
        if self.number is None:
            return
        params = self._params.get(self.number, {})
        self.params = {name: value for name, (value, _) in params.items()}
        self.cut = {name for name, (_, cut) in params.items() if cut}
        if self.number in self._runs:
            start, end = self._runs[self.number]
            self.times = (start, end)
            if end is not None:
                self.ended.set()
