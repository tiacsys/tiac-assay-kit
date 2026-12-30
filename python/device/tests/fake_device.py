# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""A device in Python for the tests.

ReplayDevice plays the session of messages.txt, the examples of the contract, byte by byte.
"""

from __future__ import annotations

import socket
import struct
import threading
from pathlib import Path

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
