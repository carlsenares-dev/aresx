// The strip above the prompt: one row per job, a pressed row opens in place with its last output and its buttons.
import { atom, read, update } from 'claude-code'
import type { Color, ElementTable, EngineInterface, RenderSurface } from 'claude-code'
import type { Lines, Question, Row, Source, Strip } from './state'
import type { Settings } from './settings'
import { HIDDEN_STRIP } from './atoms'
import { listedRows } from './feed'
import { clockAt, clockText, tokensText } from './format'
import { openIn, openReport, sendAnswer, sendMessage, stopRow } from './actions'
import { QUESTION_ROWS, answerField, isLongerThan, isOfRow, numberOf, questionKey, questionOfField } from './question'

const stripAtom = atom({ plugin: 'aresx', key: 'strip' } as const, HIDDEN_STRIP)

/** How long a first press of Stop waits for the second. */
export const ARM_MS = 10_000

/** What waits for an answer is drawn in Claude Code's own color for what it asks: no alarm, but not to be overlooked. */
export const ASK_COLOR: Color = 'permission'

/** Cells left of an open row's lines, and those a question's frame takes. */
const BODY_INDENT = 6
const FRAME_CELLS = 2

/**
 * The answer being typed, and to which question: kept here and not in `$.state`, so that typing draws nothing. When
 * the question goes before the answer went out, the open row shows it as not sent.
 */
let draft: { source: string | null; question: string; text: string } | null = null
/** The questions this session answered or is answering: a second Enter, from a field drawn before, sends nothing. */
const answered = new Set<string>()

/** Takes the answer that was typed and not sent, when nothing will show it any more; null when there is none. */
export function takeUnsent(): { question: string; text: string } | null {
  const unsent = draft && !answered.has(draft.question) ? draft : null
  draft = null
  return unsent
}

/** What a first press of Stop arms: the row's run, so a second press never stops a run that started since. */
export const armedKey = (row: Row) => `${row.key}@${row.run ?? ''}`

/** Shown when the person asked for it, or, with "while jobs run", while a job runs that was not hidden. */
export function isStripShown(strip: Strip, rows: Row[], settings: Settings): boolean {
  if (strip.isShown) return true
  return settings.strip === 'while jobs run' && rows.some(r => r.outcome === 'running' && !strip.dismissed.includes(r.key))
}

export function showStrip($: EngineInterface, open: string | null): Promise<Strip> {
  return update($, stripAtom, s => ({ ...s, isShown: true, open: open ?? s.open, armed: null }))
}

/** Hides the strip; the jobs running now stay hidden under "while jobs run", a new one shows it again. */
export function hideStrip($: EngineInterface, rows: Row[]): Promise<Strip> {
  draft = null
  const running = rows.filter(r => r.outcome === 'running').map(r => r.key)
  return update($, stripAtom, s => ({ ...s, isShown: false, open: null, armed: null, typing: null, dismissed: running }))
}

/** Notes which question's answer field has the keys, if one has: the strip's focus moved to the element `key`. */
export async function noteFocus($: EngineInterface, key: string | undefined): Promise<void> {
  await noteTyping($, questionOfField(key))
}

async function noteTyping($: EngineInterface, typing: string | null): Promise<void> {
  if ((await read($, stripAtom)).typing !== typing) await update($, stripAtom, s => ({ ...s, typing }))
}

/** What the actions in the strip need besides `$`: the settings, a way to read again at once, the last read's failure. */
export type StripHelp = { settings: Settings; readLines: () => Promise<void>; readSoon: () => void; problem: () => string | null }

const ROLE: Record<Row['family'], string> = { codex: 'codex', claude: 'claude', review: 'review' }

function details(row: Row, now: number): string {
  const parts: string[] = []
  if (row.model) parts.push(row.model)
  parts.push(clockText((row.endedMs ?? now) - row.startedMs))
  if (row.stage) parts.push(row.stage)
  else if (row.tokens !== null && row.tokens > 0) parts.push(`${tokensText(row.tokens)} tokens`)
  return parts.join(' · ')
}

/**
 * The question the row waits with, unless this session has just answered it and no read has said so yet. Right after
 * an update, the row and the strip can still be the ones an earlier version kept, without `asks` or `typing`.
 */
const waitingQuestion = (row: Row, strip: Strip): Question | null =>
  row.asks && strip.answered !== questionKey(row, row.asks.number) ? row.asks : null

function scopeWords(settings: Settings): string {
  if (settings.which === 'this session') return "this session's jobs"
  if (settings.which === 'this folder') return "this folder's jobs"
  return 'all jobs'
}

function lastLines(row: Row, lines: Lines | null, source: Source | null): string[] {
  if (row.kind === 'review') {
    const shown = row.recent.slice(-4)
    return shown.length > 0 ? shown : [row.stageLong ?? row.word]
  }
  if (!lines || lines.key !== row.key || lines.run !== row.run || lines.source !== source?.id) return ['reading its output…']
  return lines.lines.length > 0 ? lines.lines : ['no output yet']
}

/**
 * What the strip draws: its rows as of `at`, which is `now` but for a stale read, whose time it then is (running
 * times stop there) while `staleFor` says how old it is; `isRead` false while no read has come. `source` is where the
 * rows were read: Send and Stop act in its job store, so on the job the row shows. `unreadable`: the entries the read
 * could not read, in the overview's words.
 */
type View = {
  rows: Row[]
  strip: Strip
  lines: Lines | null
  source: Source | null
  now: number
  at: number
  staleFor: number | null
  isRead: boolean
  unreadable: string[]
  /** The cells the strip is drawn in. */
  columns: number
  /** Whether the strip has the keys; true where the client does not say. */
  isFocused: boolean
}

export function drawStrip(ui: ElementTable, $: EngineInterface, view: View, help: StripHelp) {
  const { Box, Button, Input, Text } = ui
  const { rows, strip, lines, source, now, at, staleFor, isRead, unreadable, columns, isFocused } = view
  const store = source?.store ?? null
  const sourceId = source?.id ?? null
  const listed = listedRows(rows, strip.open)
  const nameWidth = Math.min(24, Math.max(8, ...listed.map(r => r.name.length + 2)))
  const say = (text: string) => $.ui.toast(text)

  const toggle = async (row: Row) => {
    draft = null
    await update($, stripAtom, s => ({ ...s, open: s.open === row.key ? null : row.key, armed: null, typing: null }))
    if (row.kind === 'job') await help.readLines()
  }

  const send = async (row: Row, text: string) => {
    const message = text.trim()
    if (!message) return
    const ran = await sendMessage($, store, row, message)
    say(ran.ok ? `Sent to ${row.name}.` : `Could not send to ${row.name}: ${ran.problem}`)
    await update($, stripAtom, s => ({ ...s, sent: s.sent + 1 }))
    help.readSoon()
  }

  /** Enter in a field that says "Close": it only lets the field go, though the script might still take the answer. */
  const close = async (question: string, text: string) => {
    if (text.trim()) draft = { source: sourceId, question, text: text.trim() }
    await update($, stripAtom, s => ({ ...s, typing: null }))
  }

  const answer = async (row: Row, question: string, text: string) => {
    const message = text.trim()
    if (!message || answered.has(question)) return
    const number = numberOf(question)
    draft = { source: sourceId, question, text: message }
    answered.add(question)
    const ran = await sendAnswer($, store, row, number, message)
    // The next question's answer may be typed by now: only what belongs to this one is dropped or put back.
    const isNewer = draft !== null && draft.question !== question
    if (ran.ok) {
      if (!isNewer) draft = null
      say(`Answered question ${number} of ${row.name}.`)
      await update($, stripAtom, s => ({
        ...s,
        typing: s.typing === question ? null : s.typing,
        refused: s.refused?.question === question ? null : s.refused,
        answered: question,
      }))
    } else {
      // Refused (answered elsewhere, out of time, the run ended): the script says which. What was typed stays: in the
      // field while that is there, else as not sent in the row, or here once another answer has its place.
      answered.delete(question)
      const why = ran.problem?.replace(/^(codex|claude)-job: /, '')
      say(`Could not answer ${row.name}: ${why}${isNewer ? ` · Not sent: ${message}` : ''}`)
      if (!isNewer) await update($, stripAtom, s => ({ ...s, refused: { question, text: message, tries: (s.refused?.tries ?? 0) + 1 } }))
    }
    help.readSoon()
  }

  const stop = async (row: Row) => {
    const pressedAt = await $.clock.now()
    const armed = armedKey(row)
    const strip = await update($, stripAtom, s =>
      s.armed === armed && pressedAt - s.armedAt < ARM_MS
        ? { ...s, armed: null }
        : { ...s, armed, armedAt: pressedAt },
    )
    if (strip.armed === armed) return
    const ran = await stopRow($, store, row)
    say(ran.ok ? `Stopping ${row.name}.` : `Could not stop ${row.name}: ${ran.problem}`)
    help.readSoon()
  }

  const report = async (row: Row) => {
    const ran = await openReport($, row)
    if (!ran.ok) say(`Could not open the report of ${row.name}: ${ran.problem}`)
  }

  const open = async (row: Row, surface: RenderSurface) => {
    say(await openIn($, row, help.settings, surface))
  }

  /** The field that answers a question. The question is in its key, so what is typed never answers another one. */
  const drawField = (row: Row, question: string, isWaiting: boolean) => {
    const refused = strip.refused?.question === question ? strip.refused : null
    return (
      <Input
        key={answerField(question, refused?.tries)}
        label="Answer"
        value={refused?.text}
        placeholder={isWaiting ? `your answer to question ${numberOf(question)}` : 'Enter closes this field'}
        submitLabel={isWaiting ? 'Answer' : 'Close'}
        onInput={async value => {
          draft = value.trim() ? { source: sourceId, question, text: value } : null
          await noteTyping($, question)
        }}
        onSubmit={value => (isWaiting ? answer(row, question, value) : close(question, value))}
      />
    )
  }

  /** The question a row waits with, in full or shortened, and the field that answers it. */
  const drawQuestion = (row: Row, question: Question) => {
    const { number, text, count, expiresMs } = question
    const key = questionKey(row, number)
    const isLong = isLongerThan(text, Math.max(20, columns - BODY_INDENT - FRAME_CELLS), QUESTION_ROWS)
    const isWhole = strip.whole === key
    const until = `waits for an answer until ${clockAt(expiresMs, now)}`
    const others = count > 1 ? ` · ${count - 1} more after it` : ''
    return (
      <Box key={`asks-${row.key}`} flexDirection="column">
        <Text>
          <Text color={ASK_COLOR}>{`Question ${number}`}</Text>
          <Text dimColor>{` · ${until}${others}`}</Text>
        </Text>
        <Box borderStyle="quote" borderColor={ASK_COLOR}>
          <Text wrap="wrap" maxLines={isLong && !isWhole ? QUESTION_ROWS : undefined}>{text}</Text>
        </Box>
        {isLong && (
          <Button
            key={`whole-${row.key}`}
            label={isWhole ? 'Shorten the question' : 'Show the whole question'}
            dimColor
            onPress={() => update($, stripAtom, s => ({ ...s, whole: isWhole ? null : key }))}
          />
        )}
        {drawField(row, key, true)}
      </Box>
    )
  }

  /**
   * What is left of a question that no longer waits (answered elsewhere, out of time, its run ended): its field while
   * that has the keys, then the answer that was typed and not sent, until the row is closed or another is typed.
   */
  const drawGone = (row: Row, waiting: string | null) => {
    const held = isFocused && strip.typing && isOfRow(strip.typing, row) ? strip.typing : null
    if (held !== null && held !== waiting && held !== strip.answered) {
      return (
        <Box key={`gone-${row.key}`} flexDirection="column">
          <Text>{`Question ${numberOf(held)} no longer waits for an answer.`}</Text>
          {drawField(row, held, false)}
        </Box>
      )
    }
    if (!draft || draft.source !== sourceId || !isOfRow(draft.question, row) || draft.question === waiting) return null
    return (
      <Text wrap="wrap" maxLines={QUESTION_ROWS}>
        {`Question ${numberOf(draft.question)} no longer waits for an answer. Not sent: ${draft.text}`}
      </Text>
    )
  }

  const problem = help.problem()
  return (
    <Box flexDirection="column">
      {staleFor !== null && (
        <Text color="warning" wrap="truncate">
          {isRead
            ? `No update of the jobs for ${clockText(staleFor)}${problem ? ` (${problem})` : ''}: this is how they stood then.`
            : `No jobs read yet, for ${clockText(staleFor)}${problem ? ` (${problem})` : ''}.`}
        </Text>
      )}
      {source?.problem && <Text color="warning">{`Jobs are not read: ${source.problem}`}</Text>}
      {!isRead && staleFor === null && !source?.problem && <Text dimColor>Reading the jobs…</Text>}
      {unreadable.length > 0 && (
        <Text color="warning" wrap="truncate">
          {`${unreadable.length} job${unreadable.length === 1 ? '' : 's'} can't be read: ${unreadable.join('; ')}`}
        </Text>
      )}
      {isRead && listed.length === 0 && unreadable.length === 0 && (
        <Text dimColor>{`No jobs ran in the last 30 minutes (${scopeWords(help.settings)}).`}</Text>
      )}
      {listed.map(row => {
        const isOpen = strip.open === row.key
        const isArmed = strip.armed === armedKey(row) && now - strip.armedAt < ARM_MS
        const isBad = row.outcome === 'failed'
        const question = waitingQuestion(row, strip)
        const isAnswered = !!row.asks && !question
        return (
          <Box key={`row-${row.key}`} flexDirection="column">
            <Button key={`open-${row.key}`} dimColor={row.outcome !== 'running'} onPress={() => toggle(row)}>
              {`${isOpen ? '▾' : '▸'} ${ROLE[row.family].padEnd(7)}${row.name.padEnd(nameWidth)}`}
              <Text dimColor>{`${details(row, at)} · `}</Text>
              {question ? (
                <Text color={ASK_COLOR}>{`asks · waiting ${clockText(at - question.askedMs)}`}</Text>
              ) : (
                <Text color={isBad ? 'warning' : undefined} dimColor={!isBad}>{row.word}</Text>
              )}
            </Button>
            {isOpen && (
              <Box key={`body-${row.key}`} flexDirection="column" paddingLeft={6}>
                {lastLines(row, lines, source).map(line => (
                  <Text dimColor wrap="truncate">{line}</Text>
                ))}
                {row.error && row.outcome !== 'running' && <Text color="warning" wrap="truncate">{`error: ${row.error}`}</Text>}
                {drawGone(row, question && questionKey(row, question.number))}
                {isAnswered && <Text dimColor>{`Question ${row.asks!.number} is answered.`}</Text>}
                {question && drawQuestion(row, question)}
                {row.outcome === 'running' ? (
                  // A run that sealed its outcome ("finishing") takes neither a message nor a stop.
                  row.canAct && (
                    <Box key={`act-${row.key}`} gap="sm">
                      {row.kind === 'job' && (
                        <Input
                          // The run is in the key: a draft never carries over to a run that started since.
                          key={`send-${armedKey(row)}-${strip.sent}`}
                          label="Send"
                          placeholder={question ? 'a message to the job (it answers no question)' : 'a message to the job'}
                          submitLabel="Send"
                          onSubmit={value => send(row, value)}
                        />
                      )}
                      <Button key={`stop-${row.key}`} label={isArmed ? 'Stop? press again' : 'Stop'} dimColor={!isArmed} onPress={() => stop(row)} />
                    </Box>
                  )
                ) : (
                  <Box key={`act-${row.key}`} gap="sm">
                    {row.report && <Button key={`report-${row.key}`} label="Report" dimColor onPress={() => report(row)} />}
                    {row.resume && (
                      <Button
                        key={`resume-${row.key}`}
                        label={`Open in ${row.family === 'claude' ? 'Claude' : 'Codex'}`}
                        dimColor
                        onPress={e => open(row, e.surface)}
                      />
                    )}
                  </Box>
                )}
              </Box>
            )}
          </Box>
        )
      })}
      {rows.length > listed.length && <Text dimColor>{`+${rows.length - listed.length} more`}</Text>}
      <Box key="foot" gap="sm">
        <Text dimColor>{`aresx · ${scopeWords(help.settings)} · press one to open it`}</Text>
        <Button key="hide" label="Hide" dimColor onPress={() => hideStrip($, rows)} />
      </Box>
    </Box>
  )
}
