// Keeping the display's values fresh: jobs every few seconds while something runs, Codex usage every few minutes,
// and the time the drawings are drawn at, on a timer of its own.
import { atom, read, update } from 'claude-code'
import type { EngineInterface, SessionState, Timer } from 'claude-code'
import type { AccountUsage, Feed, Limits, Outcome, Row, Source } from './state'
import type { Settings } from './settings'
import { settingsOf } from './ground'
import { HIDDEN_STRIP, NO_CONVERSATION, NO_FEED, NO_LINES, NO_SOURCE, NO_TOLD, NO_USAGE } from './atoms'
import { inScope, isAhead, lineRows, parseOverview, standing, stripRows, takes } from './feed'
import type { Scope } from './feed'
import { readLimits, readLog, readOverview } from './actions'
import { figuresAt, hasFigures, ownReadings, parseLimits, usageKey } from './usage'
import { outputLines } from './lines'
import { sharedRead } from './shared'
import { isStripShown, takeUnsent } from './strip'
import { clockText } from './format'
import { questionWords, quoted } from './question'
import { jobsView, sourceId, storeFolder } from './source'

const conversationAtom = atom({ plugin: 'aresx', key: 'conversation' } as const, NO_CONVERSATION)
const feedAtom = atom({ plugin: 'aresx', key: 'feed' } as const, NO_FEED)
const linesAtom = atom({ plugin: 'aresx', key: 'lines' } as const, NO_LINES)
const nowAtom = atom({ plugin: 'aresx', key: 'now' } as const, 0)
const sourceAtom = atom({ plugin: 'aresx', key: 'source' } as const, NO_SOURCE)
const stripAtom = atom({ plugin: 'aresx', key: 'strip' } as const, HIDDEN_STRIP)
const usageAtom = atom({ plugin: 'aresx', key: 'usage' } as const, NO_USAGE)
const toldAtom = atom({ plugin: 'aresx', key: 'told' } as const, NO_TOLD)

/** Jobs are read this often while something runs or this session works, and this often otherwise. */
export const FAST_MS = 3_000
export const SLOW_MS = 15_000
/** A read asked for at once (the session changed state, the person acted on a job) takes a stored one this young. */
const FRESH_MS = 1_000
/**
 * A stored read is taken while it is younger than the interval it is read at, less this: however many sessions
 * poll, the machine makes about one read per interval (idle: about four a minute), not one per session.
 */
const MARGIN_MS = 500
/** How often the usage timer looks whether an account's reading has reached the refresh period. */
const USAGE_CHECK_MS = 60_000
/** The open job's output lines the strip shows. */
export const OUTPUT_LINES = 4
/** The time the drawings use moves this often while a running time shows, and this often while anything else shows. */
export const TICK_MS = 1_000
export const SLOW_TICK_MS = 15_000

/** Runs its reads one after another, never two at once. */
class Lane {
  private tail: Promise<unknown> = Promise.resolve()
  run<T>(work: () => Promise<T>): Promise<T> {
    const next = this.tail.then(work, work)
    this.tail = next.catch(() => undefined)
    return next
  }
}

export type Poller = {
  /** Reads the jobs again soon: the session changed state, or the person acted on a job. */
  soon: () => void
  /** The session's own state: while it works it may start a job, so jobs are read as often as while one runs. */
  sessionState: (status: SessionState['status']) => void
  /** Reads each account whose reading is older than the refresh period, then answers the readings. */
  usage: () => Promise<AccountUsage[]>
  /** Reads the open job's output now. */
  lines: () => Promise<void>
  /** The last failure to read the jobs, for /aresx and the strip. */
  problem: () => string | null
}

/**
 * Notes the conversation the session holds now and its folder, for the job filters: a /clear or /resume binds
 * another conversation, `/cd` or a host moves the folder. Answers whether either changed.
 */
export async function noteConversation($: EngineInterface): Promise<boolean> {
  const [id, cwd] = await Promise.all([$.session.id(), $.session.cwd()])
  const known = await read($, conversationAtom)
  if (known.sessionId === id && known.cwd === cwd) return false
  await update($, conversationAtom, () => ({ sessionId: id, cwd }))
  return true
}

/** Shows `text` as a toast once in this session: a reload of the plugin does not show it again. */
export async function tellOnce($: EngineInterface, text: string): Promise<void> {
  let isNew = false
  await update($, toldAtom, told => {
    isNew = !told.includes(text)
    return isNew ? [...told, text] : told
  })
  if (isNew) $.ui.toast(text)
}

export async function scopeOf($: EngineInterface, settings: Settings): Promise<Scope> {
  const conversation = await read($, conversationAtom)
  return { which: settings.which, sessionId: conversation.sessionId, cwd: conversation.cwd }
}

/** A run's identity: a continued job's new run is another run, whose end is told on its own. */
const runOf = (row: Row) => `${row.key}@${row.run ?? ''}`

/** The toast for a job or review that just ended, or null when the settings want none for it. */
export function endText(row: Row, settings: Settings): string | null {
  if (settings.toasts === 'off' || row.outcome === 'running') return null
  const isFailure = row.outcome === 'failed' || row.outcome === 'stopped'
  if (settings.toasts === 'failures only' && !isFailure) return null
  const what = row.kind === 'review' ? `review of ${row.name}` : `${row.family} job ${row.name}`
  const after = row.endedMs !== null ? ` after ${clockText(row.endedMs - row.startedMs)}` : ''
  const why = row.outcome === 'failed' && row.error ? `: ${row.error}` : ''
  return `${what} ${row.word}${after}${why}`
}

/**
 * Characters of a question its toast shows: with the job's name twice it fits the few narrow lines a toast has. They
 * come last, so that nothing in them can pass for a word of ours after them.
 */
const TOLD_QUESTION = 50

/** The toast for a question a job now waits with, or null when the settings want none: it is no failure. */
export function askText(row: Row, settings: Settings): string | null {
  if (settings.toasts !== 'ends and failures' || !row.asks) return null
  return `${row.family} job ${row.name} asks (/aresx jobs ${row.name}): ${quoted(row.asks.text, TOLD_QUESTION)}`
}

/** What this session has seen of a run: how it stood, and the last question it asked (0: none). */
type Known = { outcome: Outcome; asked: number }

/**
 * Starts the reads and the clock for this session; the timers end when the module reloads. `settingsNow` answers the
 * settings as they are now: a settings change reloads the module, but the accounts found can change without one
 * (Look again in the settings menu).
 */
export function startPolling($: EngineInterface): Poller {
  const settingsNow = () => settingsOf($)
  const jobsLane = new Lane()
  let timer: Timer | null = null
  let isQueued = false
  let wantsFresh = false
  let isBusy = false
  let lastProblem: string | null = null
  // Each run this session saw (`key@run`), to toast its end and its questions; null until the source's first read.
  let known: Map<string, Known> | null = null
  let lastReadAt = 0
  // The usage pass under way, if one is: the timer and /aresx usage both wait for it rather than queue another.
  let usagePass: Promise<AccountUsage[]> | null = null
  // The clock's timer and its period; null while nothing of the display shows.
  let tick: Timer | null = null
  let tickMs: number | null = null

  function schedule(ms: number): void {
    timer?.cancel()
    timer = $.clock.after(ms, () => void poll())
  }

  /** The interval this session reads at, given what the last read said. */
  const interval = (feed: Feed | null) => (feed?.isActive || isBusy ? FAST_MS : SLOW_MS)

  /**
   * The source to read now, worked out from the environment as it is now. When it is not the one held (another job
   * store, a reload with other settings), all that is held for the old one goes before anything is read: its feed,
   * the open job's lines, the strip's open row and armed Stop, and the toast memory.
   */
  async function follow(): Promise<Source> {
    const folder = await storeFolder($)
    const id = sourceId(folder)
    const held = await read($, sourceAtom)
    if (held?.id === id) return held
    const source: Source = { id, store: folder.store, since: await $.clock.now(), problem: folder.problem }
    await update($, sourceAtom, () => source)
    await update($, feedAtom, () => null)
    await update($, linesAtom, () => null)
    await update($, stripAtom, s => ({ ...s, open: null, armed: null, typing: null }))
    known = null
    lastReadAt = 0
    // An answer being typed goes with its row: its job is in the store left behind.
    const unsent = takeUnsent()
    if (unsent) $.ui.toast(`The jobs are read from another place now. Your answer to ${questionWords(unsent.question)} was not sent: ${unsent.text}`)
    return source
  }

  async function readFeed(source: Source, isFresh: boolean): Promise<Feed | null> {
    const lifetime = (last: Feed | null) => (isFresh ? FRESH_MS : interval(last) - MARGIN_MS)
    const held = await sharedRead<Feed>($, `feed:${source.id}`, lifetime, async launchedAt => {
      const ran = await readOverview($, source.store)
      if (!ran.ok) return { value: null, error: `codex-job overview failed: ${ran.problem}` }
      const feed = parseOverview(ran.stdout, source.id, launchedAt)
      return feed ? { value: feed, error: null } : { value: null, error: 'codex-job overview gave no overview' }
    })
    lastProblem = held.error
    return held.value
  }

  function toastNews(feed: Feed, scope: Scope, settings: Settings, now: number): void {
    const rows = feed.rows.filter(r => inScope(r, scope)).map(r => standing(r, now))
    const seen = known
    if (seen) {
      for (const row of rows) {
        // By run: a run not seen before that ended or asked since the last read is told too (a quick continuation).
        const before = seen.get(runOf(row))
        const endedSince = row.endedMs !== null && row.endedMs > lastReadAt
        if (row.outcome !== 'running' && (before?.outcome === 'running' || (before === undefined && endedSince))) {
          const text = endText(row, settings)
          if (text) $.ui.toast(text)
        }
        if (row.asks && (before ? row.asks.number > before.asked : row.asks.askedMs > lastReadAt)) {
          const text = askText(row, settings)
          if (text) $.ui.toast(text)
        }
      }
    }
    const asked = (row: Row) => row.asks?.number ?? seen?.get(runOf(row))?.asked ?? 0
    known = new Map(rows.map(r => [runOf(r), { outcome: r.outcome, asked: asked(r) }]))
    lastReadAt = feed.readAt
  }

  async function readLines(source: Source): Promise<void> {
    const strip = await read($, stripAtom)
    if (!strip.open?.startsWith('job:')) return
    const feed = await read($, feedAtom)
    const row = feed?.source === source.id ? feed.rows.find(r => r.key === strip.open) : undefined
    if (!row) return
    const lines = await read($, linesAtom)
    // An ended run's lines are read once more after its end: a read launched before it, however late it came back,
    // can miss its last lines. Held lines are another run's after a continuation.
    const isHeld = !!lines && lines.source === source.id && lines.key === row.key && lines.run === row.run
    if (isHeld && row.outcome !== 'running' && lines.readAt > (row.endedMs ?? 0)) return
    const launchedAt = await $.clock.now()
    const ran = await readLog($, source.store, row)
    const found = ran.ok ? outputLines(ran.stdout, OUTPUT_LINES) : [`could not read its output: ${ran.problem}`]
    await update($, linesAtom, () => ({ source: source.id, key: row.key, run: row.run, lines: found, readAt: launchedAt }))
  }

  async function poll(): Promise<void> {
    if (isQueued) return
    isQueued = true
    let next = SLOW_MS
    await jobsLane.run(async () => {
      isQueued = false
      const isFresh = wantsFresh
      wantsFresh = false
      // The conversation first: the rows are chosen for it.
      await noteConversation($).catch(() => false)
      const source = await follow()
      if (source.problem) {
        // A job store the display does not use: nothing is read from it, and the person is told once.
        lastProblem = source.problem
        await tellOnce($, `aresx: ${source.problem}`).catch(() => undefined)
        return
      }
      const incoming = await readFeed(source, isFresh)
      let feed = await read($, feedAtom)
      const now = await $.clock.now()
      if (incoming && takes(feed, incoming, source.id, now)) {
        feed = incoming
        await update($, feedAtom, () => incoming)
        const current = await settingsNow()
        toastNews(incoming, await scopeOf($, current), current, now)
      }
      await readLines(source).catch(() => undefined)
      next = interval(feed?.source === source.id ? feed : null)
    }).catch(error => {
      lastProblem = error instanceof Error ? error.message : String(error)
    })
    // What shows may have changed: the clock looks again how often it must move.
    await retime().catch(() => undefined)
    // A request for a fresh read that came while this one ran is served soon; the rest waits its turn.
    schedule(wantsFresh ? 300 : next)
  }

  /**
   * How often the time the drawings use must move, from what they show: every second while a running time shows
   * (and the strip's Stop waits for its second press), every 15 s while anything else that time changes shows or may
   * come up (a row that lingers, a usage figure past its reset or too old, jobs unread long enough to be marked
   * stale), and never while nothing of the display shows.
   */
  async function cadence(now: number): Promise<number | null> {
    const settings = await settingsNow()
    const view = await jobsView($, now)
    const scope = await scopeOf($, settings)
    const listed = stripRows(view.feed, scope, view.clock.at)
    const isStripUp = isStripShown(await read($, stripAtom), listed, settings)
    if (view.clock.staleFor === null) {
      const runs = (rows: Row[]) => rows.some(r => r.outcome === 'running')
      // Jobs beside the prompt show on the status line outside the fullscreen layout, with their times.
      const onLine = settings.jobsPlace !== 'off' && settings.showTime && runs(lineRows(view.feed, scope, now))
      if (onLine || (isStripUp && runs(listed))) return TICK_MS
    }
    const usageShows = settings.usagePlace !== 'off' && ownReadings(await read($, usageAtom), settings).some(hasFigures)
    return settings.jobsPlace !== 'off' || isStripUp || usageShows ? SLOW_TICK_MS : null
  }

  /**
   * Moves the drawings' time to now and sets the clock's period for what shows now. The clock's own timer calls it,
   * so time moves whether or not a read finishes; a finished read calls it too, since what shows may have changed.
   */
  async function retime(): Promise<void> {
    const now = await $.clock.now()
    await update($, nowAtom, () => now)
    const ms = await cadence(now)
    if (ms === tickMs) return
    tick?.cancel()
    tickMs = ms
    tick = ms === null ? null : $.clock.every(ms, () => void retime().catch(() => undefined))
  }

  async function passUsage(): Promise<AccountUsage[]> {
    const settings = await settingsNow()
    let current = settings
    for (const account of settings.accounts) {
      if (!current.isOn || !current.accounts.some(a => a.name === account.name && a.home === account.home)) continue
      const held = await sharedRead<Limits>($, usageKey(account), settings.usageMinutes * 60_000, async () => {
        const ran = await readLimits($, account)
        if (!ran.ok) return { value: null, error: ran.problem }
        const limits = parseLimits(ran.stdout)
        if (!limits) return { value: null, error: 'codex-job usage gave no limits' }
        // An answer without figures (Codex did not answer, and no session file had any) is a failed read: the last
        // figures stay, with this as the error, and age into ? like any others.
        if (!limits.week && !limits.fiveHour) return { value: null, error: limits.error ?? `no figures (${limits.source})` }
        return { value: limits, error: null }
      })
      const now = await $.clock.now()
      current = await settingsNow()
      await update($, usageAtom, list =>
        // A reading is the account's only while its name and home are the ones set now.
        ownReadings(list, current).map(own => {
          if (own.name !== account.name || own.home !== account.home) return own
          // Never back to older figures: the store can answer an older reading (another session's, or one a failed
          // write left), and a session file's figures are as old as that file, however recently it was read. A held
          // reading from before the clock went back always gives way.
          const value = held.value
          const isNewer =
            value !== null &&
            (value.week !== null || value.fiveHour !== null) &&
            (own.limits === null ||
              own.readAt === null ||
              isAhead(own.readAt, now) ||
              figuresAt(value, held.valueAt) >= figuresAt(own.limits, own.readAt))
          return isNewer ? { ...own, limits: value, readAt: held.valueAt, error: held.error } : { ...own, error: held.error }
        }),
      )
    }
    await retime().catch(() => undefined)
    return read($, usageAtom)
  }

  /** One usage pass at a time: a call while one is under way gets that pass's readings, nothing is queued. */
  function readUsage(): Promise<AccountUsage[]> {
    usagePass ??= passUsage().finally(() => {
      usagePass = null
    })
    return usagePass
  }

  async function readOpenLines(): Promise<void> {
    await jobsLane.run(async () => {
      const source = await read($, sourceAtom)
      if (source) await readLines(source)
    })
    await retime().catch(() => undefined)
  }

  async function checkUsage(): Promise<void> {
    const settings = await settingsNow()
    if (settings.isOn && settings.usagePlace !== 'off') await readUsage()
  }

  schedule(0)
  $.clock.after(2_000, () => void checkUsage().catch(() => undefined))
  $.clock.every(USAGE_CHECK_MS, () => void checkUsage().catch(() => undefined))

  const soon = () => {
    wantsFresh = true
    schedule(300)
  }
  return {
    soon,
    sessionState: status => {
      isBusy = status === 'busy'
      soon()
    },
    usage: readUsage,
    lines: readOpenLines,
    problem: () => lastProblem,
  }
}
