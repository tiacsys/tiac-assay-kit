# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Sessions, faults of the link, and the telemetry."""

import inspect
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import cbor2
import pytest
from assay_device import (
    AssayError,
    BadState,
    Busy,
    CallTimeout,
    Client,
    ConnectionLost,
    DescriptionMismatch,
    Device,
    NotFound,
    ProtocolError,
    Recorder,
    Refused,
    RunId,
    Scripts,
    SessionLost,
    TcpTransport,
    TelemetryReader,
    read_recording,
)
from assay_device.calls import Dispatcher
from assay_device.telemetry import Block, Event, Hello


@pytest.fixture
def device(fake):
    with Device.connect(fake.address) as device:
        yield device


def wait_for(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.01)


def test_call_and_help(device, capsys):
    device.heater.set(target=37)
    assert device.heater.state().target == 37
    assert "target" in inspect.signature(device.heater.set).parameters
    device.help("heater.set")
    assert "[°C]" in capsys.readouterr().out
    assert "heater" in dir(device)
    with pytest.raises(AttributeError, match="It has: heater, script"):
        device.pump  # noqa: B018


def test_the_session_stays_without_calls(fake, device):
    time.sleep(fake.interval * fake.missed / 1000 + 0.3)
    device.heater.set(target=37)
    # The signs of life keep the connection too, not only the session.
    assert fake.count == 1 and len(fake.links) == 1


def test_a_lost_answer_is_asked_again(fake, device):
    fake.drop_answers = 1
    device.heater.set(target=37)
    assert fake.calls.count("heater.set") == 1


def test_resume_after_a_broken_connection(fake, device):
    fake.cut()
    device.heater.set(target=37)
    assert fake.count == 1 and len(fake.links) >= 2


def test_a_long_method_reconnects_and_runs_once(fake, device):
    fake.delay = 1.0  # more than 2 intervals, less than "missed"
    device.heater.set(target=37)
    assert fake.calls.count("heater.set") == 1
    assert len(fake.links) >= 2 and fake.count == 1


def test_a_long_method_and_a_new_session(fake, device):
    def restart():
        fake.during_set = None
        fake.reboot()

    fake.during_set, fake.delay = restart, 0.8
    with pytest.raises(SessionLost) as raised:
        device.heater.set(target=37)
    assert raised.value.sent
    assert fake.calls.count("heater.set") == 1
    device.heater.state()


def test_a_session_lost_between_calls(fake):
    with Device.connect(fake.address, raise_after_loss=True) as device:
        fake.lose_session()
        wait_for(lambda: fake.count == 2 and device.client.connected)
        with pytest.raises(SessionLost) as raised:
            device.heater.set(target=37)
        assert not raised.value.sent and "heater.set" not in fake.calls
        device.heater.set(target=37)


def test_without_an_option_only_a_call_with_the_old_session_raises(fake, device):
    session = device.session
    device.heater.set(target=37, session=session)
    fake.lose_session()
    wait_for(lambda: device.session != session and device.client.connected)
    with ThreadPoolExecutor(3) as pool:
        for _ in range(9):
            pool.submit(device.heater.state).result()
    with pytest.raises(SessionLost) as raised:
        device.heater.set(target=40, session=session)
    assert not raised.value.sent and fake.calls.count("heater.set") == 1
    device.heater.set(target=40, session=device.session)
    assert "session" in inspect.signature(device.heater.set).parameters


def test_a_slow_on_event_does_not_lose_the_session(fake):
    release = threading.Event()
    seen = []

    def slow(event):
        seen.append(device.heater.state())  # a function of the program can call the device
        release.wait(30)

    device = Device.connect(fake.address, on_event=slow)
    fake.set_claim("someone")
    wait_for(lambda: seen)
    time.sleep(fake.interval * fake.missed / 1000 + 0.5)
    assert fake.count == 1 and len(fake.links) == 1
    fake.set_claim(None)
    release.set()
    device.close()


def test_refused_wait_gets_the_session_when_it_is_free(fake):
    fake.refuse_until = time.monotonic() + 1.0
    with Device.connect(fake.address, refused_wait=5) as device:
        device.heater.state()


def test_the_queue_of_a_slow_function():
    release = threading.Event()
    got = []
    calls = Dispatcher("test", limit=3)
    calls.put(lambda _: release.wait(30), None)
    wait_for(lambda: not calls._items)
    for number in range(10):
        calls.put(got.append, number)
    assert calls.dropped == 7
    release.set()
    calls.close(idle=2.0)
    calls.put(got.append, 99)
    assert got == [7, 8, 9]


def test_no_call_after_close():
    release = threading.Event()
    got = []
    calls = Dispatcher("test")
    calls.put(lambda _: release.wait(30), None)
    calls.put(got.append, 1)
    calls.close(idle=0.2)
    release.set()
    time.sleep(0.2)
    assert got == [] and calls.dropped == 1


def test_malformed_fails_the_open_call(fake, device):
    fake.malformed_calls = 1
    with pytest.raises(ProtocolError, match="Not a message"):
        device.heater.set(target=37)
    assert "heater.set" not in fake.calls
    device.heater.state()
    assert fake.calls == ["heater.state"] and fake.count == 1


def test_a_second_client_is_refused(fake, device):
    with pytest.raises(Refused, match="come back"):
        Device.connect(fake.address)


def test_a_silent_device(fake):
    fake.interval, fake.missed = 50, 3
    client = Client(
        lambda: TcpTransport("127.0.0.1", fake.port), hello_timeout=0.5, reconnect_timeout=0.5
    )
    client.open()
    fake.silent = True
    with pytest.raises(ConnectionLost):
        client.call("heater", "state", {})
    assert client.lost
    with pytest.raises(ConnectionLost, match="not sent"):
        client.call("heater", "state", {})
    # The client continues to connect.
    fake.silent = False
    wait_for(lambda: client.connected)
    assert not client.lost
    client.close()


def test_claim(fake, device):
    fake.set_claim("script x, run 1")
    wait_for(lambda: device.claim is not None)
    with pytest.raises(Busy, match="script x, run 1"):
        device.heater.set(target=37)


def test_another_description(fake, device, tmp_path):
    device.description.save(tmp_path / "api.json")
    device.close()
    with Device.connect(fake.address, expect=tmp_path / "api.json"):
        pass
    text = (tmp_path / "api.json").read_text()
    checksum = device.description.checksum
    (tmp_path / "old.json").write_text(text.replace(f"{checksum:#010x}", "0x00000001"))
    with pytest.raises(DescriptionMismatch, match="another firmware"):
        Device.connect(fake.address, expect=tmp_path / "old.json")


def test_recording(fake, tmp_path):
    reader = TelemetryReader(fake.telemetry.url)
    reader.open()
    with pytest.raises(Refused, match="another reader"):
        TelemetryReader(fake.telemetry.url).open()
    with (tmp_path / "r.cbor").open("wb") as file:
        recorder = Recorder(reader, file)
        recorder.start()
        wait_for(lambda: recorder.messages == 1 and fake.telemetry.reader)
        fake.telemetry.event("script", "print", "one", state=False)
        fake.telemetry.send(bytes.fromhex("860100001903e800440200fcff"))
        wait_for(lambda: recorder.messages == 3)
        fake.telemetry.cut()
        wait_for(lambda: recorder.messages == 4)
        recorder.stop()
    bodies = [m.body for m in read_recording(tmp_path / "r.cbor")]
    assert [type(b) for b in bodies] == [Hello, Event, Block, Hello]
    assert reader.reconnects == 1
    samples = bodies[2].samples(bodies[0].groups[0])
    assert samples == [(0, (1.0,)), (1000, (-2.0,))]
    assert (
        b"".join(m.raw for m in read_recording(tmp_path / "r.cbor"))
        == (tmp_path / "r.cbor").read_bytes()
    )


def test_scripts(fake, device):
    scripts = Scripts(device)
    assert scripts.list() == []
    scripts.upload("a", b"done " * 100)
    assert [(e.name, e.file) for e in scripts.list()] == [("a", True)]
    first = scripts.start("a")
    wait_for(lambda: scripts.result(first) is not None)
    assert scripts.result(first).result == "done"
    for _ in range(4):
        run = scripts.start("a")
        wait_for(lambda: not scripts.status().running)
    with pytest.raises(BadState):
        scripts.result(first)
    with pytest.raises(NotFound):
        scripts.result(RunId(run.boot, run.number + 1))
    with pytest.raises(NotFound):
        scripts.result(RunId(run.boot + 1, run.number))
    with pytest.raises(NotFound):
        scripts.stop(run)
    scripts.delete("a")
    assert scripts.list() == []


def test_a_timeout_says_if_the_call_was_sent(fake):
    with Device.connect(fake.address, call_timeout=0.3) as device:
        fake.delay = 1.5
        with pytest.raises(CallTimeout) as first:
            device.heater.set(target=37)
        assert first.value.sent
        # The first call is still open, so the next one does not go out.
        with pytest.raises(CallTimeout) as second:
            device.heater.state()
        assert not second.value.sent
        time.sleep(1.5)
        assert device.heater.state().target == 37
        assert fake.calls.count("heater.set") == 1 and fake.calls.count("heater.state") == 1


def test_a_lost_device_says_if_the_call_was_sent(fake):
    with Device.connect(fake.address, reconnect_timeout=0.5, hello_timeout=0.3) as device:
        fake.silent = True
        with pytest.raises(ConnectionLost) as first:
            device.heater.set(target=37)
        assert first.value.sent
        with pytest.raises(ConnectionLost) as second:
            device.heater.set(target=37)
        assert not second.value.sent
        fake.silent = False


def test_each_thread_learns_that_the_session_is_gone(fake):
    states = []
    with Device.connect(fake.address, on_state=states.append, raise_after_loss=True) as device:
        with ThreadPoolExecutor(1) as one, ThreadPoolExecutor(1) as other:
            one.submit(device.heater.set, target=37).result()
            other.submit(device.heater.state).result()
            session = device.client.session
            fake.cut()
            wait_for(lambda: "connected" in states)
            assert device.client.session == session
            fake.lose_session()
            wait_for(lambda: "session-lost" in states)
            assert states.index("disconnected") < states.index("session-lost")
            for thread in (other, one):
                with pytest.raises(SessionLost) as error:
                    thread.submit(device.heater.state).result()
                assert not error.value.sent
                thread.submit(device.heater.state).result()
        with pytest.raises(SessionLost):
            device.client.call("heater", "state", {}, session=session)
    assert states[-1] == "closed"


def test_a_bad_answer_fails_the_call_and_makes_a_pause(fake, device):
    fake.bad_answers = 1000
    start = time.monotonic()
    for _ in range(2):
        with pytest.raises(ProtocolError) as error:
            device.heater.state()
        assert error.value.sent
    # No new connection at once again and again
    assert time.monotonic() - start > 0.9 and len(fake.links) <= 4
    fake.bad_answers = 0
    device.heater.state()


def test_the_recorder_goes_on_after_a_break(fake, tmp_path):
    changes = []
    reader = TelemetryReader(fake.telemetry.url, on_connection=lambda up, _: changes.append(up))
    reader.open()
    with (tmp_path / "recording.cbor").open("wb", buffering=0) as file:
        recorder = Recorder(reader, file)
        recorder.start()
        wait_for(lambda: recorder.messages == 1)
        fake.telemetry.block_readers(1.0)
        wait_for(lambda: changes == [False])
        wait_for(lambda: changes == [False, True])
        fake.telemetry.block()
        wait_for(lambda: recorder.messages == 3)
        recorder.stop()
    assert reader.reconnects == 1 and recorder.error is None


def test_bad_messages_do_not_stop_the_recorder(fake, tmp_path):
    seen = []

    def fail(message):
        seen.append(message)
        raise RuntimeError("fault of the program")

    reader = TelemetryReader(fake.telemetry.url)
    reader.open()
    with (tmp_path / "recording.cbor").open("wb", buffering=0) as file:
        recorder = Recorder(reader, file, fail)
        recorder.start()
        wait_for(lambda: len(seen) == 1)
        fake.telemetry.send(cbor2.dumps([2, 1]))  # an event without its fields
        fake.telemetry.send(cbor2.dumps([3, 1, 2, None, 7]))  # "lost"
        wait_for(lambda: len(seen) == 2)
        recorder.stop()
    assert recorder.messages == 3 and recorder.unreadable == 1 and recorder.lost == 7
    assert recorder.error is None


def test_an_answer_with_another_id_is_not_taken(fake, device):
    device.heater.set(target=37)
    fake.stale_answers = 1
    assert device.heater.state().target == 37


def test_a_pause_after_refused(fake):
    fake.refuse_until = time.monotonic() + 60
    with pytest.raises(Refused, match="can also be this program"):
        Device.connect(fake.address, refused_wait=1.5)
    assert fake.opens <= 4
    fake.refuse_until = 0
    with Device.connect(fake.address) as device:
        opens = fake.opens
        fake.refuse_until = time.monotonic() + 1.5
        fake.cut()
        device.heater.set(target=37)
    assert fake.opens - opens <= 4


def test_the_result_of_a_run_of_another_start(fake, device):
    scripts = Scripts(device)
    scripts.upload("one", b"x")
    run = scripts.start("one")
    with pytest.raises(NotFound):
        scripts.result(RunId(run.boot + 1, run.number))


def test_a_device_without_a_reference_ends_its_session(fake):
    assert Device.connect(fake.address).heater.state() is not None
    wait_for(lambda: fake.session is None, 2.0)
    Device.connect(fake.address).close()


# The child only calls close() and one method, which return before they take a lock.
@pytest.mark.filterwarnings("ignore:.*use of fork:DeprecationWarning")
def test_a_child_process_does_not_end_the_session(fake, device):
    child = os.fork()
    if child == 0:
        code = 1
        try:
            device.close()
            device.heater.state()
        except AssayError:
            code = 0
        finally:
            os._exit(code)
    assert os.waitpid(child, 0)[1] == 0
    device.heater.set(target=37)
    assert fake.count == 1 and len(fake.links) == 1


@pytest.mark.parametrize("value", ["x", [1]])
def test_a_field_of_the_wrong_type(fake, device, value):
    fake.do_heater_state = lambda: {"target": value}
    with pytest.raises(ProtocolError):
        device.heater.state()


@pytest.mark.parametrize("answer", [[1], [4, None], [1, "x"]])
def test_a_wrong_answer_to_open(fake, answer):
    fake._open = lambda link, keys: link.send(cbor2.dumps(answer))
    with pytest.raises(ProtocolError):
        Device.connect(fake.address)
