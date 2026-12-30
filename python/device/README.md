# tiacsys-assay-device

A Python library for an assay device. It calls the methods of the device over the RPC and reads
the telemetry. The messages are in `rpc.cddl` and `telemetry.cddl` of
[Bridle](https://github.com/tiacsys/bridle). The library is for Python 3.11 or newer.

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

`Run` does all of `assay run` for a program, for example a service:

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

## Another link

`Client` needs a function that returns a `Transport`: `send()`, `receive()` and `close()` for
complete messages. `TcpTransport` is the only one now.

## Threads, not asyncio

The calls block, and one thread of the client does the work on the link. In a notebook, a cell
that runs long blocks an asyncio event loop. The signs of life then stop and the session is lost.
A thread does not have this problem. A web service with asyncio can use `asyncio.to_thread`.
