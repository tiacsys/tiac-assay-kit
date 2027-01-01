# tiacsys-assay-device

A Python library for an assay device, and the command `assay-device`. The library calls the methods
of the device over the RPC and reads the telemetry. The messages are in `rpc.cddl` and `telemetry.cddl` of
[Bridle](https://github.com/tiacsys/bridle). The library is for Python 3.13 or newer.

> [!CAUTION]
> The disclaimer in the [README of the kit](../../README.md) applies: this is not a medical device.

## Call methods

```python
from assay_device import Device

with Device.connect("127.0.0.1") as device:  # "host" or "host:port", default port 8081
    device.help()  # all methods with units and limits
    device.heater.set(target=37)
    print(device.heater.state().temperature)
```

The library builds `device.heater.set` from the description that the device sends. It generates no
code. In a notebook, use Tab to complete a name and `?` to read its help.

A `Device` from `connect` ends its session with `close()`, at the end of the `with` block, or
when the program has no reference to it any more. After a fork, open a new one in the child.

Before it sends a call, the library examines the type and the limits of each parameter. An error
of the library and an error of the device have the same classes, for example `OutOfRange` or
`Busy`. Each one has `code`, `reason` and `parameter`. All errors are subclasses of `AssayError`.

## The session

A thread of the client sends the signs of life. Thus the session stays while your program does
other work. An extension module that holds the GIL for some seconds stops this thread.

A broken connection is not an error: the client connects again and continues the session.

Three errors can leave a call without a known end. Each one has `sent`:

| Error | Meaning |
| --- | --- |
| `SessionLost` | The session ended. The device stops a script of this session. |
| `ConnectionLost` | The client cannot connect for some time. It continues to try. |
| `CallTimeout` | The device answers signs of life, but not the call. |

* If `sent` is true, the method can have run, or can still run. Ask the device for its state
  before you send the call again.
* If `sent` is false, the call did not go to the device.

After `CallTimeout` the call stays open. The next call waits for its end, and raises `CallTimeout`
with `sent` false if it does not come.

An answer that does not agree with the contract raises `ProtocolError`. The client waits a short
time, then connects again.

A `SessionLost` comes to each call that was on the way. A call after that goes into the new
session, also if your program does not know about the loss. To hear about the connection, give
`on_state=function`. It gets `"disconnected"`, `"connected"`, `"session-lost"`, `"lost"` or
`"closed"`. To send a call only if the session is still the one that you know, give its number.
`client.call` and each method take `session=`:

```python
from assay_device import Device, SessionLost

with Device.connect("127.0.0.1", on_state=print) as device:
    session = device.session
    device.heater.set(target=37, session=session)
    try:
        device.heater.state(session=session)
    except SessionLost:
        session = device.session  # the device switched things off: set them up again
        device.heater.set(target=37, session=session)
```

A program with one thread can give `raise_after_loss=True` instead. Then the next call of each
thread raises `SessionLost` once after a loss.

`on_state` and `on_event` run in one thread of their own. They can call the device, and a slow one
does not disturb the session.

The device has one session at a time. A second program gets `Refused`.

## Keep the description

```python
device.description.save("heater-1.json")  # one file for each firmware
device = Device.connect("127.0.0.1", expect="heater-1.json")
```

With `expect`, a device with another description raises `DescriptionMismatch`.

## Read the telemetry

```python
from assay_device import TelemetryReader, read_recording, telemetry_url

with TelemetryReader(telemetry_url("127.0.0.1")) as reader:
    message = reader.read(timeout=1.0)  # message.raw and message.body, or None
for message in read_recording("recording.cbor"):
    print(message.body)
```

A gap is visible. The device sends `Lost`, and after a broken connection a new `Hello` comes. The
reader tries to connect again until `close()`; `on_connection` says when it breaks.

The class `Recorder` writes the bytes of all messages to a file in a thread of its own. A message
that the library cannot read does not stop it.

## Scripts

```python
import time
from pathlib import Path

from assay_device import Device, Scripts

with Device.connect("127.0.0.1") as device:
    scripts = Scripts(device)
    scripts.upload("dose", Path("dose.lua").read_bytes())
    run = scripts.start("dose", {"volume": 3})
    while (result := scripts.result(run)) is None:
        time.sleep(0.5)
    print(result.result, result.error)  # "done", "failed", "stopped", "aborted" or "refused"
```

`start` examines only the number and the length of the values. A wrong name, type or value gives
the result `refused`. The device keeps only the last results: `result` raises `BadState` for an
older run. A device without a file system has no `upload` and no `delete`.

The end of a session stops a script that this session started.

## Run a script and save its data

`Run` does all of `assay-device run` for a program, for example a service:

```python
from assay_device import Device, Run, telemetry_url

with Device.connect("127.0.0.1") as device:
    run = Run(
        device,
        "dose.lua",
        "runs/dose-1",
        values={"volume": 3},
        telemetry=telemetry_url("127.0.0.1"),
        on_line=print,
    )
    run.start()  # raises if nothing was started
    while (report := run.wait(timeout=1.0)) is None:
        pass  # run.stop() and run.abort() can come from any thread
    print(report.result, report.complete, report.failure)
```

One `Run` reads the telemetry for both: the recording, and `on_message` for a live view.
`on_line` and `on_note` run in one thread of the `Run`, and `on_message` in another. A slow one does
not stop the recording. If `on_message` is too slow, the oldest messages are dropped for it, and
`report.messages_dropped` counts them.

* The recording goes on for `tail` seconds (1.0) after the end of the script, for the last samples.
* `report.complete` and `report.same_script` are None if this is not known, for example without
  telemetry.
* `run.give_up()` aborts the script and saves what is there. A `Run` that cannot follow its script,
  for example after `CallTimeout`, aborts it too. With `leave_running` the script goes on.
* With `delete_script=True`, the `Run` deletes the script on the device at the end. Without it,
  scripts with new names fill the file system of the device.

## The command `assay-device`

With the command, you can use a device without a program of your own, for example to test a
firmware.

In the root folder of the kit:

```console
$ uv sync
$ uv run assay-device --device 127.0.0.1 methods
$ uv run assay-device call heater.set target=37
$ uv run assay-device run dose.lua volume=3 --out runs/dose-1
$ uv run assay-device stop
```

Give `--device` and `--telemetry` before the command, or set `ASSAY_DEVICE` and
`ASSAY_TELEMETRY`.

Each command is one session. A service of the device can switch things off when a session ends.
For example, the sample `samples/rpc` of Bridle stops its fan after `assay-device call fan.set`.
To keep such a thing on, add `--keep-open`:

```console
$ uv run assay-device call --keep-open heater.set target=37
```

The command prints the result and keeps the connection until you press Ctrl-C. If the connection
is lost or the device starts again, the command ends with code 5.

### run and stop

`run` uploads the script, starts it with the values and shows its output. A value is `true`,
`false`, a number or a text. Write `'label="3"'` for a text that looks like a number.

A run whose values do not fit the script is `refused`: `setup()` and `main()` do not run.
**`teardown()` runs**, with the default values. `run.json` has the reason.

Add `--no-telemetry` for a firmware without telemetry. Then there is no recording and no output of
the script.

Press Ctrl-C to stop the script, and a second time to abort it. A third Ctrl-C gives up:
`assay-device` saves the data and ends.

Each script name stays on the device. With `--delete-script`, `run` deletes the script at the end.

The device has one session at a time. Thus `assay-device stop` gets "refused" while
`assay-device run` waits for its script. Use it for a script that another program left, for example
from the shell.

The telemetry has one reader at a time: close the live page before a run.

### The data of a run

`--out` names a folder for one run. `run` never writes over the data of a run.

| File             | Content                                                        |
|------------------|----------------------------------------------------------------|
| `recording.cbor` | All telemetry messages. The live page of the device opens it.  |
| `script.lua`     | The script file, byte for byte                                 |
| `run.json`       | Values, run, device and versions, start and end, and result    |

In `run.json`, `values` are the values that you gave. `params` are the values that the script
used, with its defaults. They come from the telemetry. `run` compares the version of the script
on the device with your file, before the start and at the end.

The folder and `run.json` exist before the script starts, and stay, also after an error or Ctrl-C.
`result` is `null` while the run goes on, `not_started` if the script did not start, and `unknown`
if nobody knows how it ended.

The recording goes on for one second after the end of the script, for the last samples.
`recording.complete` is false if data is missing, for example after a broken connection. A text
value that is too long for the telemetry is cut in `params`; `params_cut` names it. The
telemetry must come from the same device as the RPC: else `run` starts nothing.

### Exit codes

| Code | Meaning                                      |
|------|----------------------------------------------|
| 0    | The script is done, or the command succeeded |
| 1    | The script failed                            |
| 2    | The command line or a value in it is wrong   |
| 3    | The script was stopped                       |
| 4    | The script was aborted                       |
| 5    | Another error, or the result is unknown      |
| 6    | The values do not fit: `main()` did not run  |
| 7    | The script is done, the recording not complete |

## Another link

`Client` needs a function that returns a `Transport`: `send()`, `receive()` and `close()` for
complete messages. `TcpTransport` is the only one now.

## Threads, not asyncio

The calls block, and one thread of the client does the work on the link. In a notebook, a cell
that runs long blocks an asyncio event loop. The signs of life then stop and the session is lost.
A thread does not have this problem. A web service with asyncio can use `asyncio.to_thread`.
