# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from assay_cli.main import main
from assay_device import read_recording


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
    assert assay("call", "heater.set", "target=200") == 5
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
    assert "\n".join(record["script"]["lines"]) + "\n" == text
    assert record["start"] < record["end"]
    assert record["device_time_us"]["start"] < record["device_time_us"]["end"]
    assert record["recording"]["has_end"]
    messages = list(read_recording(out / "recording.cbor"))
    assert len(messages) == record["recording"]["messages"]
    assert "hello from assay" in capsys.readouterr().out
    # The data of a run is never written again.
    assert assay("run", script(tmp_path, text), "--out", str(out)) == 5


def test_a_script_that_fails(assay, tmp_path):
    assert assay("run", script(tmp_path, "fail"), "--out", str(tmp_path / "out")) == 1
    assert json.loads((tmp_path / "out" / "run.json").read_text())["error"] == "boom"


def test_no_run_leaves_no_folder(assay, tmp_path, capsys):
    out = tmp_path / "out"
    assert assay("run", script(tmp_path, "x"), "a=1", "--out", str(out)) == 5
    assert "no parameters" in capsys.readouterr().err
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
    command = [sys.executable, "-m", "assay_cli.main", "--device", fake.address]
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


def test_stop(assay, fake, capsys):
    assert assay("stop") == 0
    assert fake.calls == ["script.stop"]
