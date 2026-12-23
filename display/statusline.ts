// The status line row: each job in a few words, fitted to the row, then Codex usage.
import type { Row } from './state'
import type { Settings } from './settings'
import { clockText, tokensText } from './format'

/** A run of text and how it is drawn: in the line's own color, dim, in the warning color, or as a question waiting. */
export type Segment = { text: string; tone: 'base' | 'dim' | 'warn' | 'ask' }

const JOB_GAP = ' · '
const PART_GAP = '   '

export const width = (segments: Segment[]) => segments.reduce((n, s) => n + s.text.length, 0)

/**
 * One job: `codex fix-login 4m 10s 37k`; a review shows its stage; an ended one `done`, `failed`, `stopped`. One that
 * waits for an answer says so and for how long, in place of its running time and tokens: `codex fix-login asks 2m 05s`.
 */
export function jobSegments(row: Row, settings: Settings, now: number): Segment[] {
  const segments: Segment[] = [{ text: row.family, tone: 'dim' }]
  if (row.outcome !== 'running') {
    const tone = row.outcome === 'failed' ? 'warn' : 'base'
    segments.push({ text: ` ${row.name} ${row.word}`, tone })
    return segments
  }
  if (row.asks) {
    const waited = settings.showTime ? ` ${clockText(now - row.asks.askedMs)}` : ''
    segments.push({ text: ` ${row.name}`, tone: 'base' }, { text: ` asks${waited}`, tone: 'ask' })
    return segments
  }
  const words = [row.name]
  if (settings.showTime) words.push(clockText(now - row.startedMs))
  if (row.stage !== null) {
    if (settings.showStage) words.push(row.stage)
  } else if (settings.showTokens && row.tokens !== null) {
    words.push(tokensText(row.tokens))
  }
  // A run that sealed its outcome says so, as in the strip: "finishing".
  if (row.word !== 'running') words.push(row.word)
  segments.push({ text: ` ${words.join(' ')}`, tone: 'base' })
  return segments
}

/** How many of the rows wait for an answer: "1 asks", "2 ask", or nothing. */
export function askingSegments(rows: Row[]): Segment[] {
  const asking = rows.filter(r => r.asks).length
  return asking === 0 ? [] : [{ text: asking === 1 ? '1 asks' : `${asking} ask`, tone: 'ask' }]
}

const totalText = (rows: Row[]) => `${rows.length} job${rows.length === 1 ? '' : 's'}`

/** "N jobs", in the warning color when one of them failed, and how many of them ask: "3 jobs, 1 asks", "1 job asks". */
function countSegments(rows: Row[]): Segment[] {
  const total: Segment = { text: totalText(rows), tone: rows.some(r => r.outcome === 'failed') ? 'warn' : 'base' }
  const asking = askingSegments(rows)
  if (asking.length === 0) return [total]
  if (rows.length === 1) return [total, { text: ' asks', tone: 'ask' }]
  return [total, { text: ', ', tone: 'base' }, ...asking]
}

/** "+N more" for the rows that did not fit, and how many of those ask, so that a question is never hidden. */
function moreSegments(hidden: Row[]): Segment[] {
  const more: Segment = { text: `${JOB_GAP}+${hidden.length} more`, tone: 'dim' }
  const asking = askingSegments(hidden)
  return asking.length === 0 ? [more] : [more, { text: ', ', tone: 'dim' }, ...asking]
}

/**
 * How current and whole the jobs shown are: `staleFor` when the last read is that old, `isRead` false when none came
 * yet, `unreadable` how many entries that read could not read (whoever's they are: they can't be told apart).
 */
export type Staleness = { staleFor: number | null; isRead: boolean; unreadable?: number }

const unreadableText = (count: number) => `${count} job${count === 1 ? '' : 's'} can't be read`

const CURRENT: Staleness = { staleFor: null, isRead: true }

/**
 * What a stale read says, dim: how long no update of the jobs came (or none yet). Honest, not an alarm: the jobs run
 * on, and the strip and /aresx say why.
 */
const staleText = (staleFor: number, isRead: boolean) => `no update${isRead ? '' : ' yet'} for ${clockText(staleFor)}`

/**
 * As many jobs as fit in `columns` beside the usage, then "+N more"; "N jobs" when not even one fits.
 * The usage keeps its room: it is the part that does not move. With `staleFor` (the jobs read is that old, or no
 * read came for that long) the jobs part says so first, even with no rows: what it shows is not current. Entries the
 * read could not read come before the jobs ("1 job unreadable"), even with no rows: "no jobs" would not be true.
 */
export function fitLine(rows: Row[], usage: Segment[], columns: number, settings: Settings, now: number, stale: Staleness = CURRENT): Segment[] {
  const room = columns - (usage.length > 0 ? width(usage) + PART_GAP.length : 0)
  const said = stale.staleFor === null ? null : staleText(stale.staleFor, stale.isRead)
  const lead: Segment[] = said === null ? [] : [{ text: `jobs: ${said}`, tone: 'dim' }]
  const head: Segment[] = said === null ? [] : [{ text: `${said}: `, tone: 'dim' }]
  const note: Segment[] = stale.unreadable ? [{ text: unreadableText(stale.unreadable), tone: 'dim' }] : []
  const noteGap: Segment[] = note.length > 0 ? [...note, { text: JOB_GAP, tone: 'dim' }] : []
  let jobs: Segment[] = []
  if (rows.length > 0) {
    const pieces = rows.map(r => jobSegments(r, settings, now))
    for (let shown = pieces.length; shown >= 1; shown -= 1) {
      const candidate: Segment[] = [...head, ...noteGap]
      pieces.slice(0, shown).forEach((piece, i) => {
        if (i > 0) candidate.push({ text: JOB_GAP, tone: 'dim' })
        candidate.push(...piece)
      })
      if (shown < pieces.length) candidate.push(...moreSegments(rows.slice(shown)))
      if (width(candidate) <= room) {
        jobs = candidate
        break
      }
    }
    if (jobs.length === 0) {
      const count = countSegments(rows)
      if (note.length > 0) jobs = [...head, ...noteGap, ...count]
      else jobs = said === null ? count : [...count, { text: ` (${said})`, tone: 'dim' }]
    }
  } else {
    jobs = note.length > 0 ? [...head, ...note] : lead
  }
  if (jobs.length === 0) return usage
  if (usage.length === 0) return jobs
  return [...jobs, { text: PART_GAP, tone: 'base' }, ...usage]
}

/**
 * The spot beside the prompt: "2 jobs", warning color when one failed in the last minute, "2 jobs, 1 asks" when one
 * waits for an answer; a dim "2 jobs?" when the read is stale, "2 jobs, 1 can't be read" when the read could not read
 * some.
 */
export function jobsCell(rows: Row[], stale: Staleness = CURRENT): Segment[] {
  if (stale.staleFor !== null) return [{ text: rows.length > 0 ? `${totalText(rows)}?` : 'jobs?', tone: 'dim' }]
  if (stale.unreadable) {
    if (rows.length === 0) return [{ text: unreadableText(stale.unreadable), tone: 'dim' }]
    const counted = countSegments(rows).map(s => (s.tone === 'ask' ? s : { ...s, tone: 'dim' as const }))
    return [...counted, { text: `, ${stale.unreadable} can't be read`, tone: 'dim' }]
  }
  return rows.length > 0 ? countSegments(rows) : []
}
