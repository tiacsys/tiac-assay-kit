# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""The command "assay-device run": print what a Run of the library tells, and give the exit code."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from types import FrameType
from typing import Any, TextIO

from assay_device import Busy, ConnectionLost, Device, Run, RunCancelled, RunReport

# The exit code from the result of the script
EXIT_CODES = {"done": 0, "failed": 1, "stopped": 3, "aborted": 4, "refused": 6}
EXIT_UNKNOWN = 5
EXIT_INCOMPLETE = 7  # the script is done, but the recording is not complete
EXIT_INTERRUPTED = 130
_GIVE_UP_WAIT = 10.0  # seconds for the end of the run after "give up"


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


def line(text: str) -> None:
    """A line of the script. A closed stdout, for example "| head", is not an error."""
    try:
        _write(sys.stdout, text + "\n")
    except (OSError, ValueError):
        pass


def say(text: str) -> None:
    """A message of the program."""
    try:
        _write(sys.stderr, text + "\n")
    except (OSError, ValueError):
        pass


@contextmanager
def _interrupts(run: Run) -> Iterator[None]:
    """Ctrl-C and SIGTERM: stop the script, then abort it, then give up."""
    count = 0

    def handle(number: int, frame: FrameType | None) -> None:
        nonlocal count
        count += 1
        if count == 1:
            run.stop()
        elif count == 2:
            run.abort()
        else:
            raise KeyboardInterrupt

    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {s: signal.signal(s, handle) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def run_script(
    device: Device,
    telemetry_url: str | None,
    path: Path,
    values: dict[str, Any],
    out: Path,
    name: str | None = None,
    delete_script: bool = False,
) -> int:
    """Run the script, print its output and return the exit code."""
    run = Run(
        device,
        path,
        out,
        values=values,
        name=name,
        telemetry=telemetry_url,
        on_line=line,
        on_note=say,
        delete_script=delete_script,
        client={"name": "assay-device", "version": version("tiacsys-assay-device")},
    )
    with _interrupts(run):
        try:
            run.start()
        except RunCancelled:
            return EXIT_INTERRUPTED
        except Busy as error:
            raise Busy(
                f"{error.reason}. To end it, use: assay-device stop", code=error.code
            ) from error
        except ConnectionLost as error:
            if "telemetry" not in str(error):
                raise
            raise ConnectionLost(
                f"{error}. For a firmware without telemetry, use --no-telemetry."
            ) from error
        report = _wait(run, device)
    return _end(report, out)


def _wait(run: Run, device: Device) -> RunReport:
    """Wait for the report. A third Ctrl-C gives up, and a fourth one does not wait."""
    given_up: float | None = None
    while True:
        try:
            if report := run.wait(0.2):
                return report
            if given_up is not None and time.monotonic() - given_up > _GIVE_UP_WAIT:
                device.close()  # ends a call that waits
        except KeyboardInterrupt:
            if given_up is None:
                say("Give up: abort the script and save the data")
                run.give_up()
                given_up = time.monotonic()
            else:
                device.close()


def _end(report: RunReport, out: Path) -> int:
    failure = report.failure
    if isinstance(failure, KeyboardInterrupt):
        return EXIT_INTERRUPTED
    if failure is not None:
        say(f"assay-device: {type(failure).__name__}: {failure}")
        if isinstance(failure, Busy):
            say("assay-device: to end that script, use: assay-device stop")
        return EXIT_UNKNOWN
    run = report.run
    if run is None:
        say(f"The script did not start: {report.record.get('error')}")
        return EXIT_UNKNOWN
    error = report.record["error"]
    if report.result == "refused":
        say(f"Run {run.number}: refused, setup() and main() did not run.")
        say(f"The values do not fit: {error}")
    else:
        say(f"Run {run.number}: {report.result}{f': {error}' if error else ''}")
    if report.complete is False:
        say(f"The recording has gaps or no end, see {out / 'run.json'}")
    if not report.saved or report.same_script is False:
        return EXIT_UNKNOWN
    if report.result == "done" and report.complete is False:
        return EXIT_INCOMPLETE
    return EXIT_CODES.get(report.result, EXIT_UNKNOWN)
