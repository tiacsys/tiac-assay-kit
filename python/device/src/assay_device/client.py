# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""The protocol of the RPC service, on any transport.

One thread reads the messages, sends the signs of life, sends a call again, and connects again.
Thus the session stays while the program of the user does other work.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import codec
from .calls import Dispatcher
from .errors import (
    AssayError,
    CallError,
    CallTimeout,
    ConnectionLost,
    ProtocolError,
    Refused,
    SessionLost,
    device_error,
)
from .transport import Transport

_LOG = logging.getLogger(__name__)

_ERROR_MALFORMED = 1
_ERROR_VERSION = 2
_ERROR_REFUSED = 3
_ERROR_CLOSED = 4

# Without a message from the device for this number of intervals, the client connects again.
_SILENT_INTERVALS = 2
# The pause after a bad answer, so that a faulty device is not asked again and again at once
_BAD_ANSWER_PAUSE = 1.0


@dataclass(frozen=True)
class Claim:
    """Controlling methods return "busy", except in the group "free"."""

    reason: str
    free: str | None


@dataclass(frozen=True)
class Hello:
    device: str
    boot: int
    session: int
    resumed: bool
    checksum: int
    items: int
    size: int
    interval: float  # seconds
    missed: int
    claim: Claim | None
    app: str | None = None  # the version of the firmware, if the device says it


@dataclass(frozen=True)
class Event:
    group: str
    name: str
    value: Any


def _claim(value: Any) -> Claim | None:
    return None if value is None else Claim(value["reason"], value["free"])


def _hello(value: Mapping[str, Any]) -> Hello:
    try:
        boot, session = value["session"]
        interval, missed = value["interval"], value["missed"]
        counts = (value["checksum"], value["items"], value["size"])
        numbers = (boot, session, *counts, interval, missed)
        if not all(isinstance(n, int) for n in numbers) or not isinstance(value["device"], str):
            raise TypeError("a field has the wrong type")
        if interval <= 0 or missed <= 0:
            raise ValueError("interval and missed must be more than 0")
        app = value.get("app")
        return Hello(
            device=value["device"],
            boot=boot,
            session=session,
            resumed=bool(value["resumed"]),
            checksum=value["checksum"],
            items=value["items"],
            size=value["size"],
            interval=interval / 1000,
            missed=missed,
            claim=_claim(value["claim"]),
            app=None if app is None else str(app),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProtocolError(f"The hello of the device is not complete: {error}") from error


class _Request:
    def __init__(self, ident: int, data: bytes) -> None:
        self.ident = ident
        self.data = data
        self.sent_at: float | None = None
        self.attempted = False  # true from the first try to send it
        self.done = threading.Event()
        self.answer: list[Any] = []
        self.error: AssayError | None = None

    def fail(self, error: AssayError) -> None:
        self.error = error
        self.done.set()


class Client:
    """A session with one device.

    Create it with a function that opens a transport. The client calls it again after a broken
    connection.

    "on_event" gets the events of the device, and "on_state" the state of the connection:
    "disconnected", "connected" (the same session again), "session-lost" (a new session: the
    device stopped the script of the old one), "lost" and "closed". Both run in one thread of
    their own, one after the other. A slow one does not disturb the session.

    "session" counts the sessions of this client. A call with a session raises SessionLost if
    the client has another one now. A call that was on the way when the session ended always
    raises SessionLost. With "raise_after_loss", each thread also gets this error at its next
    call, for a program with one thread that does not look at "session" or "on_state".
    """

    def __init__(
        self,
        connect: Callable[[], Transport],
        *,
        name: str = "assay_device",
        on_event: Callable[[Event], None] | None = None,
        on_state: Callable[[str], None] | None = None,
        hello_timeout: float = 5.0,
        refused_wait: float = 0.0,
        reconnect_timeout: float = 15.0,
        call_timeout: float = 30.0,
        raise_after_loss: bool = False,
    ) -> None:
        self._connect = connect
        self._name = name
        self._on_event = on_event
        self._on_state = on_state
        self._raise_after_loss = raise_after_loss
        self._calls = Dispatcher("assay-events", limit=1000)
        self._hello_timeout = hello_timeout
        self._refused_wait = refused_wait
        self._reconnect_timeout = reconnect_timeout
        self._call_timeout = call_timeout

        self._hello: Hello | None = None
        self._claim: Claim | None = None
        self._transport: Transport | None = None
        self._request: _Request | None = None
        self._last_id = 0
        self._last_sent = 0.0
        self._heard = 0.0
        self._session_number = 1  # counts the sessions of this client
        self._seen = threading.local()  # the session of the last call of each thread
        self._lost = False
        self._dead: AssayError | None = None
        self._closing = threading.Event()
        self._bye = threading.Event()
        self._state = threading.RLock()  # transport, request and what belongs to them
        self._send_lock = threading.Lock()
        self._call_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._process = os.getpid()

    # ---- Public ----

    @property
    def hello(self) -> Hello:
        """The last hello of the device."""
        if self._hello is None:
            raise ConnectionLost("The client is not open")
        return self._hello

    @property
    def claim(self) -> Claim | None:
        return self._claim

    @property
    def session(self) -> int:
        """The number of the session: 1 at first, one more after each loss."""
        return self._session_number

    @property
    def connected(self) -> bool:
        return self._transport is not None

    @property
    def lost(self) -> bool:
        """True while nothing comes from the device for "missed" intervals.

        The client continues to connect.
        """
        return self._lost

    def accept_session(self) -> None:
        """With "raise_after_loss": this thread knows the session of now."""
        self._seen.session = self._session_number

    def open(self) -> Hello:
        """Connect and start the session.

        Raise Refused if the device has another client. With "refused_wait", try again for this
        time first.
        """
        if self._thread is not None:
            raise AssayError("The client is already open")
        self._process = os.getpid()
        deadline = time.monotonic() + self._refused_wait
        unanswered = False
        while True:
            try:
                transport, hello = self._handshake(None)
                break
            except TimeoutError as error:
                # The device can have a session that this client does not know.
                if unanswered:
                    raise ConnectionLost("The device does not answer") from error
                unanswered = True
                deadline = time.monotonic() + self._reconnect_timeout
            except Refused:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))
            except OSError as error:
                raise ConnectionLost(f"Cannot connect to the device: {error}") from error
        self._transport = transport
        self._hello = hello
        self._claim = hello.claim
        self._thread = threading.Thread(target=self._run, name="assay-rpc", daemon=True)
        self._thread.start()
        return hello

    def close(self) -> None:
        """End the session with "bye". The device then stops a script of this session."""
        thread = self._thread
        if os.getpid() != self._process:
            # After a fork: the session belongs to the parent. Send nothing.
            self._transport = None
            return
        if thread is None or self._closing.is_set():
            return
        with self._state:
            transport = self._transport
        if transport is not None and self._send(transport, codec.encode([codec.BYE])):
            if threading.current_thread() is not thread:
                self._bye.wait(2.0)
        self._closing.set()
        if threading.current_thread() is thread:  # the thread ends by itself
            return
        thread.join(5.0)
        with self._state:
            self._drop()
            if self._request is not None and not self._request.done.is_set():
                self._request.fail(
                    ConnectionLost("The client is closed", sent=self._request.attempted)
                )
        self._notify("closed")
        self._calls.close(idle=2.0, total=2.0)

    def __enter__(self) -> Client:
        if self._thread is None:
            self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def call(
        self, group: str, method: str, params: Mapping[str, Any], *, session: int | None = None
    ) -> dict[str, Any]:
        """Call a method without a check of the parameters. Return the fields of the result.

        With "session", raise SessionLost if the client has another session now, and do not
        send the call.
        """
        answer = self._exchange(
            lambda i: [codec.CALL, i, group, method, dict(params)], session=session
        )
        if answer[0] != codec.RESULT:
            raise ProtocolError("The answer to a call is not a result", sent=True)
        fields: dict[str, Any] = answer[2]
        return fields

    def describe(self, index: int) -> bytes:
        """Return one item of the description, as the device encodes it."""
        answer = self._exchange(lambda i: [codec.DESCRIBE, i, index])
        if answer[0] != codec.DESCRIPTION:
            raise ProtocolError("The answer to describe is not a description", sent=True)
        content: bytes = answer[2]
        return content

    # ---- Calls ----

    def _exchange(
        self, build: Callable[[int], list[Any]], *, session: int | None = None
    ) -> list[Any]:
        if os.getpid() != self._process:
            raise AssayError("This client belongs to the parent process. Open a new one.")
        # Taken before the wait for other calls: the session that this thread knows
        seen = getattr(self._seen, "session", self._session_number)
        self._seen.session = seen
        with self._call_lock:
            old = self._request
            # A call with a timeout, or an interrupted one, is still on the way.
            if old is not None and not old.done.wait(self._call_timeout):
                raise CallTimeout(
                    "The device did not answer the call before this one. This call was not sent."
                )
            with self._state:
                if self._dead is not None:
                    raise self._dead
                if self._lost and self._transport is None:
                    raise ConnectionLost("The device is lost. This call was not sent.")
                if self._thread is None or self._closing.is_set():
                    raise ConnectionLost("The client is not open")
                lost = self._raise_after_loss and seen != self._session_number
                if lost or session not in (None, self._session_number):
                    self._seen.session = self._session_number
                    raise SessionLost("The session was lost. This call was not sent.")
                self._last_id = self._last_id % 0xFFFFFFFF + 1
                request = _Request(self._last_id, codec.encode(build(self._last_id)))
                if len(request.data) > self.hello.size:
                    raise device_error(
                        6,
                        f"The call has {len(request.data)} bytes, the device accepts "
                        f"{self.hello.size}",
                        None,
                    )
                self._request = request
                self._transmit(request)
            if not request.done.wait(self._call_timeout):
                with self._state:
                    if not request.done.is_set():
                        timeout = CallTimeout(
                            f"No answer in {self._call_timeout} s", sent=request.attempted
                        )
                        # A call that was not sent ends here. A sent one stays open.
                        if not request.attempted:
                            request.fail(timeout)
                        raise timeout
            if request.error is not None:
                if isinstance(request.error, SessionLost):
                    self._seen.session = self._session_number
                raise request.error
            if request.answer[0] == codec.ERROR:
                _, _, code, reason, wrong = request.answer[:5]
                raise device_error(code, reason, wrong)
            return request.answer

    def _transmit(self, request: _Request) -> None:
        transport = self._transport
        if transport is None:
            return
        request.attempted = True
        if self._send(transport, request.data):
            request.sent_at = time.monotonic()

    def _send(self, transport: Transport, data: bytes) -> bool:
        try:
            with self._send_lock:
                transport.send(data)
                self._last_sent = time.monotonic()
        except OSError as error:
            _LOG.info("Cannot send: %s", error)
            return False
        return True

    # ---- The thread of the client ----

    def _handshake(self, resume: list[int] | None) -> tuple[Transport, Hello]:
        transport = self._connect()
        try:
            keys: dict[str, Any] = {"version": codec.VERSION, "client": self._name}
            if resume is not None:
                keys["resume"] = resume
            transport.send(codec.encode([codec.OPEN, keys]))
            self._last_sent = time.monotonic()
            deadline = time.monotonic() + self._hello_timeout
            while (wait := deadline - time.monotonic()) > 0:
                data = transport.receive(wait)
                if data is None:
                    continue
                message = codec.decode(data)
                if message[0] == codec.HELLO:
                    return transport, _hello(message[1])
                if message[0] == codec.ERROR:
                    code, reason = message[2], message[3]
                    if code == _ERROR_REFUSED:
                        raise Refused(
                            f"{reason}. The other client can also be this program, if it has "
                            "an open Device that it did not close."
                        )
                    raise ProtocolError(reason)
            raise TimeoutError("No hello from the device")
        except (ValueError, IndexError, TypeError, KeyError) as error:
            transport.close()
            raise ProtocolError(f"Not a valid answer of the device: {error}") from error
        except BaseException:
            transport.close()
            raise

    def _run(self) -> None:
        self._heard = time.monotonic()
        try:
            while not self._closing.is_set():
                transport = self._transport
                if transport is None:
                    self._reconnect()
                    continue
                hello = self.hello
                try:
                    data = transport.receive(min(hello.interval / 4, 0.25))
                    if data is not None:
                        self._heard = time.monotonic()
                        self._handle(codec.decode(data))
                except OSError as error:
                    if not self._bye.is_set():
                        _LOG.warning("Connection broken: %s", error)
                    self._disconnect()
                    if self._bye.is_set():
                        break
                    continue
                except (ValueError, KeyError, IndexError, TypeError) as error:
                    _LOG.warning("Bad answer of the device: %s", error)
                    self._fail_call(
                        ProtocolError, f"The answer of the device is not valid: {error}"
                    )
                    self._disconnect()
                    self._closing.wait(_BAD_ANSWER_PAUSE)
                    continue
                now = time.monotonic()
                # A method that runs long also causes this. The session continues then.
                if now - self._heard > hello.interval * _SILENT_INTERVALS:
                    _LOG.info("Nothing from the device, connect again")
                    self._disconnect()
                    continue
                with self._state:
                    if self._transport is not transport or self._bye.is_set():
                        continue
                    if now - self._last_sent >= hello.interval / 2:
                        self._send(transport, codec.encode([codec.ALIVE]))
                    request = self._request
                    if (
                        request is not None
                        and not request.done.is_set()
                        and (request.sent_at is None or now - request.sent_at >= hello.interval)
                    ):
                        self._transmit(request)
        except Exception as error:
            _LOG.exception("The thread of the client stopped")
            self._die(ConnectionLost, f"The client stopped: {error}")

    def _handle(self, message: list[Any]) -> None:
        kind = message[0]
        if kind in (codec.RESULT, codec.ERROR, codec.DESCRIPTION):
            ident = message[1]
            with self._state:
                request = self._request
                waiting = request is not None and not request.done.is_set()
                _check_answer(message)
                if kind == codec.ERROR and ident is None:
                    code, reason = message[2], message[3]
                    if code in (_ERROR_VERSION, _ERROR_REFUSED, _ERROR_CLOSED):
                        raise OSError(reason)
                    # "malformed": the call that waits has failed, also if the last message was
                    # a sign of life. Do not send it again.
                    if code == _ERROR_MALFORMED and request is not None and waiting:
                        request.fail(ProtocolError(f"The device reports: {reason}", sent=True))
                    else:
                        _LOG.error("The device reports: %s", reason)
                elif request is not None and waiting and ident == request.ident:
                    request.answer = message
                    request.done.set()
        elif kind == codec.BYE:
            self._bye.set()
        elif kind == codec.EVENT:
            _, group, name, value = message[:4]
            if group == "rpc" and name == "claim":
                value = self._claim = _claim(value)
            self._calls.put(self._on_event, Event(group, name, value))

    def _drop(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def _disconnect(self) -> None:
        with self._state:
            connected = self._transport is not None
            self._drop()
        if connected and not self._bye.is_set():
            self._notify("disconnected")

    def _notify(self, state: str) -> None:
        self._calls.put(self._on_state, state)

    def _die(self, kind: type[CallError], message: str) -> None:
        with self._state:
            # For the calls after this one: they were not sent
            self._dead = kind(message)
            self._drop()
            self._fail_call(kind, message)
        self._notify("lost")  # the client does not connect again

    def _reconnect(self) -> None:
        """Connect again until it works, and tell the user when the device is lost."""
        old = self.hello
        lost_at = self._heard + old.interval * old.missed
        # A method can run longer than the device counts as lost. The call waits for it.
        give_up = max(lost_at, time.monotonic() + self._reconnect_timeout)
        reason = "no attempt"
        while not self._closing.is_set():
            pause = 0.2
            try:
                transport, hello = self._handshake([old.boot, old.session])
            except Refused as error:
                reason, pause = str(error), 1.0
            except ProtocolError as error:
                self._die(ProtocolError, str(error))
                self._closing.wait()
                return
            except OSError as error:
                reason = str(error)
            else:
                self._heard = time.monotonic()
                self._resume(transport, hello)
                return
            now = time.monotonic()
            if not self._lost and now >= lost_at:
                _LOG.warning("The device is lost: %s", reason)
                self._lost = True
                self._notify("lost")
            if now >= give_up:
                self._fail_call(ConnectionLost, f"Cannot connect again: {reason}")
                pause = 1.0
            self._closing.wait(pause)

    def _fail_call(self, kind: type[CallError], message: str) -> None:
        with self._state:
            request = self._request
            if request is not None and not request.done.is_set():
                request.fail(kind(message, sent=request.attempted))

    def _resume(self, transport: Transport, hello: Hello) -> None:
        with self._state:
            self._transport = transport
            self._hello = hello
            self._claim = hello.claim
            self._lost = False
            request = self._request
            pending = request is not None and not request.done.is_set()
            if not hello.resumed:
                _LOG.warning("The session was lost, this is a new one")
                self._session_number += 1
                if request is not None and pending:
                    sent = request.attempted
                    state = "Nobody knows if the method ran." if sent else "It was not sent."
                    request.fail(SessionLost(f"The session was lost. {state}", sent=sent))
            elif request is not None and pending:
                self._transmit(request)
        self._notify("connected" if hello.resumed else "session-lost")


def _check_answer(message: list[Any]) -> None:
    """Raise ValueError if an answer does not have the form of the contract."""
    kind = message[0]
    if kind == codec.RESULT:
        good = len(message) >= 3 and isinstance(message[2], dict)
    elif kind == codec.DESCRIPTION:
        good = len(message) >= 3 and isinstance(message[2], bytes)
    else:
        good = len(message) >= 4 and isinstance(message[2], int) and isinstance(message[3], str)
        if good and message[1] is not None:
            good = len(message) >= 5 and isinstance(message[4], str | None)
    if not good:
        raise ValueError(f"A message of kind {kind} has the wrong form")
