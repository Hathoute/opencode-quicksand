# Flavor-zip release implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** CI produces, per os-arch, two self-contained flavor zips (`sandbox-ubuntu.zip`, `sandbox-ubuntu-desktop.zip`) each holding `bin/{embed,sandbox}.exe`, `config.jsonc`, and `run/`.

**Architecture:** `build/build-sandbox-exe.ts` gains a flavor argument that selects which image wheel is warmed, collected, and gate-checked; flavor builds stage `bin/ + config.jsonc + run/` and zip it. `release.yml` drops the standalone embed job, builds the embedder on each native runner, and uploads one artifact per os-arch containing both flavor zips.

**Tech Stack:** Bun (+ Bun.build compile, fs cpSync), PyInstaller onedir via `uv run`, `python -m zipfile` (preserves exec bits), GitHub Actions matrix.

**Spec:** `docs/superpowers/specs/2026-11-22-flavor-zip-release-design.md`

## Global Constraints

- No test suite/linter configured (AGENTS.md): every verification is a manual command with expected output.
- Flavor → dist name / module / provider: `ubuntu` → `quicksand-ubuntu` / `quicksand_ubuntu` / `"ubuntu"`; `ubuntu-desktop` → `quicksand-ubuntu-desktop` / `quicksand_ubuntu_desktop` / `"ubuntu-desktop"`.
- Default no-arg build stays byte-for-byte today's behavior (combined bundle, `sandbox-<os-arch>.zip`).
- Bundled `run/` comes from `run-template/` only — never the local `run/` (credentials).
- `python -m zipfile -c <zip> <dir>` puts `<dir>` as the zip root and preserves executable bits.
- `bun run build:embed` (no env) builds the host target to `build/dist/embed-<os-arch>[.exe]` — same slug as `platformSlug()`.

## Review Focus

- Desktop fat wheel missing on a runner → build must fail loudly at the size gate, never ship a slim exe. (Pinned by Task 1 Step 4's gate assertions.)
- Zip exec bits lost on POSIX extraction → `python -m zipfile` preserves st_mode. (Pinned by Task 2 Step 5's extracted-file stat check.)
- `config.jsonc` boots the wrong provider for its zip → parse-and-assert the `sandbox.image` value per flavor. (Task 2 Step 4.)
- Credentials leaking into the artifact → staging asserts the template `.env` (empty token) and no `apiKey` in the bundled `opencode.jsonc`. (Task 2 Step 6.)
- Release attachments colliding across OSes → release job renames to `sandbox-<flavor>-<os-arch>.zip` after per-artifact download. (Task 3 Step 5.)

---

### Task 1: Flavor parameter in `build/build-sandbox-exe.ts`

**Files:**
- Modify: `build/build-sandbox-exe.ts`

**Interfaces:**
- Produces: `SANDBOX_FLAVOR` flavor resolution — `process.argv[2] ?? "all"`, allowed `ubuntu | ubuntu-desktop | all`; mapping tables `IMAGE_DIST` (`quicksand-ubuntu` / `quicksand-ubuntu-desktop`), `IMAGE_MODULE` (`quicksand_ubuntu` / `quicksand_ubuntu_desktop`), `IMAGE_PROVIDER` (`"ubuntu"` / `"ubuntu-desktop"`). Flavor `all` uses both image packages (current behavior) and no staging.

- [ ] **Step 1: Parse flavor and map packages**

  Top of script after `ensureUv()`: parse `argv[2]` into `flavor`, throw on unknown value. Define the three mapping tables above plus `imagePackages` = `[IMAGE_DIST[flavor]]` for flavors, both for `all`.

- [ ] **Step 2: Flavor-aware probe, warm-up, and gate**

  - PROBE python snippet: take the module to inspect as an argument (`sys.argv[1]`) instead of hardcoding `quicksand_ubuntu`; call with `IMAGE_MODULE[flavor === "all" ? "ubuntu" : flavor]`.
  - Warm-up loop: always `quicksand-qemu` and `quicksand-smb`; plus each entry of `imagePackages` (for `all` that is both image packages — unchanged).
  - Size gate: measure the same module dir that was probed, keep the `>= 100 MB` throw.

- [ ] **Step 3: Flavor-aware PyInstaller collect lists**

  Build the `--collect-all` / `--copy-metadata` lists: always `quicksand quicksand_core quicksand_qemu quicksand_smb` (+ metadata `quick-sandbox quicksand-core quicksand-qemu quicksand-smb`), plus `IMAGE_MODULE[f]` / `IMAGE_DIST[f]` for each `f` in `imagePackages`' flavor entries.

- [ ] **Step 4: Verify (manual)**

  Run: `bun run build:sandbox ubuntu` → log warms `quicksand-qemu`, `quicksand-smb`, `quicksand-ubuntu` (NOT `-desktop`), gate prints ~299.7 MB, PyInstaller completes.
  Run: `bun run build:sandbox ubuntu-desktop` → same but warms/collects `quicksand-ubuntu-desktop`; onedir's `_internal/quicksand_ubuntu_desktop/images/overlays/0.qcow2` exists and `_internal/quicksand_ubuntu` is absent.
  Run: `bun run build:sandbox` (no arg) → today's combined output, `sandbox-windows-x64.zip`, warns nothing new.

### Task 2: Flavor staging — `bin/`, `config.jsonc`, `run/`, zip

**Files:**
- Modify: `build/build-sandbox-exe.ts`

**Interfaces:**
- Consumes: Task 1 flavor tables; `dist/embed-<platformSlug()><exeSuffix>` (prebuilt by CI; locally by `bun run build:embed`).
- Produces: `build/dist/sandbox-<flavor>.zip` whose root folder `sandbox-<flavor>/` contains `bin/embed<exeSuffix>`, `bin/sandbox<exeSuffix>`, `bin/_internal/`, `config.jsonc`, `run/**`.

- [ ] **Step 1: Stage the tree**

  After COLLECT, for flavor builds (`flavor !== "all"`): remove stale `dist/sandbox-<flavor>`; create `dist/sandbox-<flavor>/bin/`; move PyInstaller's `dist/sandbox/*` (exe + `_internal/`) into that `bin/`; copy `dist/embed-<platformSlug()><exeSuffix>` to `bin/embed<exeSuffix>`; copy `run-template/**` (recursive, includes dotfiles) to `dist/sandbox-<flavor>/run/`.

- [ ] **Step 2: Generate `config.jsonc`**

  Read repo `config.jsonc` with `Bun.JSONC.parse`, set `sandbox.image = IMAGE_PROVIDER[flavor]`, write `JSON.stringify(config, null, 2) + "\n"` to the stage root. (Comment loss accepted — spec notes it.)

- [ ] **Step 3: Zip**

  `uv run --no-sync --project <PROJECT_ROOT> python -m zipfile -c dist/sandbox-<flavor>.zip dist/sandbox-<flavor>` (same invocation shape as today; the stage dir becomes the zip root).

- [ ] **Step 4: Verify zip contents (manual)**

  Run: `python -m zipfile -l build/dist/sandbox-ubuntu.zip | Select-String 'config.jsonc|bin/embed.exe|bin/sandbox.exe|run/config/opencode.jsonc|run/sandbox/init.sh'` → all present, all under `sandbox-ubuntu/`.
  Parse the bundled config: `Bun.JSONC.parse` of the extracted `config.jsonc` has `sandbox.image === "ubuntu"`; the desktop zip's is `"ubuntu-desktop"`.

- [ ] **Step 5: Verify exec bits + smoke (manual)**

  Extract `sandbox-ubuntu.zip` to a temp dir; `bin/sandbox.exe --help` → usage, exit 0; `bin/embed.exe --config <abs repo config>` → `sandbox SSH port file not found…`, exit 1 (JS executes; no silent no-op).
  On POSIX this plan relies on `python -m zipfile` st_mode preservation — spot-check via `python -m zipfile -l` (no CI linux runner needed for the local Windows verification).

- [ ] **Step 6: Verify no credentials (manual)**

  Extracted `run/opencode/.env` equals `run-template/opencode/.env` (empty token); extracted `run/config/opencode.jsonc` contains no `apiKey`.

- [ ] **Step 7: Commit**

  ```bash
  git add build/build-sandbox-exe.ts docs/superpowers/specs/2026-11-22-flavor-zip-release-design.md docs/superpowers/plans/2026-11-22-flavor-zip-release.md
  git commit -m "feat(build): produce per-flavor sandbox release zips"
  ```

### Task 3: Rework `.github/workflows/release.yml`

**Files:**
- Modify: `.github/workflows/release.yml`

**Interfaces:**
- Consumes: Task 2 outputs — `build/dist/sandbox-<flavor>.zip` for both flavors, produced after `bun run build:embed`.

- [ ] **Step 1: Drop the `embed` job and its release references**

  Remove the `embed` job, `embed-checksums.txt` handling, and `needs: [embed]` → `needs: [sandbox]`.

- [ ] **Step 2: Sandbox job steps**

  Keep the 4-OS matrix and bun/uv setup; steps become: `bun run build:embed` (host target), `bun run build:sandbox ubuntu`, `bun run build:sandbox ubuntu-desktop`. Checksum step: `sha256sum`/`shasum -a 256` each zip to `sandbox-<flavor>.sha256` next to it (bash shell everywhere).

- [ ] **Step 3: Artifact per os-arch**

  `actions/upload-artifact@v4` with `name: sandbox-${{ matrix.slug }}` and path: both zips + both checksum files; `if-no-files-found: error`.

- [ ] **Step 4: Release consolidation**

  `actions/download-artifact@v4` with `pattern: sandbox-*`, `merge-multiple: false`, `path: dist` (each artifact lands in `dist/sandbox-<slug>/`); bash loop flattens, renaming each `dist/sandbox-<slug>/sandbox-<flavor>.zip` → `dist/sandbox-<flavor>-<slug>.zip`; drop the shipped per-zip checksums, regenerate one `checksums.txt` over the renamed zips, `sha256sum -c` it.

- [ ] **Step 5: Release notes**

  Update the `gh release create` notes: zips are per image flavor, extract, `bin/sandbox.exe --config config.jsonc` (run once with `--init`), cwd is mounted at `/data`, `bin/embed.exe --server` usage, SSH from 52222.

- [ ] **Step 6: Validate (manual)**

  `actionlint` if available, else `yaml` parse + careful read; then optionally `gh workflow run release --ref <branch>` (workflow_dispatch) and confirm the run's artifacts each contain exactly two zips. Requires authed `gh` — ask before triggering.

- [ ] **Step 7: Commit**

  ```bash
  git add .github/workflows/release.yml
  git commit -m "feat(ci): build per-flavor sandbox zips with bundled embedder"
  ```

### Task 4: Docs

**Files:**
- Modify: `TESTING.md` (section 5), `USAGE.md` (artifact references)

**Interfaces:**
- Consumes: final artifact shape from Tasks 2–3.

- [ ] **Step 1: Update TESTING.md §5** — artifact list: per-os-arch artifacts with two flavor zips; zip layout (`bin/`, `config.jsonc`, `run/`); local `build:sandbox <flavor>` / default combined behavior.

- [ ] **Step 2: Update USAGE.md** wherever `embed-*` / `sandbox-*` downloads are described.

- [ ] **Step 3: Commit**

  ```bash
  git add TESTING.md USAGE.md
  git commit -m "docs: describe per-flavor sandbox release zips"
  ```
