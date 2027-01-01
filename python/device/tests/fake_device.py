# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Devices in Python for the tests. They follow rpc.cddl and telemetry.cddl.

ReplayDevice plays the session of messages.txt, the examples of the contract, byte by byte.
FakeDevice has sessions, claims and scripts, and can fail in different ways.
"""

from __future__ import annotations

import queue
import socket
import struct
import threading
import time
import zlib
from pathlib import Path

import cbor2
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

MESSAGES = Path(__file__).with_name("messages.txt")


def examples():
    """Return (kind, direction, name, bytes) of each example message."""
    result = []
    for line in MESSAGES.read_text().splitlines():
        if line and not line.startswith("#"):
            kind, direction, name, data = line.split()
            result.append((kind, direction, name, bytes.fromhex(data)))
    return result


class Link:
    def __init__(self, sock):
        self.sock = sock
        self._lock = threading.Lock()

    def send(self, data):
        with self._lock:
            try:
                self.sock.sendall(struct.pack(">I", len(data)) + data)
            except OSError:
                pass

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Server:
    """Accept TCP connections, and give each message to receive()."""

    def __init__(self):
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self.address = f"127.0.0.1:{self.port}"
        self.links = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self._server.accept()
            except OSError:
                return
            link = Link(sock)
            self.links.append(link)
            threading.Thread(target=self._read, args=(link,), daemon=True).start()

    def _read(self, link):
        stream = link.sock.makefile("rb")
        try:
            while len(head := stream.read(4)) == 4:
                self.receive(link, stream.read(struct.unpack(">I", head)[0]))
        except (OSError, ValueError):
            pass

    def receive(self, link, data):
        raise NotImplementedError

    def close(self):
        self._server.close()
        for link in self.links:
            link.close()


class ReplayDevice(Server):
    def __init__(self):
        self.script = [e for e in examples() if e[0] == "dialog"]
        self.next = 0
        self.previous = None
        self.seen = []  # names of the messages that the client sent correctly
        self.errors = []
        super().__init__()

    def _slow(self, data):
        """Change the interval in hello from 100 ms to 5 s: a slow PC must not reconnect."""
        return data.replace(b"hinterval\x18\x64", b"hinterval\x19\x13\x88")

    def receive(self, link, data):
        if data == bytes.fromhex("8107"):  # alive can come at any time
            link.send(data)
            return
        if data == self.previous:  # a repeated call
            return
        self.previous = data
        while self.script[self.next][2].startswith("alive"):
            self.next += 1
        _, _, name, expected = self.script[self.next]
        if data != expected:
            self.errors.append(f"{name}: got {data.hex()}, expected {expected.hex()}")
            print(self.errors[-1])
            link.close()
            return
        self.seen.append(name)
        self.next += 1
        while self.next < len(self.script) and self.script[self.next][1] == "<":
            if not self.script[self.next][2].startswith("alive"):
                link.send(self._slow(self.script[self.next][3]))
            self.next += 1


class DeviceFault(Exception):
    def __init__(self, code, reason, wrong=None):
        super().__init__(reason)
        self.code, self.reason, self.wrong = code, reason, wrong


def _param(name, kind, **more):
    return {"name": name, "type": kind, "unit": more.pop("unit", ""), "help": name, **more}


class Telemetry:
    """The WebSocket of the telemetry, for one reader."""

    def __init__(self, boot):
        self.boot = boot
        self.states = {}
        self.reader = None
        self._queue = queue.Queue()
        self._taken = threading.Lock()
        self._start = time.monotonic()
        self._server = serve(self._serve, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self._server.socket.getsockname()[1]}/telemetry"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def now(self):
        return int((time.monotonic() - self._start) * 1e6)

    def hello(self):
        group = {
            "name": "heater",
            "type": "i16",
            "period": 1000,
            "channels": [{"name": "temperature", "unit": "°C", "scale": 0.5, "offset": 0.0}],
        }
        content = {"version": 1, "device": "fake", "boot": self.boot, "groups": [group]}
        content.update(states=list(self.states.values()), now=self.now())
        return cbor2.dumps([0, content])

    def event(self, source, kind, value, *, state=True):
        message = [2, self.now(), source, kind, value]
        if state:
            self.states[source, kind] = message
        self.send(cbor2.dumps(message))

    def send(self, data):
        if self.reader is not None:
            self._queue.put(data)

    def block(self):
        self.send(cbor2.dumps([1, 0, self.now(), 1000, 0, bytes(4)]))

    def cut(self):
        self._queue.put(None)

    def block_readers(self, seconds):
        """Refuse each reader for this time, after the one that is there now."""

        def hold():
            with self._taken:
                time.sleep(seconds)

        threading.Thread(target=hold, daemon=True).start()
        self.cut()

    def _serve(self, websocket):
        if not self._taken.acquire(timeout=0.5):
            websocket.close(4000, "The device already has another reader.")
            return
        try:
            self._queue = queue.Queue()
            websocket.send(self.hello())
            self.reader = websocket
            while True:
                try:
                    data = self._queue.get(timeout=0.05)
                except queue.Empty:
                    websocket.ping()
                    continue
                if data is None:
                    return
                websocket.send(data)
        except ConnectionClosed:
            pass
        finally:
            self.reader = None
            self._taken.release()

    def close(self):
        self._server.shutdown()


class FakeDevice(Server):
    """A device with the groups "heater" and "script".

    The text of a script selects what it does: "fail", "wait" until stop, "stubborn" until
    abort, else it ends after a short time.
    """

    def __init__(self, interval=200, missed=10):
        self.interval, self.missed = interval, missed
        self.boot = 1000
        self.count = 0
        self.session = None
        self.last_heard = 0.0
        self.last_call = None
        self.claim = None
        self.calls = []  # "group.method" of each method that ran
        self.drop_answers = 0
        self.malformed_calls = 0
        self.bad_answers = 0  # results without their fields
        self.silent = False
        self.delay = 0.0  # of heater.set
        self.during_set = None
        self.files = {}
        self.has_files = True
        self.alives = 0  # signs of life
        self.byes = 0
        self.full = False  # no space for a script
        self.no_result = False  # script.result fails, the script goes on
        self.opens = 0
        self.refuse_until = 0.0
        self.stale_answers = 0  # an answer with another id comes first
        self.params = []  # "name=value" that the script uses
        self.version_that_runs = None  # as if another program replaced the script
        self.tail_delay = 0.05  # from "end" to the last block of samples, None: it never comes
        self.run = 0
        self.results = {}
        self.running = None
        self._upload = None
        self._lock = threading.RLock()
        self._end = threading.Event()
        self.telemetry = Telemetry(self.boot)
        super().__init__()
        threading.Thread(target=self._watch, daemon=True).start()

    # ---- Faults ----

    def cut(self):
        with self._lock:
            if self.session:
                self.session["link"].close()

    def reboot(self):
        self.boot += 1
        self.telemetry.boot = self.boot
        self.session, self.claim, self.last_call = None, None, None

    def lose_session(self):
        with self._lock:
            self._end_session()
            self.cut_all()

    def cut_all(self):
        for link in self.links:
            link.close()

    def set_claim(self, reason):
        with self._lock:
            self.claim = None if reason is None else {"reason": reason, "free": "script"}
            if self.session:
                event = [9, "rpc", "claim", self.claim]
                self.session["link"].send(cbor2.dumps(event))

    # ---- Messages ----

    def _watch(self):
        while not self._end.wait(0.02):
            if not self._lock.acquire(timeout=0.01):
                continue
            try:
                silent = time.monotonic() - self.last_heard
                if self.session and silent > self.interval * self.missed / 1000:
                    self._end_session()
            finally:
                self._lock.release()

    def _end_session(self):
        self.session, self.last_call = None, None
        if self.running is not None:
            self._finish(self.running, "stopped")

    def receive(self, link, data):
        if self.silent:
            return
        with self._lock:
            self._receive(link, cbor2.loads(data))
            self.last_heard = time.monotonic()

    def _error(self, link, ident, code, reason, wrong=None):
        link.send(cbor2.dumps([4, ident, code, reason, wrong]))

    def _receive(self, link, message):
        kind = message[0]
        if kind == 0:
            self._open(link, message[1])
            return
        if not self.session or self.session["link"] is not link:
            self._error(link, None, 4, "Send open first")
            link.close()
        elif kind == 7:
            self.alives += 1
            link.send(cbor2.dumps([7]))
        elif kind == 8:
            self.byes += 1
            link.send(cbor2.dumps([8]))
            self._end_session()
            link.close()
        elif kind == 5:
            content = cbor2.dumps(self.items()[message[2]])
            link.send(cbor2.dumps([6, message[1], content]))
        else:
            self._call(link, *message[1:])

    def _open(self, link, keys):
        resumed = False
        self.opens += 1
        if time.monotonic() < self.refuse_until:
            self._error(link, None, 3, "Another client")
            link.close()
            return
        if self.session:
            if keys.get("resume") != self.session["id"]:
                self._error(link, None, 3, "Another client can come back in 2000 ms")
                link.close()
                return
            resumed = True
        else:
            self.count += 1
            self.session = {"id": [self.boot, self.count]}
        self.session["link"] = link
        checksum = 0
        for item in self.items():
            checksum = zlib.crc32(cbor2.dumps(item), checksum)
        hello = {
            "version": 1,
            "device": "fake",
            "session": self.session["id"],
            "resumed": resumed,
            "checksum": checksum,
            "items": len(self.items()),
            "size": 256,
            "interval": self.interval,
            "missed": self.missed,
            "claim": self.claim,
        }
        link.send(cbor2.dumps([1, hello]))

    def _call(self, link, ident, group, method, params):
        if self.malformed_calls:
            # The answer to a sign of life comes first: the error is not about it.
            self.malformed_calls -= 1
            link.send(cbor2.dumps([7]))
            self._error(link, None, 1, "Not a message")
            return
        if self.stale_answers:
            self.stale_answers -= 1
            link.send(cbor2.dumps([3, ident + 1000, {"target": -1.0}]))
        if self.bad_answers:
            self.bad_answers -= 1
            link.send(cbor2.dumps([3, ident]))
            return
        if self.last_call and self.last_call[0] == ident:
            answer = self.last_call[1]
        else:
            try:
                self.calls.append(f"{group}.{method}")
                claimed = self.claim and group != self.claim["free"]
                if claimed and method != "state":
                    raise DeviceFault(8, self.claim["reason"])
                function = getattr(self, f"do_{group}_{method}")
                answer = [3, ident, function(**params) or {}]
            except DeviceFault as fault:
                answer = [4, ident, fault.code, fault.reason, fault.wrong]
            self.last_call = (ident, answer)
        if self.drop_answers:
            self.drop_answers -= 1
            return
        if self.session:
            # The link can be another one than at the start of the method.
            link.send(cbor2.dumps(answer))

    # ---- Methods ----

    def items(self):
        def method(name, access, params=(), result=()):
            item = {"method": name, "access": access, "help": f"Do {name}"}
            return {**item, "params": list(params), "result": list(result)}

        name = _param("name", "text", min=1, max=15)
        files = [
            method("begin", "controls", [name, _param("size", "u32"), _param("crc", "u32")]),
            method(
                "write",
                "controls",
                [_param("offset", "u32"), _param("data", "bytes", min=1, max=64)],
            ),
            method("finish", "controls"),
            method("delete", "controls", [name]),
        ]
        return [
            {"group": "heater", "help": "Keeps the block at a temperature"},
            method("set", "controls", [_param("target", "f32", unit="°C", min=4.0, max=95.0)]),
            method("state", "reads", result=[_param("target", "f32", unit="°C")]),
            {"group": "script", "help": "Runs scripts"},
            method(
                "list",
                "reads",
                [_param("index", "u32")],
                [
                    _param("name", "text"),
                    _param("file", "bool"),
                    _param("size", "u32"),
                    _param("version", "u32"),
                ],
            ),
            method(
                "start",
                "controls",
                [name, _param("values", "values", default={}, min=0, max=16)],
                [_param("run", "u32"), _param("boot", "i64")],
            ),
            method("stop", "always", [_param("run", "u32")]),
            method("abort", "always", [_param("run", "u32")]),
            method(
                "status",
                "reads",
                result=[
                    _param("running", "bool"),
                    _param("run", "u32"),
                    _param("boot", "i64"),
                    _param("name", "text"),
                ],
            ),
            method(
                "result",
                "reads",
                [_param("run", "u32")],
                [
                    _param("name", "text"),
                    _param("result", "text"),
                    _param("error", "text"),
                    _param("duration", "u32"),
                    _param("boot", "i64"),
                    _param("version", "u32"),
                ],
            ),
        ] + (files if self.has_files else [])

    target = None

    def do_heater_set(self, target):
        if self.during_set:
            self.during_set()
        time.sleep(self.delay)
        self.target = target

    def do_heater_state(self):
        return {"target": self.target}

    def do_script_begin(self, name, size, crc):
        if self.full:
            raise DeviceFault(11, "cannot write a file (error -28)")
        if self.running is not None:
            raise DeviceFault(8, f"script {self.name}, run {self.running}")
        self._upload = (name, size, crc, bytearray())

    def do_script_write(self, offset, data):
        if offset != len(self._upload[3]):
            raise DeviceFault(10, f"The next offset is {len(self._upload[3])}", "offset")
        self._upload[3].extend(data)

    def do_script_finish(self):
        name, size, crc, data = self._upload
        if len(data) != size or zlib.crc32(data) != crc:
            raise DeviceFault(10, "The script is not complete")
        self.files[name] = bytes(data)

    def do_script_delete(self, name):
        if self.files.pop(name, None) is None:
            raise DeviceFault(9, f"there is no script {name}", "name")

    def do_script_list(self, index):
        names = sorted(self.files)
        if index >= len(names):
            raise DeviceFault(9, f"there are {len(names)} scripts", "index")
        text = self.files[names[index]]
        return {"name": names[index], "file": True, "size": len(text), "version": zlib.crc32(text)}

    def do_script_start(self, name, values=None):
        if self.running is not None:
            raise DeviceFault(8, f"script {self.name}, run {self.running}")
        if name not in self.files:
            raise DeviceFault(9, f"there is no script {name}", "name")
        text = self.files[name].decode()
        self.run += 1
        self.version = self.version_that_runs or zlib.crc32(self.files[name])
        self.running, self.name = self.run, name
        self.values = values
        self.telemetry.event("script", "end", None)
        self.telemetry.event("script", "run", self.run)
        self.telemetry.event("script", "start", name)
        self.stubborn = "stubborn" in text
        if values and "params" not in text:
            threading.Timer(0.1, self._finish, (self.run, "refused")).start()
        else:
            for param in self.params:
                self.telemetry.event("script", "param", param, state=False)
            self.telemetry.event("script", "print", f"hello from {name}", state=False)
            self.telemetry.block()
            if "wait" not in text and not self.stubborn:
                result = "failed" if "fail" in text else "done"
                threading.Timer(0.2, self._finish, (self.run, result)).start()
        return {"run": self.run, "boot": self.boot}

    def _finish(self, run, result):
        with self._lock:
            if self.running != run:
                return
            self.running = None
            error = {"failed": "boom", "refused": "the script has no parameters"}.get(result)
            self.results[run] = {
                "name": self.name,
                "result": result,
                "error": error,
                "duration": 200,
            }
            self.telemetry.event("script", "end", result)
            if self.tail_delay is not None:
                threading.Timer(self.tail_delay, self.telemetry.block).start()

    def _must_run(self, run):
        if run != self.running:
            raise DeviceFault(9, f"run {run} does not run", "run")

    def do_script_stop(self, run):
        self._must_run(run)
        if not self.stubborn:
            self._finish(run, "stopped")

    def do_script_abort(self, run):
        self._must_run(run)
        self._finish(run, "aborted")

    def do_script_status(self):
        running = self.running is not None
        name = self.name if running else None
        return {"running": running, "run": self.run, "boot": self.boot, "name": name}

    def do_script_result(self, run):
        if self.no_result and run == self.running:
            raise DeviceFault(11, "cannot answer")
        if run > self.run:
            raise DeviceFault(9, f"there is no run {run}", "run")
        if run == self.running:
            empty = {"result": None, "error": None, "duration": 0}
            return {"name": self.name, **empty, "boot": self.boot, "version": 0}
        if run not in self.results or run <= self.run - 4:
            raise DeviceFault(10, f"the result of run {run} is not kept any more", "run")
        return {**self.results[run], "boot": self.boot, "version": self.version}

    def close(self):
        self._end.set()
        super().close()
        self.telemetry.close()
