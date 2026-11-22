/** Guards a staged flavor distribution before it is zipped (run by
 * build-sandbox-exe.ts; CLI-callable for manual verification):
 * the bundled config must preset the flavor's provider, must carry no
 * credentials, and run/ must be byte-identical to run-template/ (the local
 * run/ tree with real API keys is never packaged). */

import { existsSync, readdirSync, readFileSync, statSync } from "node:fs"
import path from "path"
import { PROJECT_ROOT } from "./common"

const TEXT_SUFFIXES = [".jsonc", ".json", ".sh", ".env", ".py", ".nft", ".txt"]
const CREDENTIAL_MARKERS = [/apiKey/i, /api[_-]key\s*[:=]/i, /PERSONAL_ACCESS_TOKEN=.+/]

function assertNoCredentials(dir: string, label: string): void {
  for (const entry of readdirSync(dir, { recursive: true })) {
    const file = path.join(dir, entry.toString())
    if (!statSync(file).isFile() || !TEXT_SUFFIXES.includes(path.extname(file))) continue
    const text = readFileSync(file, "utf8")
    for (const marker of CREDENTIAL_MARKERS) {
      if (marker.test(text))
        throw new Error(`credential marker ${marker} found in staged ${label}: ${file}`)
    }
  }
}

export function checkFlavorStage(stage: string, provider: string): void {
  const configPath = path.join(stage, "config.jsonc")
  if (!existsSync(configPath)) throw new Error(`staged config.jsonc missing: ${configPath}`)
  const bundled = Bun.JSONC.parse(readFileSync(configPath, "utf8"))
  const image = bundled?.sandbox?.image
  if (image !== provider)
    throw new Error(`staged config.jsonc must preset sandbox.image to "${provider}", got "${image}"`)

  assertNoCredentials(stage, "config.jsonc/run tree")

  const templateEnv = path.join(PROJECT_ROOT, "run-template", "opencode", ".env")
  const stagedEnv = path.join(stage, "run", "opencode", ".env")
  if (!existsSync(stagedEnv)) throw new Error(`staged run/opencode/.env missing`)
  if (!readFileSync(templateEnv).equals(readFileSync(stagedEnv)))
    throw new Error("staged run/opencode/.env differs from run-template — credentials would ship")

  const templateDir = path.join(PROJECT_ROOT, "run-template")
  for (const entry of readdirSync(path.join(stage, "run"), { recursive: true })) {
    const staged = path.join(stage, "run", entry.toString())
    if (!statSync(staged).isFile()) continue
    const template = path.join(templateDir, entry.toString())
    if (!existsSync(template))
      throw new Error(`staged run/ file has no run-template counterpart: ${entry}`)
    if (!readFileSync(template).equals(readFileSync(staged)))
      throw new Error(`staged run/ file differs from run-template: ${entry}`)
  }
}

if (import.meta.main) {
  const [stage, provider] = process.argv.slice(2)
  if (!stage || !provider) throw new Error("usage: bun build/check-flavor-stage.ts <stage-dir> <provider>")
  checkFlavorStage(stage, provider)
  console.log(`stage OK: ${stage} (provider ${provider}, no credentials)`)
}
