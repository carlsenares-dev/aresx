// The display's settings, read from the plugin's userConfig options (plugin.json), with their defaults.
//
// /config shows one aresx row (`display`); the menu /aresx settings opens changes the rest (panel.tsx). Settings
// whose kind changed got new keys (`job_details`, `usage_warning`, `five_hour`, `line_color`) whose default,
// "as set before", reads the old key (`show_time`/`show_tokens`/`show_stage`, `warn_at`, `five_hour_from`, `color`)
// as it always was, so a value saved before keeps working; old keys at their defaults give the new keys' first
// choices. Old keys keep their kinds: a value stored under a key whose kind changed can keep the plugin from loading.
import type { ConfigValue, PluginOptions } from 'claude-code'

export const PLACES = ['status line', 'beside the prompt', 'off'] as const
export const STRIP_MODES = ['on demand', 'while jobs run'] as const
export const DETAILS = ['time and tokens', 'time only', 'name only'] as const
export const WARNINGS = ['off', '75%', '85%', '95%'] as const
export const FIVE_HOURS = ['when high', 'always', 'never'] as const
export const COLORS = ['normal', 'grey', 'blue', 'green', 'cyan', 'purple', 'orange'] as const
export const TOASTS = ['ends and failures', 'failures only', 'off'] as const
export const WHICH = ['this session', 'this folder', 'all'] as const
export const TERMINALS = ['this terminal', 'Terminal', 'iTerm', 'Warp', 'copy the command'] as const
/** The new keys' default: read the setting they replace (plugin.json). */
export const AS_BEFORE = 'as set before'

export type Place = (typeof PLACES)[number]
export type Detail = (typeof DETAILS)[number]
export type Warning = (typeof WARNINGS)[number]
export type FiveHour = (typeof FIVE_HOURS)[number]
export type LineColor = (typeof COLORS)[number]
export type TerminalPick = (typeof TERMINALS)[number]
/** Where "Open in" opens: a terminal app, or only the command copied. */
export type Terminal = Exclude<TerminalPick, 'this terminal'>
export type Account = { name: string; home: string | null }

/** "When high": the 5-hour figure shows from this percent. */
export const HIGH_FIVE_HOUR = 50

export type Settings = {
  /** The one /config row: whether aresx shows anything (the row, the strip, notes, and the reads behind them). */
  isOn: boolean
  jobsPlace: Place
  usagePlace: Place
  /** The pick, or null for a mix of the old switches no pick names. */
  details: Detail | null
  showTime: boolean
  showTokens: boolean
  showStage: boolean
  strip: (typeof STRIP_MODES)[number]
  color: LineColor
  /** Usage at or past this percent is in the warning color; null: no warning. */
  warnAt: number | null
  /** The pick, or null for an old warn_at number no pick names. */
  warning: Warning | null
  /** The 5-hour figure shows from this percent; null: never. */
  fiveHourFrom: number | null
  /** The pick, or null for an old five_hour_from number no pick names. */
  fiveHour: FiveHour | null
  usageMinutes: number
  toasts: (typeof TOASTS)[number]
  which: (typeof WHICH)[number]
  /** The pick, and where it opens: "this terminal" is the one Claude Code runs in (TERM_PROGRAM). */
  terminalPick: TerminalPick
  terminal: Terminal
  shortName: string | null
  /**
   * The saved Codex account list in order, or one account for the default Codex home; none when that home is not used
   * (a relative CODEX_HOME).
   */
  accounts: Account[]
  /** Whether the accounts are one unnamed account, which the status line then leaves unnamed. */
  isDefaultAccount: boolean
  /** The Codex homes found in the home folder (accounts.ts), for the menu. */
  found: Account[]
  /** Settings that could not be used as given, in words for /aresx settings. */
  problems: string[]
  /** The environment's values the display does not use, in words: in `problems` too, and told once as a toast. */
  unusedEnv: string[]
}

export const DEFAULT_ACCOUNT = 'Codex'
export const MIN_USAGE_MINUTES = 2
export const NAME_LIMIT = 24

function pick<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return typeof value === 'string' && (allowed as readonly string[]).includes(value) ? (value as T) : null
}

function flag(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback
}

function percent(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? Math.min(100, Math.max(0, Math.round(value))) : fallback
}

/** Why `name` can't name an account in the saved list, or null. */
export function accountNameProblem(name: string): string | null {
  if (!name) return 'a name is needed'
  if (name.length > NAME_LIMIT) return `a name has at most ${NAME_LIMIT} characters`
  if (/[=,\n]/.test(name)) return 'a name holds no = or comma'
  return null
}

/** `name=folder` pairs separated by commas or new lines; `~` stands for the home folder. */
export function parseAccounts(text: string, home: string | null): { accounts: Account[]; problems: string[] } {
  const accounts: Account[] = []
  const problems: string[] = []
  for (const part of text.split(/[,\n]/)) {
    const entry = part.trim()
    if (!entry) continue
    const at = entry.indexOf('=')
    const name = at > 0 ? entry.slice(0, at).trim() : ''
    const folder = at > 0 ? entry.slice(at + 1).trim() : ''
    if (!name || name.length > NAME_LIMIT || !folder) {
      problems.push(`The Codex account "${entry}" is not name=folder (a name of up to ${NAME_LIMIT} characters); it is left out.`)
      continue
    }
    if (!folder.startsWith('/') && !folder.startsWith('~')) {
      problems.push(`The Codex account ${name}: its folder "${folder}" must start with / or ~; it is left out.`)
      continue
    }
    if (accounts.some(a => a.name === name)) {
      problems.push(`The Codex account ${name} is listed twice; the first is used.`)
      continue
    }
    accounts.push({ name, home: expandHome(folder, home) })
  }
  return { accounts, problems }
}

/** The saved form of an account list: `name=folder, name=folder`, the home folder as `~`. */
export function accountsText(accounts: Account[], home: string | null): string {
  return accounts.map(a => `${a.name}=${a.home === null ? '~/.codex' : tildeHome(a.home, home)}`).join(', ')
}

export function expandHome(folder: string, home: string | null): string {
  if (home && (folder === '~' || folder.startsWith('~/'))) return home + folder.slice(1)
  return folder
}

export function tildeHome(folder: string, home: string | null): string {
  if (home && folder === home) return '~'
  if (home && folder.startsWith(home + '/')) return '~' + folder.slice(home.length)
  return folder
}

export function parseShortName(value: unknown): { name: string | null; problem: string | null } {
  const text = typeof value === 'string' ? value.trim().replace(/^\//, '') : ''
  if (!text) return { name: null, problem: null }
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(text)) {
    return { name: null, problem: `The short name "${text}" can hold only letters, digits, _ and -; it is not used.` }
  }
  if (text === 'aresx') return { name: null, problem: null }
  return { name: text, problem: null }
}

/** The settings whose kind changed: their old rows keep a value saved before, and a new value goes to the new row. */
const REPLACED: Record<string, string> = {
  warn_at: 'usage_warning (off, 75%, 85%, 95%)',
  five_hour_from: 'five_hour (when high, always, never)',
  show_time: 'job_details (time and tokens, time only, name only)',
  show_tokens: 'job_details (time and tokens, time only, name only)',
  show_stage: 'job_details (time and tokens, time only, name only)',
  color: 'line_color (normal, grey, blue, green, cyan, purple, orange)',
}

/** Why a value the person gives in /config (`/config aresx.key=value`) is refused, or null when it is used as given. */
export function configRefusal(field: string, value: ConfigValue, home: string | null): string | null {
  if (REPLACED[field]) return `${field} is replaced by ${REPLACED[field]}; /aresx settings has them all`
  if (field === 'usage_minutes' && typeof value === 'number' && value < MIN_USAGE_MINUTES) {
    return `the usage refresh is at least ${MIN_USAGE_MINUTES} minutes`
  }
  if (field === 'short_name') return parseShortName(value).problem
  if (field === 'codex_accounts' && typeof value === 'string') return parseAccounts(value, home).problems[0] ?? null
  return null
}

/**
 * What the session's environment says: the home folder, the Codex home (CODEX_HOME) and the terminal Claude Code runs
 * in (TERM_PROGRAM). The job store is worked out for every read instead (source.ts): it can follow the session's folder.
 */
export type Homes = { home: string | null; codexHome: string | null; termProgram?: string | null }

/**
 * The default Codex home: CODEX_HOME (a leading ~ is the home folder), else ~/.codex. None for a relative CODEX_HOME
 * (codexHomeProblem).
 */
export function defaultCodexHome(homes: Homes): string | null {
  if (!homes.codexHome) return homes.home ? `${homes.home}/.codex` : '~/.codex'
  const folder = expandHome(homes.codexHome, homes.home)
  if (!folder.startsWith('/') && !folder.startsWith('~')) return null
  return folder.replace(/\/+$/, '') || '/'
}

/**
 * Why the default Codex home is not read, or null: a relative CODEX_HOME names another folder in each folder Codex
 * starts in, so its readings could not be told apart (nor shared between sessions under one name).
 */
function codexHomeProblem(homes: Homes): string | null {
  if (defaultCodexHome(homes) !== null) return null
  return (
    `CODEX_HOME is a relative folder ("${homes.codexHome}"), so the jobs display reads no Codex usage from it. ` +
    `Add the account in /aresx settings (Add a folder…), or set CODEX_HOME to a full path.`
  )
}

/** The terminal app Claude Code runs in, from TERM_PROGRAM; one Open in can't open a window in copies the command. */
export function terminalInUse(termProgram: string | null | undefined): Terminal {
  if (termProgram === 'Apple_Terminal') return 'Terminal'
  if (termProgram === 'iTerm.app') return 'iTerm'
  if (termProgram === 'WarpTerminal') return 'Warp'
  return 'copy the command'
}

const LEGACY_COLORS: Record<string, LineColor> = { normal: 'normal', dim: 'grey', accent: 'orange', blue: 'blue', green: 'green', purple: 'purple' }

/** The three old switches as a pick: the one that matches them, else null. */
function detailOf(showTime: boolean, showTokens: boolean, showStage: boolean): Detail | null {
  if (!showStage) return null
  if (showTime && showTokens) return 'time and tokens'
  if (showTime) return 'time only'
  return showTokens ? null : 'name only'
}

function warningOf(at: number): Warning | null {
  return pick(`${at}%`, WARNINGS)
}

function fiveHourOf(from: number): FiveHour | null {
  return from === HIGH_FIVE_HOUR ? 'when high' : from === 0 ? 'always' : null
}

export function readSettings(options: PluginOptions, homes: Homes, found: Account[] = []): Settings {
  const home = homes.home
  const problems: string[] = []
  const minutes = options.usage_minutes
  let usageMinutes = typeof minutes === 'number' && Number.isFinite(minutes) ? minutes : 5
  if (usageMinutes < MIN_USAGE_MINUTES) {
    problems.push(`The usage refresh is at least ${MIN_USAGE_MINUTES} minutes; ${usageMinutes} reads as ${MIN_USAGE_MINUTES}.`)
    usageMinutes = MIN_USAGE_MINUTES
  }
  const short = parseShortName(options.short_name)
  if (short.problem) problems.push(short.problem)

  // Job details: the pick, else the old switches.
  const detail = pick(options.job_details, DETAILS)
  const showTime = detail ? detail !== 'name only' : flag(options.show_time, true)
  const showTokens = detail ? detail === 'time and tokens' : flag(options.show_tokens, true)
  const showStage = detail ? true : flag(options.show_stage, true)

  // The warning: the pick, else the old number.
  const warning = pick(options.usage_warning, WARNINGS)
  const warnAt = warning ? (warning === 'off' ? null : Number.parseInt(warning, 10)) : percent(options.warn_at, 85)

  // The 5-hour figure: the pick, else the old number.
  const fiveHour = pick(options.five_hour, FIVE_HOURS)
  const fiveHourFrom = fiveHour
    ? fiveHour === 'never' ? null : fiveHour === 'always' ? 0 : HIGH_FIVE_HOUR
    : percent(options.five_hour_from, HIGH_FIVE_HOUR)

  const color = pick(options.line_color, COLORS) ?? LEGACY_COLORS[String(options.color)] ?? 'normal'
  const terminalPick = pick(options.terminal, TERMINALS) ?? 'this terminal'
  const terminal = terminalPick === 'this terminal' ? terminalInUse(homes.termProgram) : terminalPick

  // Read the saved list or the default Codex home, which a relative CODEX_HOME leaves out (and says why).
  const listed = parseAccounts(typeof options.codex_accounts === 'string' ? options.codex_accounts : '', home)
  problems.push(...listed.problems)
  const isDefaultAccount = listed.accounts.length === 0
  const homeProblem = isDefaultAccount ? codexHomeProblem(homes) : null
  const unusedEnv = homeProblem ? [homeProblem] : []
  problems.push(...unusedEnv)
  const defaultHome = defaultCodexHome(homes)
  const defaults = defaultHome === null ? [] : [{ name: DEFAULT_ACCOUNT, home: defaultHome }]
  const accounts = isDefaultAccount ? defaults : listed.accounts

  return {
    isOn: flag(options.display, true),
    jobsPlace: pick(options.jobs_where, PLACES) ?? 'status line',
    usagePlace: pick(options.usage_where, PLACES) ?? 'status line',
    details: detail ?? detailOf(showTime, showTokens, showStage),
    showTime,
    showTokens,
    showStage,
    strip: pick(options.strip, STRIP_MODES) ?? 'on demand',
    color,
    warnAt,
    warning: warning ?? (warnAt === null ? 'off' : warningOf(warnAt)),
    fiveHourFrom,
    fiveHour: fiveHour ?? (fiveHourFrom === null ? 'never' : fiveHourOf(fiveHourFrom)),
    usageMinutes,
    toasts: pick(options.toasts, TOASTS) ?? 'ends and failures',
    which: pick(options.which_jobs, WHICH) ?? 'this session',
    terminalPick,
    terminal,
    shortName: short.name,
    accounts,
    isDefaultAccount,
    found,
    problems,
    unusedEnv,
  }
}
