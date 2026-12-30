# tiacsys-assay-cli

The command `assay`: work with an assay device from the command line.

> [!CAUTION]
> The disclaimer in the [README of the kit](../../README.md) applies: this is not a medical device.

In the root folder of the kit:

```console
$ uv sync
$ uv run assay --device 127.0.0.1 methods
$ uv run assay call heater.set target=37
$ uv run assay run dose.lua volume=3 --out runs/dose-1
$ uv run assay stop
```

Give `--device` and `--telemetry` before the command, or set `ASSAY_DEVICE` and
`ASSAY_TELEMETRY`.

Each command is one session. A service of the device can switch things off when a session ends.
For example, the sample `samples/rpc` of Bridle stops its fan after `assay call fan.set`. To keep
such a thing on, add `--keep-open`:

```console
$ uv run assay call --keep-open heater.set target=37
```

The command prints the result and keeps the connection until you press Ctrl-C. If the connection
is lost or the device starts again, the command ends with code 5.

## run and stop

`run` uploads the script, starts it with the values and shows its output. A value is `true`,
`false`, a number or a text. Write `'label="3"'` for a text that looks like a number.

A run whose values do not fit the script is `refused`: `setup()` and `main()` do not run.
**`teardown()` runs**, with the default values. `run.json` has the reason. Add `--no-telemetry` for a firmware without telemetry. Then there is no recording and
no output of the script.

Press Ctrl-C to stop the script, and a second time to abort it. A third Ctrl-C gives up: `assay`
saves the data and ends.

Each script name stays on the device. With `--delete-script`, `run` deletes the script at the end.

The device has one session at a time. Thus `assay stop` gets "refused" while `assay run` waits for
its script. Use it for a script that another program left, for example from the shell.

The telemetry has one reader at a time: close the live page before a run.

## The data of a run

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

## Exit codes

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
