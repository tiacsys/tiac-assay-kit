# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Read the telemetry over its WebSocket, see telemetry.cddl.

A recording is all messages one after the other. A gap is visible: the device sends "lost", and
after a broken connection a new "hello" comes.
"""

from __future__ import annotations

import io
import logging
import os
import struct
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import cbor2
from websockets.exceptions import ConnectionClosed, InvalidURI, WebSocketException
from websockets.sync.client import ClientConnection, connect

from .errors import AssayError, ConnectionLost, ProtocolError, Refused

_LOG = logging.getLogger(__name__)

DEFAULT_PORT = 8080
_CLOSE_BUSY = 4000
_CLOSE_TOO_LARGE = 4001


@dataclass(frozen=True)
class Channel:
    name: str
    unit: str
    scale: float
    offset: float


@dataclass(frozen=True)
class Group:
    name: str
    type: str
    period: int
    channels: tuple[Channel, ...]


@dataclass(frozen=True)
class Event:
    """An event, or the change of a state. Times are in microseconds since the start."""

    at: int
    source: str
    kind: str
    value: Any


@dataclass(frozen=True)
class Hello:
    device: str
    boot: int | None
    groups: tuple[Group, ...]
    states: tuple[Event, ...]
    now: int


@dataclass(frozen=True)
class Block:
    """Samples of one group without a gap. "group" is the index in Hello.groups."""

    group: int
    at: int
    period: int
    encoding: int
    data: bytes

    def samples(self, group: Group) -> list[tuple[int, tuple[float, ...]]]:
        """Return (time, values) of each sample, with scale and offset."""
        code = {"i16": "h", "i32": "i", "f32": "f"}.get(group.type)
        if code is None or self.encoding != 0:
            raise ProtocolError(f"Unknown type {group.type} or encoding {self.encoding}")
        layout = struct.Struct("<" + code * len(group.channels))
        if not group.channels or len(self.data) % layout.size:
            raise ProtocolError(f"A block of {len(self.data)} bytes does not fit {group.name}")
        return [
            (
                self.at + n * self.period,
                tuple(raw * c.scale + c.offset for raw, c in zip(row, group.channels, strict=True)),
            )
            for n, row in enumerate(layout.iter_unpack(self.data))
        ]


@dataclass(frozen=True)
class Lost:
    """The device dropped samples of a group, or events if "group" is None."""

    first: int
    last: int
    group: int | None
    count: int


@dataclass(frozen=True)
class Unknown:
    """A message of a later version."""

    content: Any


Body = Hello | Block | Event | Lost | Unknown


@dataclass(frozen=True)
class Message:
    raw: bytes
    body: Body


def decode_message(raw: bytes) -> Message:
    try:
        return Message(raw, _body(cbor2.loads(raw)))
    except Exception as error:
        raise ProtocolError(f"Not a message of the telemetry: {error!r}") from error


def _number(value: Any) -> int:
    if not isinstance(value, int):
        raise TypeError(f"not a whole number: {value!r}")
    return value


def _event(value: Sequence[Any]) -> Event:
    return Event(_number(value[1]), value[2], value[3], value[4])


def _body(value: Any) -> Body:
    kind = value[0]
    if kind == 0:
        hello = value[1]
        if hello["version"] != 1:
            raise ProtocolError(f"Telemetry version {hello['version']} is unknown")
        groups = tuple(
            Group(
                g["name"],
                g["type"],
                _number(g["period"]),
                tuple(
                    Channel(c["name"], c["unit"], c["scale"], c["offset"]) for c in g["channels"]
                ),
            )
            for g in hello["groups"]
        )
        states = tuple(_event(e) for e in hello["states"])
        return Hello(hello["device"], hello.get("boot"), groups, states, hello["now"])
    if kind == 1:
        group, at, period, encoding, data = value[1:6]
        if not isinstance(data, bytes):
            raise TypeError("the samples are not bytes")
        return Block(_number(group), _number(at), _number(period), _number(encoding), data)
    if kind == 2:
        return _event(value)
    if kind == 3:
        return Lost(*value[1:5])
    return Unknown(value)


def read_recording(path: str | Path) -> Iterator[Message]:
    """Read the messages of a recording. Stop with ProtocolError at a damaged part."""
    data = Path(path).read_bytes()
    stream = io.BytesIO(data)
    decoder = cbor2.CBORDecoder(stream, read_size=1)
    while (start := stream.tell()) < len(data):
        try:
            decoder.decode()
        except cbor2.CBORDecodeError as error:
            raise ProtocolError(f"The recording is damaged at byte {start}") from error
        yield decode_message(data[start : stream.tell()])


def telemetry_url(host: str, port: int = DEFAULT_PORT) -> str:
    return f"ws://{f'[{host}]' if ':' in host else host}:{port}/telemetry"


class TelemetryReader:
    """Read the messages. After a broken connection, connect again until close().

    The device has one reader at a time. Read all the time: else the device drops data, and
    sends "lost".

    "on_connection" is called in the thread that reads: with False and the reason when the
    connection breaks, and with True when it is back.
    """

    def __init__(
        self, url: str, *, on_connection: Callable[[bool, str], None] | None = None
    ) -> None:
        self.url = url
        self.on_connection = on_connection
        self.connected = False
        self.reconnects = 0
        self._socket: ClientConnection | None = None
        self._first: bytes | None = None
        self._closed = threading.Event()
        self._process = os.getpid()

    def open(self) -> Hello:
        """Connect and return the hello of the device. read() returns it again."""
        try:
            self._socket, message = self._connect()
        except (OSError, WebSocketException) as error:
            raise ConnectionLost(f"Cannot read the telemetry at {self.url}: {error}") from error
        self._first = message.raw
        self.connected = True
        assert isinstance(message.body, Hello)
        return message.body

    def _connect(self) -> tuple[ClientConnection, Message]:
        try:
            # __enter__ because websockets 17 wants "with", and this connection stays open
            socket = connect(
                self.url,
                open_timeout=5,
                close_timeout=1,
                ping_interval=5,
                ping_timeout=15,
                max_size=2**20,
                proxy=None,
            ).__enter__()
        except InvalidURI as error:
            raise AssayError(f"Not a WebSocket address: {self.url}") from error
        try:
            message = decode_message(self._receive(socket, 5.0))
            if not isinstance(message.body, Hello):
                raise ProtocolError("The telemetry does not start with hello")
        except BaseException:
            socket.close()
            raise
        return socket, message

    def _receive(self, socket: ClientConnection, timeout: float) -> bytes:
        try:
            data = socket.recv(timeout)
        except ConnectionClosed as error:
            code = error.rcvd.code if error.rcvd else None
            if code == _CLOSE_BUSY:
                raise Refused("The telemetry has another reader, maybe the live page") from error
            if code == _CLOSE_TOO_LARGE and error.rcvd:
                raise ProtocolError(error.rcvd.reason) from error
            raise
        # The service sends binary messages. Text gives a message that cannot be read.
        return data.encode() if isinstance(data, str) else data

    def read_raw(self, timeout: float) -> bytes | None:
        """Return the bytes of the next message, or None after the timeout.

        While the connection is broken, each call tries to connect again and can return None.
        """
        if self._first is not None:
            data, self._first = self._first, None
            return data
        if self._socket is None:
            return self._reconnect(timeout)
        try:
            return self._receive(self._socket, timeout)
        except TimeoutError:
            return None
        except (OSError, WebSocketException, ProtocolError, Refused) as error:
            self._socket.close()
            self._socket = None
            self._changed(False, str(error))
            return None

    def read(self, timeout: float) -> Message | None:
        """Return the next message, or None. Raise ProtocolError for one that cannot be read."""
        data = self.read_raw(timeout)
        return None if data is None else decode_message(data)

    def _reconnect(self, timeout: float) -> bytes | None:
        if self._closed.is_set():
            self._closed.wait(timeout)
            return None
        try:
            self._socket, message = self._connect()
        except (OSError, WebSocketException, AssayError) as error:
            _LOG.debug("The telemetry is not back: %s", error)
            self._closed.wait(min(timeout, 0.2))
            return None
        self.reconnects += 1
        self._changed(True, "")
        return message.raw

    def _changed(self, connected: bool, reason: str) -> None:
        self.connected = connected
        if not connected:
            _LOG.warning("The telemetry connection is broken: %s", reason)
        if self.on_connection is not None:
            try:
                self.on_connection(connected, reason)
            except Exception:
                _LOG.exception("on_connection failed")

    def stop_reconnecting(self) -> None:
        self._closed.set()

    def close(self) -> None:
        self._closed.set()
        self.connected = False
        # After a fork, the connection belongs to the parent: close() would end it.
        if self._socket is not None and os.getpid() == self._process:
            self._socket.close()
            self._socket = None

    def __enter__(self) -> TelemetryReader:
        if self._socket is None:
            self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Recorder:
    """Write the raw messages to a file in a thread of its own, until stop().

    The bytes go into the file first. A message that cannot be read, or an exception in
    "on_message", does not stop the recording. "on_message" runs in this thread: it must be fast.
    After an error of the file, "error" is set, nothing more is written, and "on_message" still
    gets the messages.

    Give a file without buffer (buffering=0), so that a full disk leaves only complete messages.
    """

    def __init__(
        self,
        reader: TelemetryReader,
        file: BinaryIO,
        on_message: Callable[[Message], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.reader = reader
        self.messages = 0
        self.bytes = 0
        self.lost = 0  # dropped items that the device reported
        self.unreadable = 0  # messages in the file that this library cannot read
        self.error: Exception | None = None  # why the file is not complete
        self._file = file
        self._on_message = on_message
        self._on_error = on_error
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="assay-telemetry", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Stop the thread and close the reader. The file stays open."""
        self._stop.set()
        self.reader.stop_reconnecting()
        if self._thread.ident is not None:
            self._thread.join(15)
        self.reader.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data = self.reader.read_raw(0.1)
                if data is not None:
                    self._take(data)
            except Exception as error:  # never stop for one message
                _LOG.exception("Cannot read the telemetry")
                self._report(f"Cannot read the telemetry: {error}")
                self._stop.wait(0.2)

    def _take(self, data: bytes) -> None:
        if self.error is None:
            self._write(data)
        try:
            message = decode_message(data)
        except ProtocolError as error:
            self.unreadable += 1
            if self.unreadable == 1:
                self._report(str(error))
            return
        if isinstance(message.body, Lost):
            self.lost += message.body.count
        if self._on_message is not None:
            try:
                self._on_message(message)
            except Exception:
                _LOG.exception("on_message failed")

    def _write(self, data: bytes) -> None:
        try:
            view = memoryview(data)
            while view:
                view = view[self._file.write(view) or 0 :]
            self._file.flush()
        except (OSError, ValueError) as error:
            self.error = error
            self._report(f"The recording stopped: {error}")
            try:
                self._file.truncate(self.bytes)  # no half message at the end
            except (OSError, ValueError):
                pass
            return
        self.messages += 1
        self.bytes += len(data)

    def _report(self, text: str) -> None:
        _LOG.error("%s", text)
        if self._on_error is not None:
            try:
                self._on_error(text)
            except Exception:
                _LOG.exception("on_error failed")
