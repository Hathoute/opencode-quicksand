/** Builds the sandbox VM launcher as a standalone directory + zip
 * (build/dist/sandbox-<os>-<arch>/: interpreter + deps + Ubuntu image + QEMU
 * binaries, via PyInstaller in the uv-managed build environment
 * (pyproject.toml `build` dependency-group). --onedir rather than --onefile:
 * a onefile exe executes bundled QEMU binaries out of %TEMP%, which policy
 * blocks on many Windows machines (WinError 1260). */

import { cpSync, existsSync, mkdirSync, renameSync, rmSync } from "node:fs"
import path from "path"
import { $ } from "bun"
import { DIST_DIR, PROJECT_ROOT, SANDBOX_DIR, ensureUv, exeSuffix, platformSlug } from "./common"
import { CONFIG_FILE } from "./config"
import { checkFlavorStage } from "./check-flavor-stage"

ensureUv()

// ---- flavor selection: which image wheel the bundle carries ----
// `all` keeps the combined local-dev build; release CI passes a flavor.

const FLAVORS = ["ubuntu", "ubuntu-desktop"] as const
type Flavor = (typeof FLAVORS)[number]
const IMAGE_DIST = { ubuntu: "quicksand-ubuntu", "ubuntu-desktop": "quicksand-ubuntu-desktop" } as const
const IMAGE_MODULE = { ubuntu: "quicksand_ubuntu", "ubuntu-desktop": "quicksand_ubuntu_desktop" } as const
const IMAGE_PROVIDER = { ubuntu: "ubuntu", "ubuntu-desktop": "ubuntu-desktop" } as const

const requestedFlavor = process.argv[2] ?? "all"
if (requestedFlavor !== "all" && !(FLAVORS as readonly string[]).includes(requestedFlavor))
  throw new Error(`unknown sandbox flavor "${requestedFlavor}" (allowed: all, ${FLAVORS.join(", ")})`)
const flavor = requestedFlavor as Flavor
const flavorEntries: ReadonlyArray<Flavor> = flavor === "all" ? [...FLAVORS] : [flavor]
const imageDistNames = flavorEntries.map((f) => IMAGE_DIST[f])
const alwaysWarm = ["quicksand-qemu", "quicksand-smb"]
const warmNames = [...alwaysWarm, ...imageDistNames]
const alwaysCollect = ["quicksand", "quicksand_core", "quicksand_qemu", "quicksand_smb"]
const alwaysMetadata = ["quick-sandbox", "quicksand-core", "quicksand-qemu", "quicksand-smb"]
const collectArgs = [...alwaysCollect, ...flavorEntries.map((f) => IMAGE_MODULE[f])].flatMap((m) => [
  "--collect-all",
  m,
])
const metadataArgs = [...alwaysMetadata, ...imageDistNames].flatMap((m) => ["--copy-metadata", m])
console.log(`sandbox flavor: ${flavor} (image wheels: ${imageDistNames.join(", ") || "none"})`)

// Runtime deps + the pyinstaller build group, exactly as locked.
await $`uv sync --frozen --group build`.cwd(PROJECT_ROOT)

// PyPI caps wheels at 100 MB, so quicksand publishes pure-Python stubs there
// and the fat wheels (Ubuntu qcow2/kernel/initrd, QEMU binaries) on its own
// simple index. A fresh build environment only has the stubs — without
// warming, the exe would collect no image/QEMU data (release v0.0.3 shipped
// 30-60 MB exes that cannot boot). quicksand's own runtime auto-install would
// fix this from source, but it shells out [sys.executable, -m, pip, ...],
// which in a frozen exe re-runs sandbox.exe itself. Warm HERE instead:
// force-reinstall every installed contrib package against the quicksand
// index so the fat wheels are on disk when PyInstaller collects.
const PROBE = `
from importlib.metadata import version
from quicksand_core._index import QUICKSAND_INDEX_URL
import pathlib
print(QUICKSAND_INDEX_URL)
print(pathlib.Path(__import__("${flavor === "all" ? "quicksand_ubuntu" : IMAGE_MODULE[flavor]}").__file__).parent)
for name in ("quicksand-ubuntu", "quicksand-qemu", "quicksand-smb", "quicksand-ubuntu-desktop"):
    try:
        print(name, version(name))
    except Exception:
        pass
`
const probe = Bun.spawnSync([
  "uv",
  "run",
  "--no-sync",
  "--project",
  PROJECT_ROOT,
  "python",
  "-c",
  PROBE,
])
// python's print emits \r\n on Windows — strip both, or pip receives
// requirements like "quicksand-ubuntu==0.10.2\r" and finds no versions.
const lines = probe.stdout
  .toString()
  .split(/\r?\n/)
  .map((line) => line.trim())
  .filter((line) => line !== "")
if (probe.exitCode !== 0 || lines.length < 2) {
  console.error(probe.stderr.toString())
  throw new Error("could not probe the quicksand index/versions in the build environment")
}
const indexUrl = lines[0]
const packageDir = lines[1]
const packages = lines.slice(2).map((line) => line.split(" ")).filter((fields) => fields.length === 2)

for (const [name, ver] of packages) {
  if (!warmNames.includes(name)) continue
  console.log(`warming ${name}==${ver} from the quicksand index ...`)
  const pip = Bun.spawnSync([
    "uv",
    "run",
    "--no-sync",
    "--project",
    PROJECT_ROOT,
    "python",
    "-m",
    "pip",
    "install",
    "--force-reinstall",
    "--no-deps",
    "--index-url",
    indexUrl,
    `${name}==${ver}`,
  ])
  if (pip.exitCode !== 0) {
    console.error(
      `warning: ${name} fat wheel missing for this platform (pip exit ${pip.exitCode}) — ` +
        "the exe stays slim for it:\n" +
        (pip.stderr.toString() || pip.stdout.toString()).split("\n").slice(-5).join("\n"),
    )
  }
}

// Verify the essential image data actually landed: the stub is ~4 KB, the
// fat wheel carries a ~250 MB qcow2. Without this check a warmed-nothing
// build would silently ship a bootloader-only exe.
const sizeProbe = Bun.spawnSync([
  "uv",
  "run",
  "--no-sync",
  "--project",
  PROJECT_ROOT,
  "python",
  "-c",
  `import pathlib; print(sum(f.stat().st_size for f in pathlib.Path(r"${packageDir.replace(/\\/g, "\\\\")}").rglob("*") if f.is_file()))`,
])
const imageBytes = Number(sizeProbe.stdout.toString().trim())
if (!Number.isFinite(imageBytes) || imageBytes < 100 * 1024 * 1024)
  throw new Error(
    `the flavor's image package still holds only ${imageBytes} bytes after warming — ` +
      "refusing to build an exe without the VM image (see the pip warnings above)",
  )
console.log(`warmed image data: ${(imageBytes / 1024 / 1024).toFixed(1)} MB on disk`)

await $`uv run --no-sync --project ${PROJECT_ROOT} pyinstaller --noconfirm --onedir --name sandbox --distpath ${DIST_DIR} --workpath ${path.join(DIST_DIR, "pyinstaller-work")} --specpath ${SANDBOX_DIR} ${collectArgs} ${metadataArgs} ${path.join(SANDBOX_DIR, "sandbox.py")}`

// --onedir over --onefile: a onefile exe extracts itself (and every bundled
// QEMU binary/DLL) into %TEMP% before executing them, which corporate policy
// blocks with WinError 1260 (ERROR_ACCESS_DISABLED_BY_POLICY). A onedir build
// keeps everything in a real directory and runs it in place — nothing is ever
// executed from temp. PyInstaller appends .exe only on Windows; release
// artifacts carry a platform suffix so every target can live together.
const builtDir = path.join(DIST_DIR, "sandbox")

if (flavor === "all") {
  // Combined local-dev bundle: onedir + zip, named by platform (unchanged).
  const finalDir = path.join(DIST_DIR, `sandbox-${platformSlug()}`)
  rmSync(finalDir, { recursive: true, force: true })
  renameSync(builtDir, finalDir)

  const zip = path.join(DIST_DIR, `sandbox-${platformSlug()}.zip`)
  rmSync(zip, { force: true })
  await $`uv run --no-sync --project ${PROJECT_ROOT} python -m zipfile -c ${zip} ${finalDir}`
  console.log(`built: ${finalDir}`)
  console.log(`zipped: ${zip}`)
} else {
  // Flavor distribution (docs/superpowers/specs/2026-11-22-flavor-zip-release-design.md):
  // bin/{embed,sandbox}.exe, config.jsonc preset to the flavor's provider,
  // and the run-template configuration tree. Consumes a prebuilt embed exe.
  const stage = path.join(DIST_DIR, `sandbox-${flavor}`)
  rmSync(stage, { recursive: true, force: true })
  mkdirSync(stage, { recursive: true })
  const bin = path.join(stage, "bin")
  renameSync(builtDir, bin)

  const embedSource = path.join(DIST_DIR, `embed-${platformSlug()}${exeSuffix}`)
  if (!existsSync(embedSource)) throw new Error(`missing ${embedSource}; run bun run build:embed first`)
  cpSync(embedSource, path.join(bin, `embed${exeSuffix}`))

  cpSync(path.join(PROJECT_ROOT, "run-template"), path.join(stage, "run"), { recursive: true })

  const bundled = Bun.JSONC.parse(await Bun.file(CONFIG_FILE).text())
  bundled.sandbox.image = IMAGE_PROVIDER[flavor]
  await Bun.write(path.join(stage, "config.jsonc"), `${JSON.stringify(bundled, null, 2)}\n`)

  checkFlavorStage(stage, IMAGE_PROVIDER[flavor])

  const zip = path.join(DIST_DIR, `sandbox-${flavor}.zip`)
  rmSync(zip, { force: true })
  await $`uv run --no-sync --project ${PROJECT_ROOT} python -m zipfile -c ${zip} ${stage}`
  console.log(`built: ${stage}`)
  console.log(`zipped: ${zip}`)
}
