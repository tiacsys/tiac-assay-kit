# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""The command "assay-device"."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from types import FrameType
from typing import Any

from assay_device import (
    AssayError,
    BadParameter,
    Device,
    NoMethod,
    NotFound,
    OutOfRange,
    Refused,
    Scripts,
    telemetry_url,
)
from assay_device.transport import split_address

from . import values
from .run import EXIT_UNKNOWN, run_script, say

EXIT_USAGE = 2
_LOG = logging.getLogger(__name__)

# A session of a program that just ended without "bye" blocks a new one for this time.
_REFUSED_WAIT = 6.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="assay-device", description="Work with an assay device.")
    parser.add_argument(
        "--device",
        default=os.environ.get("ASSAY_DEVICE", "127.0.0.1"),
        help="host or host:port of the RPC (default: ASSAY_DEVICE or 127.0.0.1)",
    )
    parser.add_argument(
        "--telemetry",
        default=os.environ.get("ASSAY_TELEMETRY"),
        help="address of the telemetry (default: ws://HOST:8080/telemetry)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="show the log")
    commands = parser.add_subparsers(dest="command", required=True)

    methods = commands.add_parser("methods", help="show what the device offers")
    methods.add_argument("name", nargs="?", help="a group, or group.method")
    form = methods.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true", help="print the description as JSON")
    form.add_argument("--save", type=Path, metavar="FILE", help="save the description as JSON")

    call = commands.add_parser("call", help="call one method")
    call.add_argument("method", help="group.method, for example heater.set")
    call.add_argument("params", nargs="*", metavar="name=value")
    call.add_argument(
        "--keep-open", action="store_true", help="keep the connection open until Ctrl-C"
    )

    run = commands.add_parser("run", help="run a script and save its data")
    run.add_argument("script", type=Path, help="the Lua file")
    run.add_argument("values", nargs="*", metavar="name=value", help="parameters of the script")
    run.add_argument("--out", type=Path, required=True, help="folder for the data of this run")
    run.add_argument("--name", help="name of the script on the device")
    run.add_argument(
        "--delete-script", action="store_true", help="delete the script on the device at the end"
    )
    run.add_argument(
        "--no-telemetry",
        action="store_true",
        help="for a firmware without telemetry: no recording and no output of the script",
    )

    stop = commands.add_parser("stop", help="stop the running script")
    stop.add_argument("--abort", action="store_true", help="end it without teardown()")
    return parser


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _parser()
    args, rest = parser.parse_known_args(argv)
    # argparse does not take name=value after an option that follows the method.
    if rest and args.command == "call" and not any(text.startswith("-") for text in rest):
        args.params += rest
    elif rest:
        parser.error(f"unrecognized arguments: {' '.join(rest)}")
    return args


def _command(args: argparse.Namespace) -> int:
    script_values: dict[str, Any] = {}
    if args.command == "run":
        script_values = {k: values.guess(v) for k, v in values.split(args.values).items()}
        if not args.script.is_file():
            print(f"assay-device: there is no file {args.script}", file=sys.stderr)
            return EXIT_USAGE

    lost = threading.Event()  # the session is gone, or the device

    def state_changed(state: str) -> None:
        if state in ("lost", "session-lost"):
            lost.set()

    with Device.connect(
        args.device, name="assay-device", refused_wait=_REFUSED_WAIT, on_state=state_changed
    ) as device:
        if args.command == "methods":
            if args.save:
                device.description.save(args.save)
            elif args.json:
                print(device.description.to_json(), end="")
            else:
                device.help(args.name)
        elif args.command == "call":
            method = device.description.method(args.method)
            if method is None:
                raise NoMethod(f"There is no method {args.method}. See: assay-device methods")
            result = device.call(args.method, values.typed(method, args.params))
            for item in method.result:
                value = result.get(item.name)
                unit = f" {item.unit}" if item.unit and value is not None else ""
                print(f"{item.name} = {'-' if value is None else value}{unit}", flush=True)
            if args.keep_open:
                return _keep_open(device, lost)
        elif args.command == "run":
            url = args.telemetry or telemetry_url(split_address(args.device)[0])
            if args.no_telemetry:
                url = None
            return run_script(
                device, url, args.script, script_values, args.out, args.name, args.delete_script
            )
        else:
            return _stop(Scripts(device), args.abort)
    return 0


def _keep_open(device: Device, lost: threading.Event) -> int:
    """Keep the session until Ctrl-C or SIGTERM, or until it is lost."""
    interrupted = False

    def handle(number: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = True

    old = {}
    if threading.current_thread() is threading.main_thread():
        old = {s: signal.signal(s, handle) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        say("assay-device: the connection stays open. Press Ctrl-C to end it.")
        while not interrupted and not lost.is_set():
            time.sleep(0.1)
        # Here, so that a second Ctrl-C does not stop the goodbye.
        device.close()
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)
    if interrupted:
        return 0
    say(
        "assay-device: the connection to the device is lost. The device may have switched off what "
        "this call had switched on."
    )
    return EXIT_UNKNOWN


def _stop(scripts: Scripts, abort: bool) -> int:
    status = scripts.status()
    if not status.running:
        print("No script runs", file=sys.stderr)
        return 0
    try:
        if abort:
            scripts.abort(status.run)
        else:
            scripts.stop(status.run)
    except NotFound:
        print(f"Run {status.run.number} ended already", file=sys.stderr)
        return 0
    what = "Abort" if abort else "Stop"
    print(f"{what} of {status.name!r}, run {status.run.number}", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.CRITICAL, format="assay-device: %(message)s"
    )
    try:
        port = split_address(args.device)[1]
    except ValueError:
        port = 0
    if not 0 < port < 65536:
        print(f"assay-device: --device is host or host:port, not {args.device!r}", file=sys.stderr)
        return EXIT_USAGE
    try:
        return _command(args)
    except Refused as error:
        print(f"assay-device: {error}", file=sys.stderr)
        if args.command == "stop":
            print(
                'assay-device: to stop a script of "assay-device run", press Ctrl-C there',
                file=sys.stderr,
            )
        return EXIT_UNKNOWN
    except (BadParameter, OutOfRange) as error:
        print(f"assay-device: {error}", file=sys.stderr)
        return EXIT_USAGE
    except (AssayError, OSError) as error:
        print(f"assay-device: {type(error).__name__}: {error}", file=sys.stderr)
        return EXIT_UNKNOWN
    except KeyboardInterrupt:
        return 130
    except Exception as error:  # Python would end with 1, which means "the script failed"
        print(f"assay-device: internal error: {type(error).__name__}: {error}", file=sys.stderr)
        _LOG.info("Traceback", exc_info=True)
        return EXIT_UNKNOWN


if __name__ == "__main__":
    sys.exit(main())
