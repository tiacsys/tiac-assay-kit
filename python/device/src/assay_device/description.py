# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""The description of the methods of a device, and the checks that come from it."""

from __future__ import annotations

import json
import math
import numbers
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cbor2

from .codec import F32, fround, shortest_f32
from .errors import BadParameter, OutOfRange, ProtocolError

_INTEGER_RANGES = {
    "i32": (-(2**31), 2**31 - 1),
    "u32": (0, 2**32 - 1),
    "i64": (-(2**63), 2**63 - 1),
}
PARAM_TYPES = ("bool", "i32", "u32", "i64", "f32", "text", "bytes", "values")

_NO_DEFAULT = object()


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    unit: str
    help: str

    def text(self) -> str:
        unit = f" [{self.unit}]" if self.unit else ""
        return f"{self.name}: {self.type}{unit}  {self.help}"


@dataclass(frozen=True)
class Param(Field):
    min: float | None = None
    max: float | None = None
    default: Any = _NO_DEFAULT

    @property
    def required(self) -> bool:
        return self.default is _NO_DEFAULT

    def text(self) -> str:
        notes = []
        if self.min is not None or self.max is not None:
            what = {"text": " bytes", "bytes": " bytes", "values": " values"}.get(self.type, "")
            low = "any" if self.min is None else _number(self.min)
            high = "any" if self.max is None else _number(self.max)
            notes.append(f"{low} to {high}{what}")
        notes.append("required" if self.required else f"default {self.default!r}")
        return f"{super().text()} ({', '.join(notes)})"

    def check(self, value: Any) -> Any:
        """Return the value as it goes into the message. Raise BadParameter or OutOfRange."""
        value = _plain(value)
        if self.type == "bool":
            if isinstance(value, bool):
                return value
        elif self.type in _INTEGER_RANGES:
            if isinstance(value, numbers.Integral) and not isinstance(value, bool):
                low, high = _INTEGER_RANGES[self.type]
                number = int(value)
                # The limits of the parameter say more than the range of the type.
                self._limits(number)
                if not low <= number <= high:
                    self._range(number, low, high)
                return number
        elif self.type == "f32":
            if isinstance(value, numbers.Real) and not isinstance(value, bool):
                return self._check_float(value)
        elif self.type == "text":
            if isinstance(value, str):
                if "\0" in value:
                    raise BadParameter(f"{self.name}: a text cannot contain a zero", self.name)
                self._limits(len(value.encode()), "bytes of text")
                return value
        elif self.type == "bytes":
            if isinstance(value, (bytes, bytearray, memoryview)):
                data = bytes(value)
                self._limits(len(data), "bytes")
                return data
        elif self.type == "values":
            if isinstance(value, Mapping):
                return self._check_values(value)
        else:
            raise BadParameter(
                f"{self.name}: this library does not know the type {self.type!r}", self.name
            )
        raise BadParameter(
            f"{self.name} needs a value of type {self.type}, not {type(value).__name__}", self.name
        )

    def _check_float(self, value: numbers.Real) -> Any:
        number = float(value)
        try:
            narrow = fround(number)
        except OverflowError:
            narrow = math.inf
        if not math.isfinite(narrow):
            raise OutOfRange(f"{self.name}: {number} is not a number of 32 bits", self.name)
        low = None if self.min is None else fround(self.min)
        high = None if self.max is None else fround(self.max)
        if (low is not None and narrow < low) or (high is not None and narrow > high):
            self._range(number, self.min, self.max)
        if isinstance(value, numbers.Integral) and abs(int(value)) < 2**63:
            return int(value)
        return F32(number)

    def _check_values(self, value: Mapping[Any, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in value.items():
            item = _plain(item)
            good = (
                isinstance(key, str)
                and isinstance(item, (bool, int, float, str))
                and not (isinstance(item, float) and not math.isfinite(item))
                and not (isinstance(item, int) and not -(2**63) <= item < 2**63)
            )
            if not good:
                raise BadParameter(
                    f"{self.name}[{key!r}]: only true, false, a finite number or a text", self.name
                )
            result[key] = item
        self._limits(len(result), "values")
        return result

    def _limits(self, number: int, what: str = "") -> None:
        if (self.min is not None and number < self.min) or (
            self.max is not None and number > self.max
        ):
            self._range(number, self.min, self.max, what)

    def _range(self, number: float, low: Any, high: Any, what: str = "") -> None:
        text = " ".join(filter(None, (_number(number), what or self.unit)))
        low = "any" if low is None else _number(low)
        high = "any" if high is None else _number(high)
        raise OutOfRange(f"{self.name}: {text} is not from {low} to {high}", self.name)


def _plain(value: Any) -> Any:
    """Convert numbers of numpy, for example from a notebook."""
    if type(value).__module__ == "numpy" and hasattr(value, "item"):
        return value.item()
    return value


def _number(value: float) -> str:
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)


@dataclass(frozen=True)
class Method:
    group: str
    name: str
    access: str
    help: str
    params: tuple[Param, ...]
    result: tuple[Field, ...]

    @property
    def full_name(self) -> str:
        return f"{self.group}.{self.name}"

    @property
    def available(self) -> bool:
        """False if a required parameter has a type that this library does not know."""
        return all(p.type in PARAM_TYPES or not p.required for p in self.params)

    def text(self) -> str:
        names = ", ".join(p.name for p in self.params)
        lines = [f"{self.full_name}({names})  [{self.access}]", f"    {self.help}"]
        if self.params:
            lines += ["    Parameters:"] + [f"      {p.text()}" for p in self.params]
        if self.result:
            lines += ["    Result:"] + [f"      {f.text()}" for f in self.result]
        if not self.available:
            lines.append("    Not available: update this library.")
        return "\n".join(lines)

    def check(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """Check the parameters of a call. Return them as they go into the message."""
        if not self.available:
            raise BadParameter(f"{self.full_name} needs a newer version of this library")
        known = {p.name: p for p in self.params}
        for name in values:
            if name not in known:
                have = ", ".join(known) or "none"
                raise BadParameter(
                    f"{self.full_name} has no parameter {name!r}. It has: {have}", name
                )
        for name, param in known.items():
            if param.required and name not in values:
                raise BadParameter(f"{self.full_name} needs the parameter {name!r}", name)
        checked = {name: known[name].check(value) for name, value in values.items()}
        self._check_values_together(known, checked)
        return checked

    def _check_values_together(
        self, known: Mapping[str, Param], checked: Mapping[str, Any]
    ) -> None:
        """The limit of the number of values is for all parameters of this type together."""
        names = [name for name in checked if known[name].type == "values"]
        if len(names) < 2:
            return
        count = sum(len(checked[name]) for name in names)
        for name in names:
            limit = known[name].max
            if limit is not None and count > limit:
                raise OutOfRange(
                    f"{self.full_name}: {count} values in {', '.join(names)}, "
                    f"up to {_number(limit)} together",
                    name,
                )


@dataclass(frozen=True)
class Group:
    name: str
    help: str
    methods: dict[str, Method] = field(default_factory=dict)

    def text(self) -> str:
        methods = "\n".join(m.text() for m in self.methods.values())
        return f"{self.name}: {self.help}\n{methods}"


@dataclass(frozen=True)
class Description:
    device: str
    checksum: int
    groups: dict[str, Group]

    def text(self) -> str:
        return "\n\n".join(group.text() for group in self.groups.values())

    def method(self, name: str) -> Method | None:
        """Find a method by "group.method"."""
        group, _, method = name.partition(".")
        found = self.groups.get(group)
        return None if found is None else found.methods.get(method)

    @classmethod
    def from_items(cls, device: str, checksum: int, items: Iterable[bytes]) -> Description:
        """Build it from the items of the device, and compare the checksum."""
        data = list(items)
        crc = 0
        for item in data:
            crc = zlib.crc32(item, crc)
        if crc != checksum:
            raise ProtocolError(
                f"The checksum of the description is {crc:#010x}, not {checksum:#010x}"
            )
        try:
            return cls._build(device, checksum, [cbor2.loads(item) for item in data])
        except (KeyError, TypeError, AttributeError, cbor2.CBORDecodeError) as error:
            raise ProtocolError(f"The description is not valid: {error!r}") from error

    @classmethod
    def _build(cls, device: str, checksum: int, items: list[dict[str, Any]]) -> Description:
        groups: dict[str, Group] = {}
        group: Group | None = None
        for item in items:
            if "method" in item and group is not None:
                method = Method(
                    group=group.name,
                    name=item["method"],
                    access=item["access"],
                    help=item["help"],
                    params=tuple(_param(p) for p in item["params"]),
                    result=tuple(_field(f) for f in item["result"]),
                )
                group.methods[method.name] = method
            elif "group" in item:
                group = groups[item["group"]] = Group(item["group"], item["help"])
        return cls(device, checksum, groups)

    def to_json(self) -> str:
        groups = [
            {
                "group": g.name,
                "help": g.help,
                "methods": [
                    {
                        "method": m.name,
                        "access": m.access,
                        "help": m.help,
                        "params": [_param_json(p) for p in m.params],
                        "result": [vars(f) for f in m.result],
                    }
                    for m in g.methods.values()
                ],
            }
            for g in self.groups.values()
        ]
        document = {"device": self.device, "checksum": f"{self.checksum:#010x}", "groups": groups}
        return json.dumps(document, indent=2, ensure_ascii=False) + "\n"

    def save(self, path: str | Path) -> None:
        Path(path).write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> Description:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        items: list[dict[str, Any]] = []
        for group in document["groups"]:
            items.append({"group": group["group"], "help": group["help"]})
            for method in group["methods"]:
                params = []
                for p in method["params"]:
                    default = p.get("default")
                    if p["type"] == "bytes" and isinstance(default, dict):
                        p = {**p, "default": bytes.fromhex(default["hex"])}
                    params.append(p)
                items.append({**method, "params": params})
        return cls._build(document["device"], int(document["checksum"], 16), items)


def _field(item: Mapping[str, Any]) -> Field:
    return Field(item["name"], item["type"], item["unit"], item["help"])


def _param(item: Mapping[str, Any]) -> Param:
    # The shortest form of a 32-bit float is the same number for the device, and easy to read.
    def value(x: Any) -> Any:
        return shortest_f32(x) if item["type"] == "f32" and isinstance(x, float) else x

    return Param(
        item["name"],
        item["type"],
        item["unit"],
        item["help"],
        value(item.get("min")),
        value(item.get("max")),
        value(item["default"]) if "default" in item else _NO_DEFAULT,
    )


def _param_json(param: Param) -> dict[str, Any]:
    result: dict[str, Any] = {
        "name": param.name,
        "type": param.type,
        "unit": param.unit,
        "help": param.help,
    }
    if param.min is not None:
        result["min"] = param.min
    if param.max is not None:
        result["max"] = param.max
    if not param.required:
        default = param.default
        result["default"] = {"hex": default.hex()} if isinstance(default, bytes) else default
    return result
