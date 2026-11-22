# Findings — opencode-on-quicksand POC

Working setup: quicksand Ubuntu VM (configured SSH port forward, key auth via `ssh/quicksand_demo`,
host `./data` mounted at `/data`, NetworkMode.FULL) + opencode embedder
(`run_opencode.ps1` → `poc/embed.ts`) with an SSH environment driver (`poc/driver.ts`).

## 1. Embedded host defaults to an isolated in-memory database

**Symptom:** `opencode run --server http://localhost:4096` reports that the
configured model is unavailable, even though the normal opencode installation
has an active stored credential.

**Root cause:** `packages/sdk/src/internal/host.ts` boots the embedded server with
`database: { path: ":memory:", ...server.database }`. Credentials stored in the
normal global DB (`~/.local/share/opencode/opencode.db`, migrated from legacy
`auth.json`) are therefore invisible to the embedder.

**Fix (applied):**

- read `opencode.configDir` from `config.jsonc` and pass it through
  `ServerOptions.config.directory`. Its `opencode.jsonc` defines the model and
  provider authentication (including `{env:...}` or `{file:...}` substitutions)
  while preserving native JSONC parsing, supplementary directories, and watching
- read `opencode.cacheDir` and pass
  `database: { path: "<opencode.cacheDir>/opencode.db" }` to
  `EmbeddedHost.create`, replacing `:memory:` with persistent SQLite state

## 2. Session placement event handling (superseded)

**Symptom:** sessions created by `opencode run --server …` were never placed into
the ssh workspace; `failed to place session undefined: … NotFoundError … session.ts:54`.

**Root cause:** `Bus.subscribe(D)` emits `Event.Payload<D>` **envelopes** — the event
payload fields live under `event.data`, not at the top level
(`packages/schema/src/event.ts` `PayloadBase`). `embed.ts` read `event.sessionID`
(undefined) instead of `event.data.sessionID`.

**Earlier fix:** read `event.data.sessionID` in the placement subscriber.
This subscriber was removed by the direct Environment binding in finding #11;
sessions no longer need placement events.

## 2b. Shell tool issued host-shell commands to the Linux guest

**Symptom:** after placement worked, the agent's shell command arrived at the VM as
`C:\WINDOWS\System32\WindowsPowerShell\v1.0\powershell.EXE -Command …` — bash:
`command not found`. The shell tool resolves its shell against the **host**
platform (`packages/core/src/shell/select.ts`, falls back to `win()[0]` = PowerShell
when no config shell is set).

**Fix (applied, two parts):**
1. The `opencode.jsonc` under `opencode.configDir` sets `shell: "bash"`, so the tool resolves
   a bash shell and the model writes POSIX commands.
2. `driver.ts` `guestShell()` translates Windows shell invocations at the spawner
   boundary (same philosophy as the path map): powershell/pwsh/cmd → guest
   `bash -c <script>`; `*.exe` bash paths → plain `bash`.

**Verified end-to-end** (`opencode run --server … --auto` with a configured model,
prompted to run `hostname; whoami; uname -a; cat /data/data.txt`):

```
localhost
root
Linux localhost 6.8.0-147-generic … x86_64 GNU/Linux
hello from mounted host
```

## 2c. Provider ECONNRESET — RESOLVED: Bun.serve idleTimeout

Every multi-step run died after its first tool result with
`Transport: ECONNRESET: The socket connection was closed unexpectedly`. The
embedder logs showed `Bun.serve() timed out a request after 10 seconds` at the
same moments: Bun's default `idleTimeout` (10s) kills requests that sit idle —
exactly what happens while the model thinks before streaming its next step.

**Fix (applied):** `embed.ts` passes `idleTimeout: 255` (Bun's max) to
`Bun.serve`. Multi-step sessions now run to completion without transport errors.

## 9. Files-plane writes: stdin was discarded (empty files / hangs)

**Symptom:** `data.txt` truncated to 0 bytes after model write attempts; the
interactive session stuck on the Edit/Write tool.

**Root cause:** `execDefaults.write` sends file bytes via `command.options.stdin`
(a `Stream<Uint8Array>`) into a remote `cat > "$1"` — the spawner is contractually
responsible for pumping that stream into the child's stdin. The ssh driver spawned
ssh with `stdin: "ignore"` and declared `stdin: Sink.drain`, so file bytes were
discarded (`cat` wrote 0 bytes — truncating the file) and depending on how stdin
was handled the remote `cat` could wait on EOF (the hang).

**Fix (applied):**
- spawn with `stdin: "pipe"`, pump `command.options.stdin` into Bun's stdin sink,
  always `end()` it so the guest sees EOF
- `handle.stdin` is a real `Sink.forEach` writer instead of `Sink.drain`

**Verified:** model read `data.txt`, wrote `patched using opencode`, re-read it;
host and guest files both show identical 23-byte content (mount write-through
works in both directions). Also added `SSH_DRIVER_LOG=1` tracing
(`run_opencode.ps1` sets it): every spawn logs the remote command line, cwd,
stdin mode, and exit code with stdout/stderr byte counts.

## 10. PyInstaller packaging of sandbox.py (frozen-mode pitfalls)

`sandbox.exe` = PyInstaller onefile (351 MB: interpreter + deps + Ubuntu image +
QEMU binaries + dist metadata). Four frozen-mode issues, all handled in the
launcher modules / build flags:

1. **Reaper fork bomb:** quicksand spawns QEMU as
   `[sys.executable, _reaper.py, "--", qemu...]`. Frozen, `sys.executable` is
   `sandbox.exe` → every spawn re-ran the whole app (~200 processes in seconds).
   Fix: `patch_frozen_qemu()` monkeypatches `VMProcessManager.start` to spawn
   QEMU directly. Trade-off: the reaper's crash-cleanup is gone (orphaned QEMU
   if the exe dies hard); graceful stop still works — `terminate()` closes
   stdin, waits, then hard-kills QEMU. Also note the class is
   `VMProcessManager`, not `QemuProcess`.
2. **`__file__` in temp dir:** PyInstaller onefile extracts to `%TEMP%\_MEIxxx`,
   so `Path(__file__).parent` points at throwaway files. Fix: `launcher_dir()`
   returns `Path(sys.executable).parent` when frozen — `data/` and `ssh/` are
   created next to the exe.
3. **Entry-point metadata:** image providers are discovered via the
   `quicksand.images` entry point and versions via `importlib.metadata` —
   PyInstaller ships no dist metadata by default. Fix: `--copy-metadata` for
   quick-sandbox/core/qemu/ubuntu/smb (plus `--collect-all` for package data:
   qcow2/kernel/initrd + QEMU binaries).
4. **onfile startup cost:** ~351 MB extraction to %TEMP% per launch (~10–20 s).
   Use `--onedir` instead if startup latency matters more than a single file.

Verified: `dist\sandbox.exe` boots the VM and answers SSH on its configured host port (banner +
key auth), and serves the mounted `data/data.txt` through the mount.

## 8. Streaming: guest commands deliver lines as printed

The ssh spawner's `stdout`/`stderr` handles are live Bun pipe streams, so the only
buffering in the chain was **remote-side**: without a TTY, guest programs
block-buffer stdout (4-8KB before sshd forwards anything).

**Fix (applied):** `driver.ts` `lineBuffered()` wraps the guest command in
`if command -v stdbuf >/dev/null 2>&1; then exec stdbuf -oL -eL <cmd>; else exec <cmd>; fi`
— line-buffered when the guest has stdbuf, byte-identical fallback otherwise.
The file plane (`sh` scripts from `execDefaults`) is deliberately left unwrapped
to keep its exact-format parsing byte-identical.

**Verified** (`poc/stream-test.ts`, command prints a line every 2s):

```
+2.1s stdout: "line-1\n"
+4.1s stdout: "line-2\n"
+6.1s stdout: "line-3\n"
+8.1s stdout: "line-4\n"
+10.1s stdout: "line-5\n"
+12.1s exit=0
```

**Residual limits:** `stdbuf` (LD_PRELOAD) only helps C-stdio programs; Python and
Node do their own userspace buffering — use `python3 -u` / unbuffered flags for
those. The opencode shell tool still *returns* its result at process end by design
(backing file + bounded tail); streaming consumers reading the Handle streams get
lines live.

## 3. Client/server version skew

The global CLI is 2.2.6; the embedder runs the pinned checkout
(`ced73dc0f6c5b00c3a085b1d7b11ea31f790c5df`) and reports "version unknown".
Consequences observed:
- CLI warns `Server … has version unknown … Continuing anyway` (harmless)
- `opencode models` (CLI registry) lists models the pinned server's catalog may not
  have — trust `/api/model` on the server for what is actually available
- Useful server introspection routes (via `opencode api --server http://localhost:4096`):
  `/api/provider`, `/api/model`, `/api/model/default`; spec at `/openapi.json`

## 4. Windows PowerShell 5.1 + EAP=Stop kills native commands on stderr

`$ErrorActionPreference = "Stop"` converts a native command's stderr output (bun's
`Resolving dependencies` progress, git chatter) into a terminating
`NativeCommandError` — the script dies mid `bun install`. Fixed in
`run_opencode.ps1` with an `Invoke-Native` helper: run native commands with
`$ErrorActionPreference = "Continue"` locally, then fail explicitly on
`$LASTEXITCODE`. Note git suppresses progress when stderr is redirected, which is
why only the bun step crashed.

## 5. quicksand mounts on Windows (context for why this sandbox uses FULL)

- QEMU on Windows silently fails to spawn `guestfwd=tcp:…-cmd:` helpers
  (`_tcp_relay.py`): slirp accepts the guest's TCP, then the stream dies —
  `mount error(112): Host is down`, host SMB server sees zero connections.
  No firewall involvement (loopback connect verified working; no block events).
- quicksand `MOUNTS_ONLY` (default) routes mounts through exactly that broken
  helper ⇒ boot-time mounts fail on Windows. `NetworkMode.FULL` routes mounts via
  the slirp gateway (`10.0.2.2:port`) and works — that's what `sandbox.py` uses.
- Same mechanism backs `Forward(Guest, Host)` port forwards ⇒ likely broken on
  Windows in all network modes (untested here, same code path:
  `quicksand_core/qemu/platform.py::_relay_guestfwd`, called from
  `_build_network_args` regardless of network mode).
- Not yet reported upstream (neither microsoft/quicksand nor qemu-project;
  searched both trackers — no existing issue for the Windows `cmd:` spawn failure).

## 11. Bind every Location directly to the SSH Environment

**Symptoms:** post-create placement could race the first tool call and execute it
on the host. After sessions were born directly in an SSH workspace, live shell
output still failed: the capture file grew while `/api/shell/<id>/output`
returned 404.

**Root cause:** Location services are keyed by both `directory` and
`workspaceID`, but shell HTTP routes accept `Location.PublicRef`, which omits
`workspaceID`. Session tools wrote output in the workspace Location while shell
polling opened a separate implicit-local Location. Final output still appeared
because tool completion read from the original session-owned Shell service.

**Fix (`embed.ts`):** replace the Location-scoped `Environment.node` with one
SSH-backed Environment for every Location. Sessions remain ordinary
directory-only sessions, so tool execution and `/api/shell` polling address the
same Shell service. The workspace provider, create interception, placement
subscriber/sweep, and custom `session_move` plugin are removed. Startup submits
one migration for persisted sessions carrying the former workspace ID. Since
directory-only shell invocations normally inherit `process.env`, the SSH driver
also removes unchanged host variables before composing explicit `sandbox.env`
and tool/session variables for the guest. POSIX adapters reduce known shell
executables to their basename so host paths such as `/opt/homebrew/bin/bash` do
not leak into the Linux guest command line.

## 12. Shell scanner rejects some compound prompts

**Symptom:** a prompt asking the model to run `hostname; whoami; uname -a;
head -3 /data/README.md — show the complete output` fails the tool call with
`Portable shell scanner cannot analyze command: invalid-structure` (the same
error reproduces in any host running the portable scanner, including the
opencode harness itself).

**Cause:** the shell tool analyzes the command the model wants to run with the
portable (non-wasm) scanner; the semicolon chain + unicode punctuation
combination trips its tokenizer. Single commands and `&&` chains analyze fine.

**Workaround:** phrase prompts with single commands or `&&` chains; avoid `;`
chains and unicode punctuation inside "run this" instructions.

## 13. ssh-keyscan of "localhost" fails on IPv6-first hosts

**Symptom:** embedder boot logs `ssh-keyscan got no host key from
localhost:2222 (sandbox down?)`, no `known_hosts` is pinned, and every driver
ssh call prints `Warning: Permanently added '[localhost]:2222' …` into stderr.

**Root cause:** the quicksand port forward binds `127.0.0.1` only. On Linux,
`localhost` typically resolves to `::1` first, and `ssh-keyscan` — unlike the
ssh client — does not fall back across address families, so the scan returns
nothing while interactive `ssh root@localhost` works fine. Invisible on the
IPv4-first Windows host this was developed on.

**Fix (applied):** `embed.ts` scans the forward's literal bind address
(`127.0.0.1`) when the configured host is `localhost`.

## 14. Host-configured MCP servers spawn inside the guest (exit 127)

**Symptom:** embedder log shows `spawning process { command:
"/home/pan/.local/bin/browse", args: ["mcp"] }` routed through the ssh driver,
dying with exit code 127 in the VM.

**Cause:** MCP servers discovered from host config are launched through the
Location Environment — i.e. inside the sandbox — where their host-install paths don't
exist.

**Status: observed, not addressed.** Harmless for Read/Write/Shell (sessions
proceed normally); a proper fix would filter host MCP configs at the embedder
boundary.

## 15. POSIX platform adapters implemented (Linux verified)

`driver-linux.ts` / `driver-macos.ts` were throwing stubs — every session
tool call on a POSIX host died with `… not implemented for Linux hosts yet`,
which had kept steps 3–4 of TESTING.md Windows-only. Both adapters are now
implemented (guestShell passthrough — POSIX hosts issue POSIX commands
already; toGuestPath — case-sensitive prefix match, `/`-separators).
**Verified on Linux** end-to-end: guest `uname -r` on the first tool call
(no FINDINGS #11 host leak), Write/Read through the files plane with matching
sha256 on both sides of the mount, stream-test lines ~2s apart, guest-native
`/data/...` paths passing through unmangled. macOS is implemented by symmetry
and untested on hardware.

## 16. Python tooling moved to uv (lockfile, managed python, pip kept on purpose)

`pip install 'quick-sandbox[qemu,ubuntu]'` alone is misleading: PyPI hosts
only ~3.7KB **stub** wheels for the image/qemu packages. The real fat wheels
(e.g. `quicksand_ubuntu-0.10.2-py3-none-manylinux_2_17_x86_64.whl`, ~309MB)
live on quicksand's own PEP 503 index
(`https://microsoft.github.io/quicksand/simple/`), and quicksand upgrades
stub→fat at first boot by shelling out to `python -m pip install --index-url
<quicksand-index> --extra-index-url pypi …` (`quicksand/cli/install.py`,
`quicksand_core/_index.py`). No pip config is needed anywhere — the index is
baked into the package.

Two consequences for uv:

1. uv-created environments ship **without pip**, so the lazy installer would
   die. Fix: `pip` is a declared project dependency (`pyproject.toml`) —
   `uv sync` installs it and the stub→fat upgrade works untouched.
2. The fat wheels cannot be locked portably (same name+version as the stub,
   per-platform wheels on a custom index), so `uv.lock` pins the stubs and
   first boot performs the fat download with pip into `.venv`. Re-running
   `uv sync` afterwards is fine: name+version still match the lock, so uv
   does not strip the fat wheel.

Everything else is uv-idiomatic now: `uv.lock` committed, `.python-version`
pins 3.12 (uv downloads the interpreter — no system-python prerequisite; the
`PYTHON` env var and `venvPython()` path juggling are gone), scripts run
`uv sync --frozen` then `uv run --no-sync --project <root>` (`--project`
selects the environment WITHOUT changing the child's cwd — critical because
sandbox.py mounts its CWD at /data in the guest). PyInstaller lives in a
`build` dependency-group so runtime syncs stay slim.

## 17. Sandbox initialization uses a tagged rolling image

`sandbox.image` selects the Quicksand base image and `sandbox.imageTag` names
the persistent save as `<image>-<imageTag>`. The explicit `--init` operation
runs `sandbox.initScript` with `SANDBOX_LIFECYCLE=create` or `update`; normal
startup requires and boots an already-initialized save without running it.

`--init` stages the preserved `overlays/0.qcow2`, creates a fresh empty
`overlays/1.qcow2` child, and boots that staged chain. Quicksand writes boot and
script changes into its temporary runtime overlay; after shutdown that captured
overlay is metadata-rebased directly onto layer 0 and installed as layer 1.
Therefore layer 1 contains only changed clusters rather than a second full-disk
copy. The completed directory atomically replaces the old tagged save; failures
keep or restore the previous valid image.

The earlier implementation converted the complete initialized chain to a
standalone qcow2 and then rebased it onto layer 0. That preserved data but left
almost every cluster allocated in layer 1, making it approximately as large as
layer 0. Direct `qemu-img convert -B <base>` had previously lost backing-chain
data after a large apt transaction. Capturing Quicksand's native write overlay
and removing only its known-empty intermediate backing avoids both problems.

The script's sibling `init/` directory is mounted at `/mnt/init` only during
`--init`. Quicksand excludes mounts from saves, so those files are not persisted
unless the script copies them into the guest filesystem. Lifecycle scripts must
be idempotent because explicit updates can be run repeatedly.

## 18. Closing the CLI event stream crashed the embedder

**Symptom:** `opencode run` completed successfully, then `poc/embed.ts` exited
with `AbortError: The connection was closed` as soon as the CLI disconnected.

**Root cause:** the CLI intentionally aborts its `/api/event` SSE subscription
after a non-interactive run. Bun represents the closed socket by aborting the
inbound `Request`; forwarding that signal into SDK `OwnedFetch` errors the
response body, which Bun reports as an unhandled rejection and treats as fatal.

**Fix (applied):** `/api/event` is forwarded with a fresh request signal.
Cancelling Bun's returned response body still cancels the embedded stream and
releases the subscription, but the expected socket close no longer becomes a
server exception. Other endpoints retain their original abort propagation.

## 19. Bun module misses bypassed plugin entrypoint fallback

**Symptom:** the valid Superpowers package was installed, but plugin inventory
reported `Plugin failed to load` and none of its skills appeared.

**Root cause:** plugin discovery probes optional package subpaths such as
`superpowers/server`, then falls back to the package root when they are absent.
`Bun.resolveSync` throws a coded `ResolveMessage` object for those misses, but it
is not an `Error`. The shared plugin resolver only recognizes coded `Error`
instances, so the first absent optional entrypoint escaped instead of allowing
the root fallback.

**Fix:** Bun's `resolveModule` boundary wraps non-Error resolver failures in
`Error`, preserving their `code` and original value as `cause`. The ordinary
missing-entrypoint handling can then continue to the valid root plugin export.
The change and its regression test live in
`patches/opencode/resolve-module.patch`; `ensureRepo()` applies that tracked
patch idempotently after checking out the configured OpenCode tag.

## 20. The SMB workspace could lose directory enumeration

**Symptom:** exact paths under `/data` remained readable, but `ls`, Python
`os.listdir`, Git untracked-file discovery, and Maven resource discovery all
returned no entries. Other CIFS mounts in the same VM still worked.

**Root cause:** Quicksand's pure-Python SMB share for the large workspace hit
`CIFS: server overflowed SMB3 credits`. A clean CIFS remount with `cache=none`
and `noserverino` had the same behavior, proving that this was not stale client
cache state.

**Fix:** mount the runtime workspace, init payload, and configured host
directories through Quicksand's boot-time virtio-9p transport. Startup now
compares host and guest entry counts instead of treating a successful but empty
`ls` as a healthy mount. A 9p probe verified complete enumeration and
bidirectional create/delete visibility.

## 21. The 2026-11-18..20 sandbox changes broke Windows hosts (first boot since 11-11)

The first full verification run after the networking/MCP/identity commits
found five independent Windows-host regressions; every one failed before or
during boot, so `start:sandbox` / `init:sandbox` produced no working VM at all.

**a. 9p mounts abort QEMU (no fsdev in the Windows wheel).** The launcher
passes `type="9p"` for `/data`, `/mnt/init`, and configured mounts. The
Windows QEMU wheel (quicksand-qemu 0.5.12) is built without virtfs: QEMU dies
at argument parsing with `-fsdev ...: fsdev support is disabled` (exit 1,
empty stderr/console, before any agent connection). 9p stays correct on
POSIX, where finding #20's fix relies on it.

**Fix (`quicksand/launcher/util.py`):** `mount_type()` returns `"9p"` on POSIX
and `"cifs"` on Windows; used by `disk.py`, `runtime.py`, and `sandbox.py`.
The #20 entry-count mount check stays as the enumeration tripwire (verified
96/96 entries through CIFS).

**b. `core.autocrlf` poisons the init script.** With `autocrlf=true` (the
Git-for-Windows default), `run-template/sandbox/init.sh` materializes with
CRLF endings; the guest's `bash -s` rejects `set -euo pipefail\r` (`pipefail:
invalid option name`). `install-firewall.sh` / `configure-execution.py`
inherit the same poison from the init mount.

**Fix:** `disk.py::_run_init_script` strips `\r\n` from the streamed script;
a new `.gitattributes` pins `run-template/** text eol=lf` so future checkouts
keep LF on disk.

**c. The nftables policy drops the Windows SMB relay.** Windows CIFS mounts
reach the host SMB server through the slirp gateway (`10.0.2.2:<port>`,
FINDINGS #5), but the default-drop output policy installed at init (de7f595)
has no rule for it: boot fails with `mount error(115)` on the second share.
Proven in-guest: `/dev/tcp/10.0.2.2/<port>` is BLOCKED with the table loaded
(dropped-packet counter increments) and REACHABLE after
`nft delete table inet opencode`.

**Fix:** the launcher pins the relay port (`SMB_RELAY_PORT = 42445`,
`patch_windows_smb()` monkeypatches `QuicksandSMBTCPServer.start` the same way
`patch_frozen_qemu` wraps the QEMU spawner) and passes
`SANDBOX_SMB_RELAY_PORT` to the init script; `install-firewall.sh` renders an
`ip daddr 10.0.2.2 tcp dport <port> counter accept` rule into the policy
(absent on POSIX, whose boot mounts are 9p). The same patch appends `noperm`
to `MountOptions.cifs_opts`: without SMB unix extensions every mounted file
maps to root:root 0755, so the execution user could not write `/data` at all
before this.

**d. `/.dockerenv` makes systemd treat the VM as a container.** The
quicksand-ubuntu wheel's base image carries a `/.dockerenv` artifact (dated
Nov 2, from its container-built origin). `systemd-detect-virt` therefore
reports `docker`, `ConditionVirtualization=!container` is unmet, and
`systemd-timesyncd` is skipped at every boot: `NTPSynchronized=no` forever
even though de7f595's config was installed. **Fix:** `init.sh` removes the
file before enabling timesyncd (verified: `systemd-detect-virt` now reports
`microsoft`, timesyncd active, NTP synchronized).

**e. `docker compose version` crashed on Python 3.12.** The podman-docker
shim delegates to Ubuntu's python `docker-compose` 1.29.2, which imports
`distutils` — removed in Python 3.12 (`ModuleNotFoundError`). **Fix:**
`init.sh` installs `python3-setuptools` (verified: version prints, exit 0).

**Bonus (gateway, not sandbox):** `run/opencode/init.sh` passed `$$` to
supergateway `--exitWithProcess`; on Windows hosts that is an MSYS-emulated
pid invisible to native Node ("process 1001 is not running"), so the gateway
aborted instantly. The script now translates `$$` through `ps -W`'s WINPID
column and falls back to `$$` on POSIX (`healthz: 200 ok` verified).

