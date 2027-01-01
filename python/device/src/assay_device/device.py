# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""A device with its methods, for example device.heater.set(target=37)."""

from __future__ import annotations

import inspect
import keyword
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .client import Claim, Client
from .codec import shortest_f32
from .description import Description, Group, Method
from .errors import DescriptionMismatch, NoMethod, ProtocolError, TooLarge
from .transport import TcpTransport, split_address

_ANNOTATIONS = {
    "bool": bool,
    "i32": int,
    "u32": int,
    "i64": int,
    "f32": float,
    "text": str,
    "bytes": bytes,
    "values": dict,
}


class Result(dict[str, Any]):
    """The fields of a result. result["on"] and result.on are the same."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def read_description(client: Client) -> Description:
    """Read the description from the device."""
    hello = client.hello
    items = []
    for index in range(hello.items):
        try:
            items.append(client.describe(index))
        except TooLarge:
            # This item is not a part of the checksum. The log of the device has the name.
            continue
    return Description.from_items(hello.device, hello.checksum, items)


class _GroupProxy:
    def __init__(self, device: Device, group: Group) -> None:
        self._group = group
        self.__doc__ = group.text()
        for method in group.methods.values():
            setattr(self, method.name, device._function(method))

    def __getattr__(self, name: str) -> Callable[..., Result]:
        have = ", ".join(self._group.methods)
        raise AttributeError(f"{self._group.name} has no method {name!r}. It has: {have}")

    def __repr__(self) -> str:
        return self._group.text()


class Device:
    """A session with a device, with a function for each method.

    Use it in a "with" statement, or call close() at the end. The session stays while the program
    does other work. A Device from connect() also ends its session when the program has no
    reference to it, and at the end of the program.

    "expect" is a saved description, or its file. The device must have the same one.
    """

    def __init__(self, client: Client, *, expect: Description | str | Path | None = None) -> None:
        self.client = client
        if isinstance(expect, (str, Path)):
            expect = Description.load(expect)
        hello = client.hello
        if expect is not None and expect.checksum != hello.checksum:
            raise DescriptionMismatch(
                f"The program expects the description {expect.checksum:#010x} of "
                f"{expect.device!r}. The device {hello.device!r} has {hello.checksum:#010x}: "
                "it has another firmware."
            )
        self._expected = expect
        self._set_description(expect or read_description(client))

    @classmethod
    def connect(
        cls,
        address: str = "127.0.0.1",
        *,
        expect: Description | str | Path | None = None,
        **options: Any,
    ) -> Device:
        """Connect over TCP. The address is "host" or "host:port". See Client for the options."""
        host, port = split_address(address)
        client = Client(lambda: TcpTransport(host, port), **options)
        client.open()
        try:
            device = cls(client, expect=expect)
        except BaseException:
            client.close()
            raise
        weakref.finalize(device, client.close)
        return device

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Device:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def description(self) -> Description:
        return self._description

    @property
    def claim(self) -> Claim | None:
        return self.client.claim

    def help(self, name: str | None = None) -> None:
        """Print all methods with units and limits, or one group, or one "group.method"."""
        if name is None:
            print(self._description.text())
            return
        method = self._description.method(name)
        group = self._description.groups.get(name)
        if method is not None:
            print(method.text())
        elif group is not None:
            print(group.text())
        else:
            raise NoMethod(f"There is no {name!r}")

    @property
    def session(self) -> int:
        """The number of the session: 1 at first, one more after each loss."""
        return self.client.session

    def call(self, name: str, params: Mapping[str, Any] | None = None, /, **more: Any) -> Result:
        """Call "group.method". Check the parameters first.

        With "session=number", raise SessionLost if the device has another session now, and do
        not send the call. A method with a parameter "session" gets it as this parameter.
        """
        self._update()
        method = self._description.method(name)
        if method is None:
            raise NoMethod(f"There is no method {name}")
        session = None
        if all(p.name != "session" for p in method.params):
            session = more.pop("session", None)
        checked = method.check({**(params or {}), **more})
        fields = self.client.call(method.group, method.name, checked, session=session)
        result = Result(fields)
        for item in method.result:
            value = result.get(item.name)
            kind = _ANNOTATIONS.get(item.type)
            if value is not None and kind is not None:
                allowed = (int, float) if kind is float else (kind,)
                if not isinstance(value, allowed) or (kind is int and isinstance(value, bool)):
                    raise ProtocolError(
                        f"{method.full_name}: {item.name!r} is not of the type {item.type}",
                        sent=True,
                    )
            if item.type == "f32" and isinstance(result.get(item.name), float):
                result[item.name] = shortest_f32(result[item.name])
        return result

    def __getattr__(self, name: str) -> _GroupProxy:
        description = self.__dict__.get("_description")
        groups = description.groups if description else {}
        if name in groups:
            return self[name]
        raise AttributeError(f"The device has no group {name!r}. It has: {', '.join(groups)}")

    def __getitem__(self, name: str) -> _GroupProxy:
        """For a group with the name of a function of this class, for example device["help"]."""
        self._update()
        return _GroupProxy(self, self._description.groups[name])

    def __dir__(self) -> list[str]:
        return [*super().__dir__(), *self._description.groups]

    def _update(self) -> None:
        """After a new firmware, read the description again."""
        if self.client.hello.checksum == self._description.checksum:
            return
        if self._expected is not None:
            raise DescriptionMismatch("The device started again with another firmware")
        self._set_description(read_description(self.client))

    def _set_description(self, description: Description) -> None:
        self._description = description

    def _function(self, method: Method) -> Callable[..., Result]:
        def function(**params: Any) -> Result:
            return self.call(method.full_name, **params)

        function.__name__ = method.name
        function.__qualname__ = method.full_name
        function.__doc__ = method.text()
        if all(p.name.isidentifier() and not keyword.iskeyword(p.name) for p in method.params):
            function.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
                [
                    inspect.Parameter(
                        p.name,
                        inspect.Parameter.KEYWORD_ONLY,
                        default=inspect.Parameter.empty if p.required else p.default,
                        annotation=_ANNOTATIONS.get(p.type, Any),
                    )
                    for p in method.params
                ]
                + [
                    inspect.Parameter(
                        "session", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=int
                    )
                    for _ in [0]
                    if all(p.name != "session" for p in method.params)
                ],
                return_annotation=Result,
            )
        return function
