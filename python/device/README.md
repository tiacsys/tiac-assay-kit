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

Before it sends a call, the library examines the type and the limits of each parameter. An error
of the library and an error of the device have the same classes, for example `OutOfRange` or
`Busy`. Each one has `code`, `reason` and `parameter`. All errors are subclasses of `AssayError`.

## The session

A thread of the client sends the signs of life. Thus the session stays while your program does
other work. An extension module that holds the GIL for some seconds stops this thread.

A broken connection is not an error: the client connects again and continues the session. If it
cannot connect for some time, a call raises `ConnectionLost`, and the client continues to try.
If the session is lost, the device stops a script of this session. The library then raises `SessionLost`:

* If `sent` is true, nobody knows if the method ran. Read the state of the device first.
* If `sent` is false, the library did not send the call.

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
class `Recorder` writes all messages to a file in a thread of its own.

## Scripts

```python
from assay_device import Scripts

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

## Another link

`Client` needs a function that returns a `Transport`: `send()`, `receive()` and `close()` for
complete messages. `TcpTransport` is the only one now.

## Threads, not asyncio

The calls block, and one thread of the client does the work on the link. In a notebook, a cell
that runs long blocks an asyncio event loop. The signs of life then stop and the session is lost.
A thread does not have this problem. A web service with asyncio can use `asyncio.to_thread`.
