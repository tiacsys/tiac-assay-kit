<!--
SPDX-FileCopyrightText: 2026 TiaC Systems
SPDX-License-Identifier: Apache-2.0
-->

# Assay DevKit

A first state of the web IDE for assay scripts, based on
[Eclipse Theia](https://theia-ide.org/). It has a file explorer, a text editor with Lua syntax
highlighting and the standard Theia views. It cannot run or debug scripts.

> [!CAUTION]
> **Do not make the port of the IDE reachable from other computers.** Theia has a terminal. Each
> person who reaches the port can run commands with your user rights. There is no login.
> The server listens only on `127.0.0.1`. Other users of the same computer can also reach it.
> The server also accepts requests with a foreign host name. Thus a hostile web page in a browser on
> this computer can possibly reach it (DNS rebinding). Stop the server when you do not use it.

## What you need

* Linux on x86-64 or arm64. Only x86-64 was tried.
* Node.js 24 LTS with npm 11. Node.js 22 is too old for Theia 1.78.
* For native modules: a C/C++ compiler, `make`, Python 3 and `pkg-config`.
* The library `libsecret` and its development files.
* A network connection for the installation and the build.
* About 1.5 GB of free disk space.

## Build

Do these commands in the root folder of the repository:

```sh
export PUPPETEER_SKIP_DOWNLOAD=1  # no download of a test browser
npm ci
npm run build
```

## Start

```sh
npm start
```

1. Open <http://127.0.0.1:3000> in a browser on the same computer.
2. Theia asks if you trust the authors of the folder. Answer the question.
3. Open a `.lua` file in the explorer.

The IDE opens the folder [`example-workspace`](example-workspace). To work in a different folder,
use **File > Open Folder**. To stop the server, push Ctrl+C.

Theia keeps your settings in `~/.theia`.

## Where the plugins come from

The build downloads VS Code extensions from [Open VSX](https://open-vsx.org/) into `plugins/`.
The list is `theiaPlugins` in [`package.json`](package.json). Each URL contains a fixed version.

| Extension | Version | Use | License |
|---|---|---|---|
| [`vscode.lua`](https://open-vsx.org/extension/vscode/lua) | 1.95.3 | Lua grammar | MIT |

This grammar is older than Lua 5.5. It does not show `global` as a keyword.

## Folders

* `package.json`: the Theia application, its modules and its plugins
* `../layout/`: a small Theia extension that shows the file explorer at the first start
* `example-workspace/`: example scripts. The functions of the device can change.
