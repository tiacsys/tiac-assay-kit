# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""The example messages of the contract: the library must send and read these bytes.

messages.txt is a copy of tests/subsys/rpc/messages.txt of bridle, commit 3d730cdd.
"""

import cbor2
import pytest
from assay_device import (
    BadParameter,
    BadState,
    Busy,
    Client,
    Description,
    Device,
    Failed,
    NoMethod,
    NotFound,
    OutOfRange,
    TcpTransport,
    TooLarge,
    codec,
)
from fake_device import ReplayDevice, examples

CHECKSUM = 0x0970AE81


def items():
    return [
        cbor2.loads(data)[2]
        for _, _, name, data in examples()
        if name.startswith("description_") and name != "description_11_error"
    ]


@pytest.fixture
def replay():
    device = ReplayDevice()
    yield device
    device.close()


def test_the_example_session(replay):
    events = []
    client = Client(
        lambda: TcpTransport("127.0.0.1", replay.port), name="example", on_event=events.append
    )
    client.open()
    device = Device(client)  # reads the description and compares the checksum
    assert replay.errors == []
    assert client.hello.checksum == CHECKSUM
    assert list(device.description.groups) == ["heater", "script", "types"]

    device.heater.set(target=37)
    client.call("heater", "set", {"target": 37.5})  # 64 bits
    device.heater.set(target=37.5)  # 32 bits
    state = device.heater.state()
    assert (state.temperature, state.target, state.on, state.fault) == (21.5, 37.5, True, None)
    device.heater.off()
    assert device.heater.state().target is None
    assert device.types.echo().u32 == 0xFFFFFFFF
    values = dict(
        bytes=b"\x00\x01\xff",
        array="1234567",
        text="7 µl",
        f32=2.5,
        i64=-1234567890123,
        u32=0,
        i32=5,
        flag=False,
    )
    assert device.types.echo(**values) == values
    script = {"volume": 2.5, "cycles": 3, "label": "test", "dry": True}
    assert device.script.start(name="assay", values=script).run == 1
    assert device.script.start(name="assay").run == 2
    device.script.write(offset=0, data=b"function main()\n")

    for error, parameter, group, method, params in [
        (NoMethod, None, "heater", "boil", {}),
        (BadParameter, "target", "heater", "set", {}),
        (BadParameter, "now", "heater", "off", {"now": True}),
        (BadParameter, "target", "heater", "set", {"target": "37"}),
        (OutOfRange, "target", "heater", "set", {"target": 96}),
        (NotFound, "name", "script", "start", {"name": "x"}),
        (BadState, "offset", "script", "write", {"offset": 0, "data": b"end\n"}),
        (Failed, None, "heater", "set", {"target": 66}),
        (TooLarge, None, "types", "large", {}),
    ]:
        with pytest.raises(error) as raised:
            client.call(group, method, params)
        assert raised.value.parameter == parameter

    with pytest.raises(Busy, match="script assay, run 3"):
        device.heater.off()
    assert events[0].value.free == "script"
    device.script.stop()
    client.close()

    assert replay.errors == []
    assert replay.seen[-2:] == ["stop_always", "bye"]
    assert events[-1].value is None and client.claim is None


def test_the_single_messages():
    single = {name: data for kind, _, name, data in examples() if kind == "single"}
    resume = {"version": 1, "client": "x", "resume": [0x123456789ABC, 1]}
    assert codec.encode([codec.OPEN, resume]) == single.pop("open_resume")
    for name, data in single.items():
        assert codec.decode(data)[0] in (codec.HELLO, codec.ERROR, codec.EVENT), name


def test_checks_and_help():
    description = Description.from_items("test device", CHECKSUM, items())
    target = description.method("heater.set")
    assert "target: f32 [°C]  Temperature to hold (4.1 to 95.3, required)" in target.text()
    # The limits are allowed values, also after the rounding to 32 bits.
    for good in (4.1, 95.3, 95.30000001):
        target.check({"target": good})
    for bad in (4.099, 95.4, float("nan"), 1e39):
        with pytest.raises(OutOfRange, match="target"):
            target.check({"target": bad})
    for values in ({"target": True}, {"target": "37"}, {}, {"target": 37, "x": 1}):
        with pytest.raises(BadParameter):
            target.check(values)
    echo = description.method("types.echo")
    with pytest.raises(OutOfRange, match="21 bytes of text is not from 0 to 20"):
        echo.check({"text": "µ" * 10 + "x"})
    with pytest.raises(OutOfRange):
        echo.check({"u32": -1})
    with pytest.raises(OutOfRange, match="from -5 to 5"):
        echo.check({"i32": 2**40})
    start = description.method("script.start")
    with pytest.raises(BadParameter):
        start.check({"name": "a", "values": {"x": float("inf")}})
    assert "(0 to 16 values, default {})" in start.text()
    start.check({"name": "a", "values": {str(n): n for n in range(16)}})
    with pytest.raises(OutOfRange, match="17 values is not from 0 to 16"):
        start.check({"name": "a", "values": {str(n): n for n in range(17)}})
    # A limit of a text counts bytes of UTF-8, not characters.
    with pytest.raises(OutOfRange):
        start.check({"name": "µ" * 8})


def test_save_and_load(tmp_path):
    description = Description.from_items("test device", CHECKSUM, items())
    description.save(tmp_path / "api.json")
    assert Description.load(tmp_path / "api.json") == description
    assert '"max": 95.3' in (tmp_path / "api.json").read_text()


def test_unknown_content_is_ignored():
    new = [
        {"group": "g", "help": "h", "new": 1},
        {
            "method": "m",
            "access": "sometimes",
            "help": "h",
            "result": [],
            "params": [{"name": "p", "type": "f64", "unit": "", "help": "h", "default": 1}],
        },
        {"kind": "new"},
    ]
    data = [cbor2.dumps(item) for item in new]
    checksum = 0
    for item in data:
        checksum = __import__("zlib").crc32(item, checksum)
    method = Description.from_items("d", checksum, data).method("g.m")
    assert method.check({}) == {}
    with pytest.raises(BadParameter, match="does not know the type"):
        method.check({"p": 1})
