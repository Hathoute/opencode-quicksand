import { Effect, Layer } from "effect"
import { existsSync, mkdirSync } from "node:fs"
import path from "path"
import { EmbeddedHost } from "../packages/sdk/src/internal/host"
import { Environment } from "../packages/core/src/environment/index"
import { RipgrepBinary } from "../packages/core/src/ripgrep/binary"
import { sshEnvironmentDriver } from "./driver"
import type { PathMap, SshTarget } from "./driver"
import { loadRuntimeConfig } from "./runtime-config"
import { pinHostKey } from "./ssh"

const configArgument = process.argv.indexOf("--config")
if (configArgument !== -1 && process.argv[configArgument + 1] === undefined)
  throw new Error("--config requires a file path")
const runtime = await loadRuntimeConfig(
  configArgument === -1 ? path.resolve("config.jsonc") : process.argv[configArgument + 1],
)
const workspaceArgument = process.argv.indexOf("--workspace")
if (workspaceArgument !== -1 && process.argv[workspaceArgument + 1] === undefined)
  throw new Error("--workspace requires a directory path")
const hostDataDir = path.resolve(workspaceArgument === -1 ? process.cwd() : process.argv[workspaceArgument + 1])
const port = runtime.opencode.port

// Load the complete config (including provider/model settings) from an
// explicit directory. Resolving here also makes relative paths work for the
// standalone executable; build/start-embed.ts resolves them before changing
// the child process cwd.
const configDir = runtime.opencode.configDir
const configFile = path.join(configDir, "opencode.jsonc")
if (!existsSync(configFile)) throw new Error(`opencode config not found: ${configFile}`)

// EmbeddedHost defaults to an isolated in-memory database. Keep sessions,
// credentials, and other server state in a persistent SQLite database instead.
const cacheDir = runtime.opencode.cacheDir
mkdirSync(cacheDir, { recursive: true })
const databaseFile = path.join(cacheDir, "opencode.db")
const sshPortFile = path.join(runtime.sandbox.cacheDir, "ssh-port")
const sshUserFile = path.join(runtime.sandbox.cacheDir, "ssh-user")
if (!existsSync(sshPortFile))
  throw new Error(`sandbox SSH port file not found: ${sshPortFile}; start the sandbox first`)
if (!existsSync(sshUserFile))
  throw new Error(`sandbox SSH user file not found: ${sshUserFile}; start the sandbox first`)
const sshPort = Number((await Bun.file(sshPortFile).text()).trim())
if (!Number.isInteger(sshPort) || sshPort < 1 || sshPort > 65_535)
  throw new Error(`invalid sandbox SSH port in ${sshPortFile}`)
const sshUser = (await Bun.file(sshUserFile).text()).trim()
if (!/^[a-z_][a-z0-9_-]{0,31}$/.test(sshUser)) throw new Error(`invalid sandbox SSH user in ${sshUserFile}`)

// Quicksand allocates an internal SSH forward and publishes its host port.
const sshTarget: SshTarget = {
  host: process.env.SSH_HOST ?? "localhost",
  port: sshPort,
  user: sshUser,
  keyFile: process.env.SSH_KEY ?? "",
}

// The launcher's original working directory is both mounted at /data and used
// as the session workspace, so tools operate on the directory being launched.

// Pin the sandbox's host key for this boot (see ssh.ts): silent verified
// driver invocations instead of an accept-and-discard warning per tool call.
pinHostKey(sshTarget)

const pathMap: PathMap = { host: hostDataDir, guest: "/data" }
const environment = sshEnvironmentDriver(sshTarget, pathMap, runtime.sandbox.env)

const program = Effect.gen(function* () {
  const host = yield* Effect.acquireRelease(
    EmbeddedHost.create(
      {
        config: { directory: configDir },
        database: { path: databaseFile },
      },
      {
        overrides: [
          Environment.node.replace(
            Layer.succeed(
              Environment.Service,
              Environment.Service.of({ files: Environment.makeFiles(environment), spawner: environment.spawner }),
            ),
          ),
          RipgrepBinary.node.replace(
            Layer.succeed(RipgrepBinary.Service, RipgrepBinary.Service.of({ filepath: Effect.succeed("rg") })),
          ),
        ],
      },
    ),
    (host) => Effect.promise(host.close),
  )

  // Earlier builds persisted sessions with a workspace placement. The direct
  // Environment override no longer needs one; migrate those records once so
  // directory-addressed shell output routes share the session's Location.
  const listed = yield* host.sessions.list({ limit: 200 })
  const legacy = listed.data.filter((session) => session.location.workspaceID !== undefined)
  yield* Effect.forEach(
    legacy,
    (session) =>
      host.sessions
        .move({ sessionID: session.id, directory: session.location.directory })
        .pipe(
          Effect.catch((error) =>
            Effect.sync(() => console.error(`failed to remove workspace placement from ${session.id}:`, error)),
          ),
        ),
    { concurrency: 1, discard: true },
  )
  if (legacy.length > 0) console.log(`migrated ${legacy.length} persisted session(s) to direct SSH environments`)

  const fetch = (request: Request) => {
    const url = new URL(request.url)
    // The CLI closes its SSE subscription after every non-interactive run.
    // Bun reports that normal socket close by aborting the inbound Request with
    // "The connection was closed". Passing the signal into OwnedFetch makes it
    // error the response stream, which Bun treats as an unhandled rejection and
    // terminates the embedder. Give only the SSE route a transport-independent
    // signal; cancellation of the returned response body still propagates to
    // EmbeddedHost and releases the subscription.
    return host.fetch(
      url.pathname === "/api/event" ? new Request(request, { signal: new AbortController().signal }) : request,
    )
  }

  const server = Bun.serve({
    port,
    // Model steps can sit >10s before their first streamed byte; Bun's default
    // idleTimeout kills such requests and the client sees ECONNRESET. (max 255)
    idleTimeout: 255,
    fetch,
  })
  console.log(`opencode embedder listening on http://localhost:${server.port}`)
  console.log(`ssh target: ${sshTarget.user}@${sshTarget.host}:${sshTarget.port} (key: ${sshTarget.keyFile || "none"})`)
  console.log(`database: ${databaseFile}`)
  console.log(`routing every location through the SSH sandbox at ${hostDataDir}`)

  // Park the fiber so the scope never closes and the host stays alive.
  yield* Effect.never
})

Effect.runPromise(Effect.scoped(program)).catch((cause) => {
  console.error(cause)
  process.exit(1)
})
