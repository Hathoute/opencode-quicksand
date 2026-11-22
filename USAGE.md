# USAGE

Run opencode with every agent tool execution inside a quicksand VM, using the
two standalone binaries — no repository checkout needed at runtime:

| Binary (inside every flavor zip) | Role |
|--------|------|
| `bin/sandbox[.exe]` | initializes or boots the Ubuntu VM (QEMU), mounts your current directory at `/data`, and exposes SSH |
| `bin/embed[.exe]` | the opencode embedder: an SDK server that places every session into the VM over SSH |

Both read the same `config.jsonc`. The VM's SSH port is allocated automatically
(first free loopback port from 52222) and published for the embedder.

## Prerequisites

- An OpenSSH client on PATH: `ssh`, `ssh-keygen`, `ssh-keyscan`
  - Windows: the "OpenSSH Client" optional capability
  - Linux: `openssh-client` · macOS: built in
- The `opencode` CLI on PATH (to drive the agent)
- A model provider API key (configured in `opencode.jsonc`, see below)
- ~2 GB disk for the VM image, ~2 GB RAM for the VM

## 1. Get the binaries

### Option A — download from a release

Draft releases are published on GitHub for every `v*` tag:
<https://github.com/Hathoute/opencode-quicksand/releases>

Each release contains (plus `checksums.txt`), for every platform:

```
sandbox-ubuntu-windows-x64.zip         sandbox-ubuntu-desktop-windows-x64.zip
sandbox-ubuntu-linux-x64.zip           sandbox-ubuntu-desktop-linux-x64.zip
sandbox-ubuntu-linux-arm64.zip         sandbox-ubuntu-desktop-linux-arm64.zip
sandbox-ubuntu-macos-arm64.zip         sandbox-ubuntu-desktop-macos-arm64.zip
```

Each zip is **self-contained**: `bin/` (the embedder + the sandbox launcher
with its interpreter, VM image, and QEMU binaries — nothing is extracted to
`%TEMP%` at runtime, so it also works on machines whose policy blocks
executing from temp, WinError 1260), a `config.jsonc` preset to the flavor's
image provider (`ubuntu` or `ubuntu-desktop`), and the `run/` configuration
tree. Pick the flavor matching your `sandbox.image` and the platform matching
your machine, extract the zip anywhere.

### Option B — build from source

Needs [bun](https://bun.sh) and, for the sandbox only, [uv](https://docs.astral.sh/uv/) (it manages
Python + PyInstaller itself; no system Python needed) and git:

```bash
git clone https://github.com/Hathoute/opencode-quicksand.git
cd opencode-quicksand

bun run build:embed           # → build/dist/embed-<current-platform>[.exe]
bun run build:sandbox ubuntu  # → build/dist/sandbox-ubuntu.zip (staged flavor zip)
bun run build:sandbox ubuntu-desktop
bun run build:sandbox         # → combined local-dev bundle (both image wheels)
```

`build:embed` cross-compiles: set `EMBED_TARGET=windows-x64|linux-x64|linux-arm64|macos-arm64`
(or pass it as the first argument) to build for another platform.
`build:sandbox` cannot cross-compile (PyInstaller) — build it on the target OS.

## 2. Set up `config.jsonc`

Both binaries resolve `config.jsonc` from their working directory by default;
pass `--config <file>` for anything else. All paths inside the config resolve
relative to the config file itself (`~` is supported).

```jsonc
{
  // ── opencode embedder ────────────────────────────────────────────────
  "opencode": {
    // Directory with your opencode.jsonc: provider auth (API key), default
    // model, and `"shell": "bash"` (the guest is Linux). This is where the
    // embedder reads credentials from.
    "configDir": "./run/config",
    // Persistent embedder state (SQLite database).
    "cacheDir": "./run/cache",
    // Host lifecycle sourced before embed startup; its Bash receives `exit`
    // during graceful shutdown so EXIT traps can stop MCP servers.
    "initScript": "./run/opencode/init.sh",
    // opencode commit the SOURCE build runs against. Required but unused by
    // the prebuilt embed binary.
    "tag": "ced73dc0f6c5b00c3a085b1d7b11ea31f790c5df",
    // Port the embedder listens on.
    "port": 14096
  },
  // ── sandbox VM ───────────────────────────────────────────────────────
  "sandbox": {
    "image": "ubuntu",        // base image
    "imageTag": "default",    // saved as ubuntu-default
    "cpus": 1,
    "memory": "512M",
    "diskSize": "10G",        // sparse qcow2
    "enableDisplay": false,   // true + TigerVNC viewer = see the VM desktop
    // Guest lifecycle run by the explicit --init operation (apt installs etc.).
    // SANDBOX_LIFECYCLE is "create" or "update".
    // Keep it LF-ended; CRLF breaks bash on the guest.
    "initScript": "./run/sandbox/init.sh",
    // Image storage + the published ssh-port file.
    "cacheDir": "./.quicksand/sandboxes",
    // Hostnames allowed on outbound TCP port 443 by the guest nftables policy.
    "firewall": {
      "allowed_https": []
    },
    // SSH/tool identity. Names and numeric IDs are both accepted.
    "execution": {
      "user": "quicksand",
      "groups": ["quicksand", "podman"]
    },
    // Extra host→guest mounts (CWD is always mounted at /data; reserved).
    "mounts": [
      { "host": "./cache/.m2", "guest": "/home/quicksand/.m2" }
    ],
    // Environment variables injected into every guest command.
    "env": {
      "MAVEN_OPTS": "-Dmaven.repo.local=/home/quicksand/.m2"
    },
    // Extra port forwards; SSH is forwarded automatically.
    "portMapping": [
      { "from": "Host(8080)", "to": "Guest(8080)" }
    ]
  }
}
```

Also create the embedder's config directory with an `opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "update": "disable",
  "shell": "bash",
  "model": "zai-coding-plan/glm-5.3-flash",
  "provider": {
    "zai-coding-plan": {
      "options": { "apiKey": "<your key>" }
    }
  },
  "mcp": {
    "servers": {
      "sandbox": {
        "type": "remote",
        "url": "http://127.0.0.1:18081/mcp",
        "oauth": false,
        "codemode": false
      }
    }
  }
}
```

A tracked template for the runtime tree lives in `run-template/` (repository
checkouts): copy it once and edit — `run/` is gitignored. Sandbox provisioning
lives under `run/sandbox/`; the host OpenCode lifecycle, environment, and
Supergateway configuration live under `run/opencode/`. Set
`GITLAB_PERSONAL_ACCESS_TOKEN` in the ignored runtime `.env` before starting;
the tracked template contains no secrets.

## 3. Run `sandbox-*`

Extract the flavor zip (`sandbox-<flavor>-<os-arch>.zip` → `sandbox-<flavor>/
bin/sandbox[.exe]` plus its `_internal/` support files, `config.jsonc`, and
`run/`). Run `bin/sandbox` from the directory whose contents should appear at
`/data` in the VM, pointing `--config` at the bundled `config.jsonc` (or any
config). Initialize once, then boot the persistent image:

```bash
cd /path/to/your/workspace          # this becomes /data
unpacked/bin/sandbox.exe --config unpacked/config.jsonc --init
unpacked/bin/sandbox.exe --config unpacked/config.jsonc
```

What happens:

- generates `ssh/quicksand_demo` (+ `.pub`) **next to the launcher exe** (inside
  the extracted folder) and injects the public key into the VM
- boots the VM, mounts the current directory at `/data`, applies
  `sandbox.mounts` and `sandbox.portMapping`, forwards guest SSH to the first
  free loopback port from 52222 (published to `sandbox.cacheDir/ssh-port`)
- `--init` runs `initScript` with `SANDBOX_LIFECYCLE=create|update`, rebuilds
  delta layer `1.qcow2` over preserved base `0.qcow2`, then exits
- normal mode boots the already-initialized image without running `initScript`
- prints `Sandbox is ready` when SSH answers
- starts the host-side sandbox MCP server at `http://127.0.0.1:18081/mcp`;
  its tools invoke the live VM through the Quicksand `Sandbox` object

Stop it with **Enter** in a console; when stdin is closed (background/CI) it
holds the VM open for **5 minutes**, then shuts down. Killing the process also
tears the VM down.

## 4. Run `embed-*.exe`

Start it AFTER the sandbox is ready (it reads the published ssh-port file).
It needs to know where the sandbox keypair is:

```bash
cd /path/to/your/workspace          # same directory as the sandbox: it is /data
export SSH_KEY=/path/to/unpacked/bin/ssh/quicksand_demo   # Windows: set SSH_KEY=...
unpacked/bin/embed.exe --config unpacked/config.jsonc --workspace .
```

- `--config` — same file the sandbox uses (defaults to `./config.jsonc`)
- `--workspace` — directory mounted at `/data` and used as every session's
  working directory (defaults to the current directory; keep it identical to
  the sandbox's start directory)
- `SSH_KEY` env — the sandbox keypair; `SSH_HOST` (default `localhost`) is optional.
  The launcher publishes the resolved `sandbox.execution.user` for the driver
- on boot it pins the VM's host key next to the keypair (`known_hosts`), so
  every agent tool call connects silently and verified

Ready when it prints:

```
opencode embedder listening on http://localhost:14096
```

Stop with CTRL+C.

## 5. Drive it

```bash
opencode run --server http://localhost:14096 --auto \
  "Run the shell command: uname -r && hostname && head -3 /data/README.md"
```

`uname -r` returns the VM kernel (`6.8.0-…-generic`): every Read/Write/Shell
tool call executed inside the sandbox. File writes in the guest land in your
working directory and vice versa. Prefer single commands or `&&` chains in
"run this" instructions — semicolon chains with unicode punctuation can trip
opencode's portable shell scanner.

## Gotchas

- **`initScript` line endings must be LF** — a CRLF checkout (Windows default)
  fails in the guest with `set: pipefail: invalid option name`. The image name
  changes with the script's bytes, so a converted script also avoids a
  pointless rebuild.
- **Start order matters**: sandbox first (publishes the ssh port), embedder
  second. Rebooting the VM generates a new host key — restart the embedder so
  it re-pins.
- **Keep sandbox and embedder on the same `config.jsonc`** and the same
  working directory, or the workspace mount and the SSH target will diverge.
- Ports: the SSH forward picks the first free port ≥ 52222; `sandbox.portMapping`
  hosts ports must be free on the host.
