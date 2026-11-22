# Flavor-zip release design (sandbox-ubuntu / sandbox-ubuntu-desktop)

Date: 2026-11-22
Status: approved pending corrections below
Size: small change (one build script, one workflow, docs)

## Intent

Per os-arch (windows-x64, linux-x64, linux-arm64, macos-arm64), CI produces two
self-contained zips — `sandbox-ubuntu.zip` and `sandbox-ubuntu-desktop.zip` —
each holding everything needed to run that image flavor standalone.

## Zip layout (corrected per review)

The zip's root folder is `sandbox-<flavor>/`:

```
sandbox-<flavor>/
├── bin/
│   ├── embed.exe          # bun-compiled embedder, host platform
│   ├── sandbox.exe        # PyInstaller launcher
│   └── _internal/         # onedir payload: interpreter, deps,
│                          # quicksand_qemu wheels, ONLY the flavor's
│                          # image wheel (quicksand_ubuntu or
│                          # quicksand_ubuntu_desktop)
├── config.jsonc           # repo config, sandbox.image preset to the
│                          # flavor's provider ("ubuntu" /
│                          # "ubuntu-desktop")
└── run/                   # verbatim run-template/ tree (LF endings;
                           # no credentials — the API-key config stays local)
    ├── config/opencode.jsonc
    ├── opencode/{.env, init.sh, mcp-gateway.json}
    └── sandbox/{init.sh, init/*}
```

`config.jsonc` at the zip root mirrors the repo layout: its `./run/...`
relative paths resolve, and both exes accept `--config config.jsonc` from the
start directory per the documented convention.

## Approaches considered

1. **Per-flavor zips built by a flavor-parameterized sandbox script** (chosen):
   each user downloads only the flavor matching their `sandbox.image`; the
   release stays organized by os-arch.
2. Separate `embed` job whose artifacts are downloaded into sandbox jobs
   (rejected: couples the matrix jobs and serializes them behind the embed
   job, saving only ~2 min of bun setup per runner).
3. Status-quo single combined bundle per OS (rejected by request; it ships
   both image wheels to everyone — ~454 MB onedir locally).

## Build script (`build/build-sandbox-exe.ts`)

- Flavor argument: `ubuntu` | `ubuntu-desktop` | default `all`.
  `all` keeps today's combined build + `sandbox-<os-arch>.zip` output name
  (local dev flow unchanged).
- Flavor drives: pip warm-up, `--collect-all`, and `copy-metadata` of only the
  flavor's image package (`quicksand_ubuntu` / `quicksand_ubuntu_desktop`);
  `quicksand_qemu` + `quicksand_smb` always.
- The ≥100 MB size gate measures the **chosen** flavor's package directory, so
  a missing fat wheel fails that runner's job loudly instead of silently
  shipping a slim, unbootable exe (the release v0.0.3 bug).
- Staging expects `dist/embed-<os-arch>.exe` to already exist (CI runs
  `bun run build:embed` first; the script itself does not build the embedder).
- Zip creation keeps `python -m zipfile -c`, which preserves executable bits
  from st_mode (needed for the POSIX binaries).

## Workflow (`.github/workflows/release.yml`)

- The separate `embed` job is removed; `embed-*` artifacts disappear.
- The sandbox matrix keeps 4 native runners. Each runner: checkout, bun, uv
  (cached), `bun run build:embed` once, then `bun run build:sandbox <flavor>`
  for both flavors.
- Each runner uploads ONE artifact named `sandbox-<os-arch>` containing its
  two flavor zips plus their `.sha256` checksums ("two zips, by os-arch").
- On tag pushes, the release job renames attachments to
  `sandbox-<flavor>-<os-arch>.zip` during consolidation so the flat release
  file list cannot collide between OSes (my call: artifact names keep the bare
  flavor names; only release attachments get the suffix).
- Consolidated checksums + draft release mechanics unchanged; release notes
  updated (no more `embed-*` downloads; describes bin/config/run layout).

## Docs

TESTING.md §5 and USAGE.md updated for the new artifact shape; release-notes
text in the workflow updated to match.

## Non-goals

- Cross-compiling the sandbox (PyInstaller remains native per OS).
- Changing the local default build (`bun run build:sandbox` = combined).
- Shipping credentials: the bundled `run/` comes from `run-template/`; local
  `run/config/opencode.jsonc` (API key) is never packaged.

## Left to the builder

- Exact staging mechanics and checksum file naming inside the artifact.
- Release-notes wording.
