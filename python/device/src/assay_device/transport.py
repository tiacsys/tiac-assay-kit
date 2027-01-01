# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Carry complete messages. The protocol in client.py does not know how."""

from __future__ import annotations

import selectors
import socket
import struct
import time
from typing import Protocol

DEFAULT_PORT = 8081

# No message of the service is longer than CONFIG_RPC_MESSAGE_SIZE can be.
_LIMIT = 65535


class Transport(Protocol):
    """A connection that moves complete messages.

    A serial line or RPMsg needs a class with these three functions. All raise OSError if the
    connection is broken. receive() raises ValueError for data that cannot be a message. send() and
    receive() can run in two threads.
    """

    def send(self, message: bytes) -> None: ...

    def receive(self, timeout: float) -> bytes | None:
        """Return the next message, or None if none is complete after the timeout."""
        ...

    def close(self) -> None: ...


class TcpTransport:
    """TCP with the length of each message in front, as 4 bytes, big endian."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, *, timeout: float = 5.0) -> None:
        self._socket = socket.create_connection((host, port), timeout=timeout)
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._buffer = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(self._socket, selectors.EVENT_READ)

    def send(self, message: bytes) -> None:
        try:
            self._socket.sendall(struct.pack(">I", len(message)) + message)
        except OSError:
            # A part of the message can be on the way. The next one must not follow it.
            self.close()
            raise

    def receive(self, timeout: float) -> bytes | None:
        deadline = time.monotonic() + timeout
        while True:
            if len(self._buffer) >= 4:
                (size,) = struct.unpack_from(">I", self._buffer)
                if size > _LIMIT:
                    raise ValueError(f"A message of {size} bytes is too long")
                if len(self._buffer) >= 4 + size:
                    message = bytes(self._buffer[4 : 4 + size])
                    del self._buffer[: 4 + size]
                    return message
            wait = max(0.0, deadline - time.monotonic())
            try:
                ready = self._selector.select(wait)
            except (ValueError, KeyError, RuntimeError) as error:
                raise OSError("The connection is closed") from error
            if not ready:
                return None
            data = self._socket.recv(4096)
            if not data:
                raise OSError("The device closed the connection")
            self._buffer += data

    def close(self) -> None:
        try:
            self._socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._socket.close()
        self._selector.close()


def split_address(address: str, default_port: int = DEFAULT_PORT) -> tuple[str, int]:
    """Split "host", "host:port" or "[v6 address]:port"."""
    if address.startswith("["):
        host, _, rest = address[1:].partition("]")
        return host, int(rest.removeprefix(":") or default_port)
    if address.count(":") == 1:
        host, port = address.split(":")
        return host, int(port)
    return address, default_port
