// Codex usage: one reading per account, the status line's short form and /aresx usage's full one.
import type { AccountUsage, Limits, Window } from './state'
import type { Settings } from './settings'
import { agoText, clockAt, untilText } from './format'
import type { Segment } from './statusline'
import { isAhead } from './feed'

type Json = Record<string, unknown>
const isObject = (value: unknown): value is Json => typeof value === 'object' && value !== null && !Array.isArray(value)

function window(value: unknown): Window | null {
  if (!isObject(value) || typeof value.used_percent !== 'number' || !Number.isFinite(value.used_percent)) return null
  const resets = typeof value.resets_at === 'number' && Number.isFinite(value.resets_at) ? value.resets_at * 1000 : null
  return { usedPercent: Math.round(value.used_percent), resetsAt: resets }
}

/**
 * The shape of a reading (Limits), in the shared read's key: a session of another version of the plugin (an
 * installed one beside a development copy) keeps its readings apart. Raise it whenever Limits changes.
 */
export const USAGE_SHAPE = 2

/** The shared read's key of one account's readings. */
export const usageKey = (account: { name: string; home: string | null }) => `usage:${USAGE_SHAPE}:${account.home ?? account.name}`

/** The limits in `codex-job usage --json --limits-only`'s answer, or null when it is not one. */
export function parseLimits(stdout: string): Limits | null {
  let data: unknown
  try {
    data = JSON.parse(stdout)
  } catch {
    return null
  }
  if (!isObject(data) || !isObject(data.limits)) return null
  const limits = data.limits
  return {
    fiveHour: window(limits.five_hour),
    week: window(limits.weekly),
    source: typeof limits.source === 'string' ? limits.source : 'unavailable',
    ageSeconds: typeof limits.age_seconds === 'number' ? limits.age_seconds : 0,
    error: typeof limits.error === 'string' ? limits.error : null,
  }
}

export const hasFigures = (u: AccountUsage) => !!u.limits && (u.limits.week !== null || u.limits.fiveHour !== null)

/**
 * The readings of the accounts the settings name now, in their order: a reading held for another account set (from
 * before a reload or a settings change) is never one of them, and an account not read yet has none.
 */
export function ownReadings(held: AccountUsage[], settings: Settings): AccountUsage[] {
  return settings.accounts.map(
    a => held.find(u => u.name === a.name && u.home === a.home) ?? { name: a.name, home: a.home, limits: null, readAt: null, error: null },
  )
}

/** When a reading's figures are of: when it was read, less how old they already were then (a session file's). */
export const figuresAt = (limits: Limits, readAt: number) => readAt - limits.ageSeconds * 1000

/** A reading older than this many refresh periods (its own age included: a session file's can be hours) is not shown. */
export const STALE_PERIODS = 3

/**
 * How old the figures of a reading are: since it was read, plus how old they already were then. Unknown (null) for a
 * reading from before the clock went back, which is then never shown as a figure.
 */
const ageOf = (u: AccountUsage, now: number) =>
  u.limits && u.readAt !== null && !isAhead(u.readAt, now) ? now - u.readAt + u.limits.ageSeconds * 1000 : null

/** Whether the reading is too old to show as a figure. */
function isTooOld(u: AccountUsage, settings: Settings, now: number): boolean {
  const age = ageOf(u, now)
  return age === null || age > STALE_PERIODS * settings.usageMinutes * 60_000
}

/** A window's figure as the display may show it: null when its window has reset since the reading. */
function current(w: Window | null, now: number): number | null {
  if (!w || (w.resetsAt !== null && w.resetsAt <= now)) return null
  return w.usedPercent
}

/** An account's week and 5-hour figures to show: unknown (null) past their reset or when the reading is too old. */
function figures(u: AccountUsage, settings: Settings, now: number): { week: number | null; fiveHour: number | null } {
  if (!u.limits || isTooOld(u, settings, now)) return { week: null, fiveHour: null }
  return { week: current(u.limits.week, now), fiveHour: current(u.limits.fiveHour, now) }
}

/** An account's week figure for the settings menu: `39%`, `?` when not known now, or null before any reading. */
export function weekFigure(held: AccountUsage[], account: { name: string; home: string | null }, settings: Settings, now: number): string | null {
  const reading = held.find(u => u.name === account.name && u.home === account.home)
  if (!reading || !hasFigures(reading)) return null
  const { week } = figures(reading, settings, now)
  return week === null ? '?' : `${week}%`
}

/**
 * Whether the usage part shows: once any account's reading has had figures (current or not). Until then (no Codex
 * here, or no read through yet) it shows nothing, and /aresx usage says why.
 */
const isShown = (usage: AccountUsage[]) => usage.some(hasFigures)

/** Whether a figure is at or past the warning level (never with the warning off). */
const isHigh = (value: number | null, settings: Settings) => settings.warnAt !== null && value !== null && value >= settings.warnAt

/** The week's figure: `39%`, or a dim `?` for one not known now (its own tone: an unknown is no alarm). */
function weekSegments(before: string, week: number | null, tone: Segment['tone'], after = ''): Segment[] {
  if (week !== null) return [{ text: `${before}${week}%${after}`, tone }]
  const segments: Segment[] = []
  if (before) segments.push({ text: before, tone })
  segments.push({ text: '?', tone: 'dim' })
  if (after) segments.push({ text: after, tone })
  return segments
}

/**
 * `Codex week: personal 39% · work 86% (5h 62%)`; an account at or past the warning level in the warning color.
 * Every account keeps its place and name: one without a current figure shows `?`, never another's number.
 */
export function usageSegments(held: AccountUsage[], settings: Settings, now: number): Segment[] {
  const usage = ownReadings(held, settings)
  if (!isShown(usage)) return []
  const segments: Segment[] = [{ text: 'Codex week: ', tone: 'base' }]
  usage.forEach((account, i) => {
    const { week, fiveHour } = figures(account, settings, now)
    const name = settings.isDefaultAccount ? '' : `${account.name} `
    const shows = fiveHour !== null && settings.fiveHourFrom !== null && fiveHour >= settings.fiveHourFrom
    const five = shows ? ` (5h ${fiveHour}%)` : ''
    const warn = isHigh(week, settings) || isHigh(fiveHour, settings)
    if (i > 0) segments.push({ text: ' · ', tone: 'base' })
    segments.push(...weekSegments(name, week, warn ? 'warn' : 'base', five))
  })
  return segments
}

/** The spot beside the prompt: `Codex 39%`, or with several accounts `Codex personal 39% work 86%`, each in its place. */
export function usageCell(held: AccountUsage[], settings: Settings, now: number): Segment[] {
  const usage = ownReadings(held, settings)
  if (!isShown(usage)) return []
  const segments: Segment[] = [{ text: 'Codex', tone: 'base' }]
  for (const account of usage) {
    const { week, fiveHour } = figures(account, settings, now)
    const warn = isHigh(week, settings) || isHigh(fiveHour, settings)
    const name = settings.isDefaultAccount ? '' : ` ${account.name}`
    segments.push(...weekSegments(`${name} `, week, warn ? 'warn' : 'base'))
  }
  return segments
}

function windowText(label: string, w: Window | null, now: number): string {
  if (!w) return `${label} unknown`
  if (w.resetsAt !== null && w.resetsAt <= now) return `${label}    ? (the window reset ${clockAt(w.resetsAt, now)}, after this reading)`
  const resets = w.resetsAt === null ? 'reset time unknown' : `resets ${clockAt(w.resetsAt, now)}, ${untilText(w.resetsAt - now)}`
  return `${label} ${String(w.usedPercent).padStart(3)}% (${resets})`
}

/** /aresx usage: every account in full, with the age of each reading. */
export function usageReport(held: AccountUsage[], settings: Settings, now: number): string {
  const usage = ownReadings(held, settings)
  const width = Math.max(...usage.map(u => u.name.length), 4)
  const lines = [`Codex usage, read every ${settings.usageMinutes} minutes (the read costs no tokens):`]
  if (usage.length === 0) return [...lines, '  No Codex account is read: see /aresx settings.'].join('\n')
  for (const account of usage) {
    const name = account.name.padEnd(width)
    if (!account.limits || account.readAt === null) {
      lines.push(`  ${name}  ${account.error ? `not read: ${account.error}` : 'not read yet'}`)
      continue
    }
    const limits = account.limits
    if (!hasFigures(account)) {
      lines.push(`  ${name}  no figures: ${limits.error ?? limits.source}`)
      continue
    }
    const age = ageOf(account, now)
    const from = limits.source === 'app-server' ? '' : ` from the newest session file (${limits.error ?? 'Codex did not answer'})`
    const old =
      age === null
        ? ', so the status line shows ?'
        : isTooOld(account, settings, now)
          ? `; older than ${STALE_PERIODS} refresh periods, so the status line shows ?`
          : ''
    lines.push(`  ${name}  ${windowText('5 hours', limits.fiveHour, now)}   ${windowText('week', limits.week, now)}`)
    lines.push(`  ${' '.repeat(width)}  ${age === null ? 'read at an unknown time (the clock went back since)' : `read ${agoText(age)}`}${from}${old}${account.error ? `; the last read failed: ${account.error}` : ''}`)
  }
  if (settings.isDefaultAccount && settings.found.length === 0) {
    lines.push('Only the default Codex home is read. Add others in /aresx settings (Accounts).')
  }
  return lines.join('\n')
}
