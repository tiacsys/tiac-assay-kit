# TiaC Systems Assay Kit

> [!CAUTION]
> **This is a demonstration, not a medical device and not an in vitro diagnostic (IVD) product.**
> It has no intended medical purpose, went through no conformity assessment, and makes no claim
> to meet any regulation or standard. Do not use it, or values that it shows, for diagnosis,
> treatment, or any decision about the health of people or animals. Do not use it to control
> real heaters, pumps or other equipment: it has no proven protection against faults.

Programs for the Linux machine next to the device of
[Bridle Assay](https://github.com/tiacsys/bridle-assay). They send scripts to the device, run
them, and store the data.

* `python/`: Python packages, one [uv](https://docs.astral.sh/uv/) workspace
* `web/`: npm projects, one npm workspace. The web IDE is in [`web/ide`](web/ide/README.md).

| Package                              | Content                                   |
|--------------------------------------|-------------------------------------------|
| [`python/device`](python/device)     | Library: RPC client and telemetry reader  |
| [`python/cli`](python/cli)           | Command `assay`: run a script, save data  |

Run the checks and the tests in the root folder:

```console
$ uv sync
$ uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest
```

To test against a real device or `native_sim`, give its address:

```console
$ ASSAY_TEST_DEVICE=127.0.0.1 uv run pytest
```
