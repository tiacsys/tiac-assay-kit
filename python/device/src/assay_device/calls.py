# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Call the functions of a program in a thread of its own.

A slow function must not stop what the library does: the signs of life, or the recording.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

_LOG = logging.getLogger(__name__)


class Dispatcher:
    """Call the functions one after the other, in the order of put().

    With "limit", at most this number of calls waits: the oldest one is dropped, and "dropped"
    counts it.
    """

    def __init__(self, name: str, limit: int | None = None) -> None:
        self.dropped = 0
        self._name = name
        self._limit = limit
        self._items: collections.deque[tuple[Callable[[Any], None], Any]] = collections.deque()
        self._changed = threading.Condition()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._finished = 0

    def put(self, function: Callable[[Any], None] | None, value: Any) -> None:
        if function is None:
            return
        with self._changed:
            if self._closed:
                return
            if self._limit is not None and len(self._items) >= self._limit:
                self._items.popleft()
                self.dropped += 1
            self._items.append((function, value))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._changed.notify()

    def close(self, idle: float, total: float | None = None) -> None:
        """Take no new calls, and wait for those that are left. Then drop the rest.

        The wait ends if no call returns for "idle" seconds, or after "total" seconds. A call that
        runs then goes on, but no other one follows.
        """
        with self._changed:
            self._closed = True
            self._changed.notify()
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        end = None if total is None else time.monotonic() + total
        while thread.is_alive():
            before = self._finished
            thread.join(idle if end is None else max(0.0, min(idle, end - time.monotonic())))
            if self._finished == before or (end is not None and time.monotonic() >= end):
                break
        with self._changed:
            self.dropped += len(self._items)
            self._items.clear()

    def _run(self) -> None:
        while True:
            with self._changed:
                while not self._items and not self._closed:
                    self._changed.wait()
                if not self._items:
                    return
                function, value = self._items.popleft()
            try:
                function(value)
            except Exception:
                _LOG.exception("A function of the program failed")
            self._finished += 1
