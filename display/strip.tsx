// The strip above the prompt: one row per job, a pressed row opens in place with its last output and its buttons.
import { atom, update } from 'claude-code'
import type { ElementTable, EngineInterface, RenderSurface } from 'claude-code'
import type { Lines, Row, Source, Strip } from './state'
import type { Settings } from './settings'
import { HIDDEN_STRIP } from './atoms'
import { listedRows } from './feed'
import { clockText, tokensText } from './format'
import { openIn, openReport, sendMessage, stopRow } from './actions'

const stripAtom = atom({ plugin: 'aresx', key: 'strip' } as const, HIDDEN_STRIP)

/** How long a first press of Stop waits for the second. */
export const ARM_MS = 10_000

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
  const running = rows.filter(r => r.outcome === 'running').map(r => r.key)
  return update($, stripAtom, s => ({ ...s, isShown: false, open: null, armed: null, dismissed: running }))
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
}

export function drawStrip(ui: ElementTable, $: EngineInterface, view: View, help: StripHelp) {
  const { Box, Button, Input, Text } = ui
  const { rows, strip, lines, source, now, at, staleFor, isRead, unreadable } = view
  const store = source?.store ?? null
  const listed = listedRows(rows, strip.open)
  const nameWidth = Math.min(24, Math.max(8, ...listed.map(r => r.name.length + 2)))
  const say = (text: string) => $.ui.toast(text)

  const toggle = async (row: Row) => {
    await update($, stripAtom, s => ({ ...s, open: s.open === row.key ? null : row.key, armed: null }))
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
        return (
          <Box key={`row-${row.key}`} flexDirection="column">
            <Button key={`open-${row.key}`} dimColor={row.outcome !== 'running'} onPress={() => toggle(row)}>
              {`${isOpen ? '▾' : '▸'} ${ROLE[row.family].padEnd(7)}${row.name.padEnd(nameWidth)}`}
              <Text dimColor>{`${details(row, at)} · `}</Text>
              <Text color={isBad ? 'warning' : undefined} dimColor={!isBad}>{row.word}</Text>
            </Button>
            {isOpen && (
              <Box key={`body-${row.key}`} flexDirection="column" paddingLeft={6}>
                {lastLines(row, lines, source).map(line => (
                  <Text dimColor wrap="truncate">{line}</Text>
                ))}
                {row.error && row.outcome !== 'running' && <Text color="warning" wrap="truncate">{`error: ${row.error}`}</Text>}
                {row.outcome === 'running' ? (
                  // A run that sealed its outcome ("finishing") takes neither a message nor a stop.
                  row.canAct && (
                    <Box key={`act-${row.key}`} gap="sm">
                      {row.kind === 'job' && (
                        <Input
                          // The run is in the key: a draft never carries over to a run that started since.
                          key={`send-${armedKey(row)}-${strip.sent}`}
                          label="Send"
                          placeholder="a message to the job"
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
