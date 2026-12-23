// Everything the display runs: the plugin's own scripts (reads, send, answer, stop), the report, a terminal window.
import type { EngineInterface, RenderSurface } from 'claude-code'
import type { Row } from './state'
import type { Account, Settings } from './settings'
import { shellQuote } from './format'
import { STRIP_WINDOW_MS } from './feed'

export type Ran = { ok: boolean; stdout: string; problem: string | null }

function script($: EngineInterface, name: 'codex-job' | 'claude-job' | 'review-verify'): string {
  return `${$.plugin.root}/scripts/${name}`
}

/** The job's own command line tool: codex-job for Codex jobs, claude-job for Claude jobs. */
const toolOf = (row: Row) => (row.family === 'claude' ? 'claude-job' : 'codex-job')

/**
 * The environment every job script runs with: the job store of the source the jobs were read from (`Source.store`),
 * so what it acts on is what it shows. Null when it can't be told: the scripts then find it as they would anyway.
 */
const storeEnv = (store: string | null): Record<string, string> | undefined => (store ? { ARESX_JOBS_DIR: store } : undefined)

/** Runs a command and answers its output, or why it failed in one line; never rejects. */
export async function run(
  $: EngineInterface,
  argv: string[],
  options: { env?: Record<string, string>; timeoutMs: number },
): Promise<Ran> {
  try {
    const result = await $.process.run(argv, { env: options.env, timeoutMs: options.timeoutMs })
    if (result.exitCode === 0) return { ok: true, stdout: result.stdout, problem: null }
    const said = result.stderr.trim().split('\n').pop() || result.stdout.trim().split('\n').pop()
    return { ok: false, stdout: result.stdout, problem: said || `exit ${result.exitCode}` }
  } catch (error) {
    return { ok: false, stdout: '', problem: error instanceof Error ? error.message : String(error) }
  }
}

export function readOverview($: EngineInterface, store: string | null): Promise<Ran> {
  const within = String(STRIP_WINDOW_MS / 1000)
  return run($, [script($, 'codex-job'), 'overview', '--json', '--within', within], { env: storeEnv(store), timeoutMs: 30_000 })
}

/** One account's limits, from a short-lived Codex app-server under that account's home: no tokens used. */
export function readLimits($: EngineInterface, account: Account): Promise<Ran> {
  const env = account.home ? { CODEX_HOME: account.home } : undefined
  return run($, [script($, 'codex-job'), 'usage', '--json', '--limits-only'], { env, timeoutMs: 30_000 })
}

export function readLog($: EngineInterface, store: string | null, row: Row): Promise<Ran> {
  return run($, [script($, toolOf(row)), 'logs', row.name, '--tail', '60', '--json'], { env: storeEnv(store), timeoutMs: 15_000 })
}

/**
 * Steers the run the row shows; the script refuses when that run has ended since, so this never starts a new run.
 * (A message that reaches the run just as its turn ends still runs as one more turn of that run, as `send` does.)
 */
export function sendMessage($: EngineInterface, store: string | null, row: Row, text: string): Promise<Ran> {
  if (!row.run) return Promise.resolve({ ok: false, stdout: '', problem: 'the overview named no run to send to' })
  return run($, [script($, toolOf(row)), 'send', row.name, '--run', row.run, '--', text], { env: storeEnv(store), timeoutMs: 60_000 })
}

/**
 * Answers the row's question. Its number alone is not enough: another job that got the label since (or the store at
 * the same path) counts its questions from 1 again. With the run the row shows, the script refuses the answer there,
 * as it does once the question was answered, ran out of time or ended with its run, and says which.
 */
export function sendAnswer($: EngineInterface, store: string | null, row: Row, number: number, text: string): Promise<Ran> {
  if (!row.run) return Promise.resolve({ ok: false, stdout: '', problem: 'the overview named no run to answer' })
  const argv = [script($, toolOf(row)), 'answer', row.name, '--run', row.run, '--question', String(number), '--', text]
  return run($, argv, { env: storeEnv(store), timeoutMs: 60_000 })
}

/**
 * Stops the run the row shows; the script refuses when that run has ended or sealed its outcome since (a review:
 * when the record is another's or its process is gone).
 */
export function stopRow($: EngineInterface, store: string | null, row: Row): Promise<Ran> {
  if (row.kind === 'review') {
    return run($, [script($, 'review-verify'), '--stop', row.key.slice('review:'.length)], { env: storeEnv(store), timeoutMs: 30_000 })
  }
  if (!row.run) return Promise.resolve({ ok: false, stdout: '', problem: 'the overview named no run to stop' })
  return run($, [script($, toolOf(row)), 'stop', row.name, '--run', row.run], { env: storeEnv(store), timeoutMs: 60_000 })
}

export function openReport($: EngineInterface, row: Row): Promise<Ran> {
  return run($, ['/usr/bin/open', row.report ?? ''], { timeoutMs: 15_000 })
}

/** The line a shell runs to resume the job's conversation: `cd 'folder' && env HOME_VAR='...' codex resume ID`. */
export function resumeLine(row: Row): string | null {
  if (!row.resume) return null
  const { argv, cwd, env } = row.resume
  const vars = Object.entries(env).map(([k, v]) => `${k}=${shellQuote(v)}`)
  return ['cd', shellQuote(cwd), '&&', ...(vars.length ? ['env', ...vars] : []), ...argv.map(shellQuote)].join(' ')
}

// AppleScript takes the line as its argument, so nothing in it is read as AppleScript.
const TERMINAL = [
  'on run argv',
  'tell application "Terminal"',
  'activate',
  'do script (item 1 of argv)',
  'end tell',
  'end run',
]
const ITERM = [
  'on run argv',
  'tell application "iTerm"',
  'activate',
  'set made to (create window with default profile)',
  'tell current session of made to write text (item 1 of argv)',
  'end tell',
  'end run',
]

function osascript(lines: string[], argument: string): string[] {
  return ['/usr/bin/osascript', ...lines.flatMap(line => ['-e', line]), argument]
}

/**
 * Opens a finished job's conversation in a new terminal window, in the app the settings name. Warp takes no
 * command from outside, so it opens in the job's folder with the command on the clipboard; "copy the command"
 * only copies. Answers what to tell the person.
 */
export async function openIn($: EngineInterface, row: Row, settings: Settings, surface: RenderSurface): Promise<string> {
  const line = resumeLine(row)
  const app = row.family === 'claude' ? 'Claude' : 'Codex'
  if (!line || !row.resume) return `${row.name} has no conversation to open.`
  const copy = async () => (await $.ui.copy({ text: line, surface })).isCopied
  switch (settings.terminal) {
    case 'Terminal':
    case 'iTerm': {
      const ran = await run($, osascript(settings.terminal === 'Terminal' ? TERMINAL : ITERM, line), { timeoutMs: 30_000 })
      if (ran.ok) return `Opened ${row.name} in ${app} in a new ${settings.terminal} window.`
      const copied = await copy()
      return `${settings.terminal} did not open (${ran.problem}).${copied ? ' The command is on your clipboard.' : ` Run: ${line}`}`
    }
    case 'Warp': {
      const ran = await run($, ['/usr/bin/open', '-a', 'Warp', row.resume.cwd], { timeoutMs: 30_000 })
      const copied = await copy()
      const paste = copied ? 'paste the command from your clipboard' : `run: ${line}`
      return ran.ok ? `Warp opened in the job's folder: ${paste}.` : `Warp did not open (${ran.problem}): ${paste}.`
    }
    default:
      return (await copy()) ? `The command to open ${row.name} in ${app} is on your clipboard.` : `Run: ${line}`
  }
}
