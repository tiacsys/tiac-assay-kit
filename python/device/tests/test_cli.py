# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0

import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
import zlib

import cbor2
import pytest
from assay_device import Device, Run, Scripts, read_recording
from assay_device.cli.main import _parse, main
from fake_device import DeviceFault, FakeDevice


@pytest.fixture
def assay(fake):
    def run(*args):
        return main(["--device", fake.address, "--telemetry", fake.telemetry.url, *args])

    return run


def script(tmp_path, text):
    path = tmp_path / "assay.lua"
    path.write_text(text)
    return str(path)


def test_methods_and_call(assay, capsys, tmp_path, fake):
    assert assay("methods") == 0
    assert "4 to 95" in capsys.readouterr().out
    assert assay("methods", "--save", str(tmp_path / "api.json")) == 0
    assert assay("call", "heater.set", "target=37") == 0
    assert assay("call", "heater.state") == 0
    assert "target = 37.0 °C" in capsys.readouterr().out
    assert assay("call", "heater.set", "target=200") == 2
    assert assay("call", "heater.set", "wrong=1") == 2
    assert assay("call", "heater.set", "target") == 2
    assert "is not from 4 to 95" in capsys.readouterr().err
    assert fake.calls.count("heater.set") == 1


def test_run_saves_the_data(assay, tmp_path, capsys, fake):
    text = "params = {}\n" + "-- a long line, so that the upload needs several parts\n" * 10
    out = tmp_path / "out"
    values = ["volume=3", "dry=true", "f=2.5", 'label="7"']
    assert assay("run", script(tmp_path, text), *values, "--out", str(out)) == 0

    record = json.loads((out / "run.json").read_text())
    assert record["result"] == "done" and record["error"] is None
    assert record["values"] == {"volume": 3, "dry": True, "f": 2.5, "label": "7"} == fake.values
    assert record["run"] == {"boot": 1000, "number": 1}
    assert record["device"]["telemetry_boot"] == 1000
    assert record["script"]["source"] == "assay.lua"
    assert (out / "script.lua").read_bytes() == text.encode()
    assert record["script"]["version"] == record["script"]["crc32"] == zlib.crc32(text.encode())
    assert record["library"]["version"]
    assert sorted(p.name for p in out.iterdir()) == ["recording.cbor", "run.json", "script.lua"]
    assert record["start"] < record["end"]
    assert record["device_time_us"]["start"] < record["device_time_us"]["end"]
    assert record["recording"]["has_end"]
    messages = list(read_recording(out / "recording.cbor"))
    assert len(messages) == record["recording"]["messages"]
    assert "hello from assay" in capsys.readouterr().out
    # The data of a run is never written again.
    uploads = fake.calls.count("script.begin")
    assert assay("run", script(tmp_path, text), "--out", str(out)) == 5
    assert fake.calls.count("script.begin") == uploads  # nothing was sent


def test_a_script_that_fails(assay, tmp_path):
    assert assay("run", script(tmp_path, "fail"), "--out", str(tmp_path / "out")) == 1
    assert json.loads((tmp_path / "out" / "run.json").read_text())["error"] == "boom"


def test_no_run_leaves_no_folder(assay, tmp_path, capsys):
    out = tmp_path / "out"
    # The device does not have 17 values.
    values = [f"a{n}=1" for n in range(17)]
    assert assay("run", script(tmp_path, "x"), *values, "--out", str(out)) == 2
    assert "17 values" in capsys.readouterr().err
    assert not out.exists()


def test_a_session_lost_during_the_run(assay, fake, tmp_path):
    def lose():
        while "script.result" not in fake.calls:
            time.sleep(0.01)
        fake.lose_session()

    thread = threading.Thread(target=lose)
    thread.start()
    # The device stops the script. The command gets this result in a new session.
    assert assay("run", script(tmp_path, "wait"), "--out", str(tmp_path / "out")) == 3
    thread.join()
    assert json.loads((tmp_path / "out" / "run.json").read_text())["result"] == "stopped"


def test_a_start_with_unknown_end_keeps_the_data(assay, fake, tmp_path):
    def start(name, values):
        fake.reboot()
        time.sleep(0.8)

    fake.do_script_start = start
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert record["result"] == "unknown" and record["run"] is None
    assert (tmp_path / "out" / "recording.cbor").stat().st_size > 0


@pytest.mark.parametrize("text, signals, code", [("wait", 1, 3), ("stubborn", 2, 4)])
def test_ctrl_c_stops_and_aborts(fake, tmp_path, text, signals, code):
    command = [sys.executable, "-m", "assay_device.cli.main", "--device", fake.address]
    command += ["--telemetry", fake.telemetry.url, "run", script(tmp_path, text)]
    command += ["--out", str(tmp_path / "out")]
    process = subprocess.Popen(command, stderr=subprocess.PIPE, text=True, env=os.environ)
    try:
        assert "started" in process.stderr.readline()
        process.send_signal(signal.SIGINT)
        if signals == 2:
            assert "Stop" in process.stderr.readline()
            while "script.stop" not in fake.calls:
                time.sleep(0.01)
            process.send_signal(signal.SIGINT)
        process.communicate(timeout=30)
    finally:
        process.kill()
    assert process.returncode == code


def test_refused_values(assay, tmp_path, capsys):
    assert assay("run", script(tmp_path, "x"), "a=1", "--out", str(tmp_path / "out")) == 6
    assert "setup() and main() did not run" in capsys.readouterr().err
    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert record["result"] == "refused" and "parameters" in record["error"]


def test_a_script_from_elsewhere(assay, fake, tmp_path, capsys):
    """A script runs already, for example from the shell."""
    assert assay("stop") == 0
    assert "No script runs" in capsys.readouterr().err
    fake.files["shell"] = b"wait"
    fake.do_script_start("shell")
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 5
    assert "Another script runs: script shell, run 1" in capsys.readouterr().err
    assert not out.exists()
    assert assay("stop") == 0
    assert fake.results[1]["result"] == "stopped"


def test_without_telemetry(assay, tmp_path):
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "--no-telemetry", "--out", str(out)) == 0
    assert sorted(p.name for p in out.iterdir()) == ["run.json", "script.lua"]


def record_of(out):
    return json.loads((out / "run.json").read_text())


@pytest.mark.parametrize("theirs", ["run.json", "recording.cbor"])
def test_the_files_of_another_process_stay(assay, fake, tmp_path, theirs):
    out = tmp_path / "out"
    finish = fake.do_script_finish

    def other_process():  # between the check of the folder and the start
        finish()
        out.mkdir()
        (out / theirs).write_text("theirs")

    fake.do_script_finish = other_process
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 5
    assert (out / theirs).read_text() == "theirs"
    assert [p.name for p in out.iterdir()] == [theirs]
    assert "script.start" not in fake.calls


def test_the_record_is_there_before_the_start(assay, fake, tmp_path):
    out = tmp_path / "out"
    seen = []
    start = fake.do_script_start

    def look(name, values):
        seen.append(record_of(out))
        return start(name, values)

    fake.do_script_start = look
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 0
    assert seen[0]["result"] is None and seen[0]["run"] is None


def test_an_interrupt_during_the_start_keeps_the_record(assay, tmp_path, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(Scripts, "start", interrupt)
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 130
    record = record_of(tmp_path / "out")
    assert record["result"] == "unknown" and "Nobody knows" in record["error"]
    assert record["end"] and (tmp_path / "out" / "recording.cbor").stat().st_size > 0


def test_a_start_that_the_device_rejects(assay, fake, tmp_path):
    def busy(name, values):
        raise DeviceFault(8, "script shell, run 1")

    fake.do_script_start = busy
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert record_of(tmp_path / "out")["result"] == "not_started"


def test_no_record_no_start(assay, fake, tmp_path, monkeypatch):
    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert "script.start" not in fake.calls
    assert not list((tmp_path / "out").iterdir())


def test_the_last_samples_after_the_end(assay, fake, tmp_path):
    fake.tail_delay = 0.4
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 0
    record = record_of(out)
    assert record["recording"]["complete"]
    blocks = [m.body for m in read_recording(out / "recording.cbor") if hasattr(m.body, "data")]
    assert blocks[-1].at > record["device_time_us"]["end"]


def test_an_incomplete_recording_has_its_own_code(assay, fake, tmp_path, capsys):
    after_start(fake, fake.telemetry.cut)
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 7
    record = record_of(out)
    assert record["result"] == "done" and not record["recording"]["complete"]
    assert "has gaps or no end" in capsys.readouterr().err


def test_a_group_that_is_quiet_after_the_end(assay, fake, tmp_path):
    fake.tail_delay = None  # like a pump that does not move any more
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 0
    assert record_of(out)["recording"]["complete"]


def test_telemetry_of_another_device(assay, fake, tmp_path, capsys):
    fake.telemetry.boot = 5
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert "Nothing was started" in capsys.readouterr().err
    assert "script.start" not in fake.calls and not (tmp_path / "out").exists()


def test_a_closed_output_does_not_stop_the_recording(fake, tmp_path):
    command = [sys.executable, "-m", "assay_device.cli.main", "--device", fake.address]
    command += ["--telemetry", fake.telemetry.url, "run", script(tmp_path, "x")]
    command += ["--out", str(tmp_path / "out")]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.stdout.close()  # like "| head" after its last line
    errors = process.stderr.read()
    assert process.wait(30) == 0, errors
    assert record_of(tmp_path / "out")["recording"]["complete"]


def test_the_script_file_is_saved_byte_for_byte(assay, fake, tmp_path):
    path = tmp_path / "assay.lua"
    text = "-- Kühlen\r\nx\x0c".encode()
    path.write_bytes(text)
    assert assay("run", str(path), "--out", str(tmp_path / "out")) == 0
    assert (tmp_path / "out" / "script.lua").read_bytes() == text


def test_the_values_with_their_defaults(assay, fake, tmp_path):
    for param in ("b=true", 'label="a \\"b\\"\\n"', "n=7", "f=2.5"):
        fake.params.append(param)
    assert assay("run", script(tmp_path, "params"), "--out", str(tmp_path / "out")) == 0
    record = record_of(tmp_path / "out")
    assert record["params"] == {"b": True, "label": 'a "b"\n', "n": 7, "f": 2.5}


def test_another_script_than_the_file(assay, fake, tmp_path, capsys):
    fake.version_that_runs = 1
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert "another version" in capsys.readouterr().err
    assert record_of(tmp_path / "out")["script"]["version"] == 1


def test_a_full_disk_does_not_lose_the_result(assay, tmp_path, monkeypatch):
    out = tmp_path / "out"
    replace = os.replace

    def full_until_the_reserve_is_gone(source, target):
        if (out / ".reserve").exists() and b'"done"' in source.read_bytes():
            raise OSError(errno.ENOSPC, "No space left on device")
        replace(source, target)

    monkeypatch.setattr(os, "replace", full_until_the_reserve_is_gone)
    assert assay("run", script(tmp_path, "x"), "--out", str(out)) == 0
    assert record_of(out)["result"] == "done"
    assert not list(out.glob("*.tmp")) and not (out / ".reserve").exists()


def after_start(fake, action):
    """Do something on the device when the script has just started."""
    start = fake.do_script_start

    def wrapped(name, values):
        answer = start(name, values)
        action()
        return answer

    fake.do_script_start = wrapped


def test_lost_data_makes_the_recording_incomplete(assay, fake, tmp_path):
    after_start(fake, lambda: fake.telemetry.send(cbor2.dumps([3, 1, 2, 0, 7])))
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 7
    recording = record_of(tmp_path / "out")["recording"]
    assert recording["lost"] == 7 and not recording["complete"]


def while_it_runs(fake, action):
    """Do something when the command waits for the result of the script."""

    def run():
        while "script.result" not in fake.calls:
            time.sleep(0.01)
        action()

    threading.Thread(target=run, daemon=True).start()


def test_only_the_lines_of_this_run(assay, fake, tmp_path, capsys):
    def another_run():
        fake.telemetry.event("script", "run", 99)
        fake.telemetry.event("script", "print", "not ours", state=False)
        fake.telemetry.event("script", "run", 1)
        fake._finish(1, "done")

    while_it_runs(fake, another_run)
    assert assay("run", script(tmp_path, "wait"), "--out", str(tmp_path / "out")) == 0
    output = capsys.readouterr().out
    assert "hello from assay" in output and "not ours" not in output


def test_the_telemetry_starts_again_during_the_run(assay, fake, tmp_path, capsys):
    def new_start():
        fake.telemetry.boot = 77
        fake.telemetry.cut()
        time.sleep(0.6)
        # The new start of the device has a run with the same number.
        fake.telemetry.event("script", "run", 1)
        fake.telemetry.event("script", "print", "not ours", state=False)
        time.sleep(0.2)
        fake._finish(1, "done")

    while_it_runs(fake, new_start)
    assert assay("run", script(tmp_path, "wait"), "--out", str(tmp_path / "out")) == 7
    output = capsys.readouterr()
    assert "another start of a device" in output.err and "not ours" not in output.out


def test_the_device_starts_again_during_the_run(assay, fake, tmp_path):
    def reboot():
        while "script.result" not in fake.calls:
            time.sleep(0.01)
        fake.reboot()
        fake.cut_all()

    thread = threading.Thread(target=reboot)
    thread.start()
    assert assay("run", script(tmp_path, "wait"), "--out", str(tmp_path / "out")) == 5
    thread.join()
    record = record_of(tmp_path / "out")
    assert record["error"] == "The device started again during the run"


def test_an_exception_is_not_a_failed_script(assay, monkeypatch, capsys):
    monkeypatch.setattr(Device, "connect", lambda *a, **k: 1 / 0)
    assert assay("methods") == 5
    assert "internal error" in capsys.readouterr().err


def test_without_a_file_system(assay, fake, tmp_path, capsys):
    fake.has_files = False
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert "no file system" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def new_run(fake, device, tmp_path, text, out="out", **more):
    more.setdefault("telemetry", fake.telemetry.url)
    run = Run(device, script(tmp_path, text), tmp_path / out, **more)
    run.start()
    return run


@pytest.fixture
def device(fake):
    with Device.connect(fake.address) as device:
        yield device


def test_the_next_run_after_a_lost_session(fake, tmp_path):
    with Device.connect(fake.address, raise_after_loss=True) as device:
        device.heater.state()
        first = new_run(fake, device, tmp_path, "wait")
        while_it_runs(fake, fake.lose_session)
        report = first.wait(20)
        assert report.result == "stopped" and report.record["session_lost"]
        assert new_run(fake, device, tmp_path, "x", "two").wait(20).result == "done"


@pytest.mark.parametrize("leave", [False, True])
def test_give_up(fake, device, tmp_path, leave):
    run = new_run(fake, device, tmp_path, "wait", leave_running=leave)
    while "script.result" not in fake.calls:
        time.sleep(0.01)
    run.give_up()
    report = run.wait(20)
    assert report.result == ("unknown" if leave else "aborted")
    assert (fake.running is not None) == leave
    assert report.same_script is (None if leave else True)


def test_give_up_before_the_start_is_sent(fake, device, tmp_path):
    run = Run(device, script(tmp_path, "x"), tmp_path / "out")
    execute = run._execute

    def late(outcome):
        run.give_up()
        execute(outcome)

    run._execute = late
    run.start()
    report = run.wait(20)
    assert report.result == "not_started" and "script.start" not in fake.calls
    assert report.complete is None and report.same_script is None


def test_stop_between_the_check_and_the_start(fake, device, tmp_path):
    run = Run(device, script(tmp_path, "x"), tmp_path / "out")
    execute = run._execute

    def late(outcome):
        run.stop()
        execute(outcome)

    run._execute = late
    run.start()
    assert run.wait(20).result == "not_started" and "script.start" not in fake.calls


def test_a_script_that_cannot_be_followed_is_aborted(fake, device, tmp_path):
    fake.no_result = True
    abort = fake.do_script_abort

    def then_answer(run):
        fake.no_result = False
        abort(run)

    fake.do_script_abort = then_answer
    report = new_run(fake, device, tmp_path, "wait").wait(20)
    assert report.result == "aborted" and fake.running is None


def test_a_start_with_no_answer_is_aborted(fake, tmp_path):
    start = fake.do_script_start

    def slow(name, values):
        answer = start(name, values)
        time.sleep(1.0)
        return answer

    fake.do_script_start = slow
    with Device.connect(fake.address, call_timeout=0.7) as device:
        report = new_run(fake, device, tmp_path, "wait").wait(20)
    assert report.result == "aborted" and report.run.number == 1 and fake.running is None
    assert type(report.failure).__name__ == "CallTimeout"


def test_no_late_lines_and_slow_live_view(fake, device, tmp_path):
    release = threading.Event()
    lines = []
    run = new_run(
        fake, device, tmp_path, "x", on_line=lines.append, on_message=lambda _: release.wait(30)
    )
    report = run.wait(20)
    release.set()
    assert lines == ["hello from assay"]  # not behind on_message
    assert report.complete and report.messages_dropped > 0


def test_the_script_is_deleted_at_the_end(assay, fake, tmp_path):
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "--delete-script", "--out", str(out)) == 0
    assert not fake.files


def test_a_full_file_system(assay, fake, tmp_path, capsys):
    fake.full = True
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert "--delete-script" in capsys.readouterr().err


def test_the_version_in_the_list_before_the_start(assay, fake, tmp_path, capsys):
    entry = fake.do_script_list
    fake.do_script_list = lambda index: {**entry(index), "version": 1}
    assert assay("run", script(tmp_path, "x"), "--out", str(tmp_path / "out")) == 5
    assert "Nothing was started" in capsys.readouterr().err
    assert "script.start" not in fake.calls and not (tmp_path / "out").exists()


def test_params_of_this_run_only(assay, fake, tmp_path):
    def another_run():
        fake.telemetry.event("script", "run", 99)
        fake.telemetry.event("script", "param", "theirs=1", state=False)
        fake.telemetry.event("script", "run", 1)
        fake.telemetry.event("script", "param", 'ours="abc...', state=False)
        fake._finish(1, "done")

    while_it_runs(fake, another_run)
    assert assay("run", script(tmp_path, "wait"), "--out", str(tmp_path / "out")) == 0
    record = record_of(tmp_path / "out")
    assert record["params"] == {"ours": "abc"} and record["params_cut"] == ["ours"]


@pytest.mark.parametrize("address", ["foo:bar", "foo:99999"])
def test_a_wrong_device_address(capsys, address):
    assert main(["--device", address, "methods"]) == 2
    assert "host:port" in capsys.readouterr().err


@contextlib.contextmanager
def kept_open(fake, *call):
    """Run "assay-device call --keep-open", and give the process when the connection stays open."""
    command = [sys.executable, "-m", "assay_device.cli.main", "--device", fake.address]
    command += ["call", "--keep-open", *(call or ["heater.set", "target=37"])]
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ
    )
    try:
        assert "stays open" in process.stderr.readline()
        yield process
    finally:
        process.kill()
        process.communicate()


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_keep_open_until_a_signal(fake, number):
    fake.target = 40.0
    with kept_open(fake, "heater.state") as process:
        assert process.stdout.readline() == "target = 40.0 °C\n"  # it is there at once
        alives = fake.alives
        # Longer than the device waits for a sign of life
        time.sleep(fake.interval * fake.missed / 1000 + 0.5)
        assert process.poll() is None and fake.session and fake.alives > alives
        assert fake.count == 1 and fake.byes == 0
        process.send_signal(number)
        output, errors = process.communicate(timeout=30)
    assert process.returncode == 0 and fake.byes == 1 and fake.session is None
    assert output == "" and errors == ""


def refuse_and_cut(fake):
    fake.refuse_until = time.monotonic() + 60
    fake.cut()


def restart(fake):
    fake.reboot()
    fake.cut_all()


def bad_hello(fake):
    fake._open = lambda link, keys: link.send(cbor2.dumps([1]))
    fake.cut()


@pytest.mark.parametrize("loss", [FakeDevice.lose_session, restart, refuse_and_cut, bad_hello])
def test_keep_open_ends_when_the_connection_is_lost(fake, loss):
    with kept_open(fake) as process:
        loss(fake)
        _, errors = process.communicate(timeout=30)
    assert process.returncode == 5
    assert "connection to the device is lost" in errors and "switched off" in errors
    assert "Traceback" not in errors


def test_keep_open_stays_after_a_short_break(fake):
    with kept_open(fake) as process:
        fake.cut()
        time.sleep(1.0)
        assert process.poll() is None and fake.count == 1
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=30)
    assert process.returncode == 0 and fake.byes == 1


def test_keep_open_does_not_wait_after_a_failed_call(assay, fake, capsys):
    assert assay("call", "--keep-open", "heater.set", "target=200") == 2
    fake.set_claim("a script")
    assert assay("call", "--keep-open", "heater.set", "target=37") == 5
    assert "stays open" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "call",
    [
        ["--keep-open", "heater.set", "target=37"],
        ["heater.set", "--keep-open", "target=37"],
        ["heater.set", "target=37", "--keep-open"],
    ],
)
def test_keep_open_at_each_place(call):
    args = _parse(["call", *call])
    assert args.keep_open and args.method == "heater.set" and args.params == ["target=37"]
    assert not _parse(["call", "heater.set", "target=37"]).keep_open


@pytest.mark.parametrize("command", [["call", "heater.set", "--nothing"], ["stop", "extra"]])
def test_unknown_arguments_are_refused(command):
    with pytest.raises(SystemExit) as error:
        _parse(command)
    assert error.value.code == 2
