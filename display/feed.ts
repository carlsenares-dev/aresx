// Reading `codex-job overview --json` into the display's rows, and choosing which rows show where.
// How old a shown value is follows the one written rule in docs/freshness.md.
import type { Feed, Outcome, Question, Resume, Row } from './state'
import type { Settings } from './settings'
import { questionText } from './question'

/** How long an ended job stays on the status line ("done", or "failed" first in the warning color). */
export const LINGER_MS = 60_000
/** How long an ended job stays in the strip, where its report and conversation can be opened. */
export const STRIP_WINDOW_MS = 30 * 60_000
/** Rows the strip lists at most; the rest is counted. */
export const STRIP_ROWS = 8
/**
 * A jobs read launched longer ago than this is not shown as current: running times stop at it and the line says how
 * old it is. Reads come every 15 s at the slowest, each from a store no older than that, so only failing or very slow
 * reads get here. With no read yet, the time since this source was first read counts.
 */
export const STALE_MS = 45_000
/**
 * A time more than this ahead of now was taken before the clock went back: its age is unknown, it is never current,
 * and any new read replaces it (docs/freshness.md, rules 4 and 5).
 */
export const AHEAD_MS = 5_000
export const isAhead = (at: number, now: number) => at > now + AHEAD_MS

type Json = Record<string, unknown>

const isObject = (value: unknown): value is Json => typeof value === 'object' && value !== null && !Array.isArray(value)
const text = (value: unknown): string | null => (typeof value === 'string' && value ? value : null)
const count = (value: unknown): number => (typeof value === 'number' && Number.isFinite(value) ? value : 0)

function time(value: unknown): number | null {
  const ms = typeof value === 'string' ? Date.parse(value) : NaN
  return Number.isFinite(ms) ? ms : null
}

function resume(value: unknown): Resume | null {
  if (!isObject(value) || !Array.isArray(value.argv) || !value.argv.every(a => typeof a === 'string')) return null
  const cwd = text(value.cwd)
  if (!cwd || value.argv.length === 0) return null
  const env: Record<string, string> = {}
  if (isObject(value.env)) {
    for (const [k, v] of Object.entries(value.env)) if (typeof v === 'string') env[k] = v
  }
  return { argv: value.argv as string[], cwd, env }
}

/** A job row's `asks`; null for none, for a script that knows no questions yet, and for one that can't be read. */
function question(value: unknown): Question | null {
  if (!isObject(value) || typeof value.text !== 'string') return null
  const { number } = value
  const askedMs = time(value.time)
  const expiresMs = time(value.expires)
  if (typeof number !== 'number' || !Number.isInteger(number) || number < 1 || askedMs === null || expiresMs === null) return null
  return { number, text: questionText(value.text), askedMs, expiresMs, count: Math.max(1, count(value.count)) }
}

/** The job states in which a run can still take a message or a stop. */
const ACTIONABLE = new Set(['starting', 'running'])

const JOB_OUTCOMES: Record<string, Outcome> = {
  starting: 'running',
  running: 'running',
  finishing: 'running',
  completed: 'done',
  failed: 'failed',
  interrupted: 'stopped',
  stopped: 'stopped',
}

function jobRow(job: Json): Row | null {
  const label = text(job.label)
  // The current run's start and tokens: a continued job's earlier runs are not what runs now.
  const startedMs = time(job.run_started)
  if (!label || startedMs === null || (job.agent !== 'codex' && job.agent !== 'claude')) return null
  const outcome = JOB_OUTCOMES[String(job.state)] ?? 'stopped'
  const tokens = isObject(job.run_tokens) ? count(job.run_tokens.input) + count(job.run_tokens.output) : null
  return {
    key: `job:${label}`,
    kind: 'job',
    family: job.agent,
    name: label,
    outcome,
    word: job.state === 'finishing' ? 'finishing' : outcome === 'done' ? 'done' : outcome === 'running' ? 'running' : String(job.state),
    canAct: ACTIONABLE.has(String(job.state)),
    asks: ACTIONABLE.has(String(job.state)) ? question(job.asks) : null,
    model: text(job.model),
    run: text(job.run_key),
    startedMs,
    endedMs: outcome === 'running' ? null : time(job.ended),
    tokens,
    stage: null,
    stageLong: null,
    error: text(job.error),
    report: text(job.report),
    resume: resume(job.resume),
    recent: [],
    session: isObject(job.caller) ? text(job.caller.claude_session) : null,
    folder: text(job.worktree),
  }
}

const REVIEW_OUTCOMES: Record<string, [Outcome, string]> = {
  running: ['running', 'running'],
  complete: ['done', 'done'],
  partial: ['failed', 'partial'],
  crashed: ['failed', 'failed'],
  interrupted: ['stopped', 'stopped'],
  stopped: ['stopped', 'stopped'],
}

function fraction(value: unknown): string {
  return isObject(value) ? `${count(value.done)}/${count(value.total)}` : '?'
}

function reviewRow(review: Json): Row | null {
  const id = text(review.id)
  const startedMs = time(review.started)
  if (!id || startedMs === null) return null
  const [outcome, word] = REVIEW_OUTCOMES[String(review.state)] ?? ['stopped', String(review.state)]
  let stage: string | null = null
  let stageLong: string | null = null
  if (outcome === 'running') {
    const finders = `finders ${fraction(review.finders)}`
    stage = review.phase === 'checking' ? `checking ${fraction(review.checks)}` : finders
    stageLong = review.phase === 'checking' ? `${finders} · ${stage}` : finders
  }
  return {
    key: `review:${id}`,
    kind: 'review',
    family: 'review',
    name: text(review.name) ?? id,
    outcome,
    word,
    canAct: outcome === 'running',
    asks: null,
    model: null,
    run: id,
    startedMs,
    endedMs: outcome === 'running' ? null : time(review.ended),
    tokens: null,
    stage,
    stageLong,
    error: text(review.error),
    report: text(review.report),
    resume: null,
    recent: Array.isArray(review.recent) ? review.recent.filter((l): l is string => typeof l === 'string') : [],
    session: isObject(review.caller) ? text(review.caller.claude_session) : null,
    folder: text(review.repo),
  }
}

/**
 * The rows of one overview, read from `source` by a read launched at `readAt`, or null when the text is not one. A
 * review's own Codex jobs are left out.
 */
export function parseOverview(stdout: string, source: string, readAt: number): Feed | null {
  let data: unknown
  try {
    data = JSON.parse(stdout)
  } catch {
    return null
  }
  if (!isObject(data) || data.version !== 1 || !Array.isArray(data.jobs) || !Array.isArray(data.reviews)) return null
  const rows: Row[] = []
  for (const job of data.jobs) {
    if (!isObject(job) || job.review) continue
    const row = jobRow(job)
    if (row) rows.push(row)
  }
  for (const review of data.reviews) {
    const row = isObject(review) ? reviewRow(review) : null
    if (row) rows.push(row)
  }
  const errors = Array.isArray(data.errors) ? data.errors.filter((e): e is string => typeof e === 'string') : []
  const isActive = rows.some(r => r.outcome === 'running') || data.jobs.some(j => isObject(j) && JOB_OUTCOMES[String(j.state)] === 'running')
  return { source, readAt, rows, isActive, errors }
}

/**
 * The one rule by which a feed replaces the one held: it is of the source read now, and the held one is of another
 * source, was launched earlier, or was launched at a time ahead of now (before the clock went back). So the display
 * never goes back to an older read (one another session stored, or one a failed shared write left behind), never
 * shows one of another job store, and never holds on to one from before the clock went back.
 */
export function takes(current: Feed | null, incoming: Feed, source: string, now: number): boolean {
  return (
    incoming.source === source &&
    (current?.source !== source || incoming.readAt > current.readAt || isAhead(current.readAt, now))
  )
}

export type Scope = { which: Settings['which']; sessionId: string | null; cwd: string | null }

/** Whether a row belongs to what the person chose to see: this conversation's jobs, this folder's, or all. */
export function inScope(row: Row, scope: Scope): boolean {
  if (scope.which === 'all') return true
  if (scope.which === 'this session') return row.session !== null && row.session === scope.sessionId
  const cwd = scope.cwd?.replace(/\/+$/, '')
  return !!cwd && !!row.folder && (row.folder === cwd || row.folder.startsWith(cwd + '/'))
}

/** Ended within the last `windowMs`, or still running. */
const within = (row: Row, now: number, windowMs: number) => row.endedMs === null || now - row.endedMs < windowMs

/** The row as it stands at `now`: a question past its time waits no longer, whatever the last read says. */
export const standing = (row: Row, now: number): Row => (row.asks && now >= row.asks.expiresMs ? { ...row, asks: null } : row)

/**
 * Failed in the last minute first, then what waits for an answer (the longest first), then what runs (oldest first),
 * then what ended (newest first).
 */
export function ordered(rows: Row[], now: number): Row[] {
  const rank = (r: Row) =>
    r.outcome === 'failed' && within(r, now, LINGER_MS) ? 0 : r.asks ? 1 : r.outcome === 'running' ? 2 : 3
  return [...rows].sort((a, b) => {
    const byRank = rank(a) - rank(b)
    if (byRank !== 0) return byRank
    if (a.asks && b.asks) return a.asks.askedMs - b.asks.askedMs
    if (rank(a) === 2) return a.startedMs - b.startedMs
    return (b.endedMs ?? 0) - (a.endedMs ?? 0)
  })
}

/** The rows of a feed that belong to `scope` and run, or ended in the last `windowMs`, as they stand at `now`. */
function shownRows(feed: Feed | null, scope: Scope, now: number, windowMs: number): Row[] {
  if (!feed) return []
  return ordered(feed.rows.filter(r => inScope(r, scope) && within(r, now, windowMs)).map(r => standing(r, now)), now)
}

/** The status line's rows: what runs, and what ended in the last minute. */
export const lineRows = (feed: Feed | null, scope: Scope, now: number): Row[] => shownRows(feed, scope, now, LINGER_MS)

/** The strip's rows: what runs, and what ended in the last half hour. */
export const stripRows = (feed: Feed | null, scope: Scope, now: number): Row[] => shownRows(feed, scope, now, STRIP_WINDOW_MS)

/**
 * The time the jobs are shown at. A read launched longer ago than STALE_MS is not shown as current: everything is
 * drawn as it stood at that read (running times stop there), and `staleFor` says how old it is. With no read yet
 * (`isRead` false) the age counts from `since`, when this source was first read: jobs never read are not "no jobs".
 */
export type JobsClock = { at: number; staleFor: number | null; isRead: boolean }

export function jobsClock(feed: Feed | null, now: number, since: number | null): JobsClock {
  const isRead = feed !== null
  const from = feed?.readAt ?? since
  if (from === null || now - from <= STALE_MS) return { at: now, staleFor: null, isRead }
  return { at: feed?.readAt ?? now, staleFor: now - from, isRead }
}

/** The rows the strip lists: the first STRIP_ROWS, the open one always among them (the last place gives way to it). */
export function listedRows(rows: Row[], open: string | null): Row[] {
  const first = rows.slice(0, STRIP_ROWS)
  const opened = rows.find(r => r.key === open)
  if (!opened || first.includes(opened)) return first
  return [...first.slice(0, STRIP_ROWS - 1), opened]
}

/** A row by the name the person typed: exact first, then the only one that starts with it. */
export function findRow(rows: Row[], name: string): Row | null {
  const id = (r: Row) => r.key.slice(r.key.indexOf(':') + 1)
  const exact = rows.find(r => r.name === name || id(r) === name)
  if (exact) return exact
  const starts = rows.filter(r => r.name.startsWith(name) || id(r).startsWith(name))
  return starts.length === 1 ? starts[0]! : null
}
