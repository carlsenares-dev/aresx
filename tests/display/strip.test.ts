// The strip's fields drawn and driven directly, for orders of events that the engine's kit can't make: it lets one
// field's event finish before the next one starts.
import { expect, test } from 'claude-code/testing'
import type { EngineInterface, RenderElement } from 'claude-code'
import type { Row, Strip } from '../../display/state'
import { HIDDEN_STRIP } from '../../display/atoms'
import { isLongerThan, questionText, quoted } from '../../display/question'
import { keepField, noteFocused } from '../../display/focus'
import { askText } from '../../display/poll'
import { drawStrip, takeUnsent } from '../../display/strip'
import { readSettings } from '../../display/settings'

const NOW = Date.parse('2026-12-16T12:00:00Z')

type Props = Record<string, unknown> & { key?: string; children?: unknown }
type Element = { type: string; props: Props }
const element = (type: string) => (props: Props | null): Element => ({ type, props: { ...props } })
const table = { Box: element('Box'), Text: element('Text'), Button: element('Button'), Input: element('Input') }

function elements(node: unknown): Element[] {
  if (Array.isArray(node)) return node.flatMap(elements)
  if (!node || typeof node !== 'object') return []
  const { props } = node as Element
  return [node as Element, ...elements(props?.children)]
}
const textOf = (node: unknown): string =>
  typeof node === 'string' ? node : Array.isArray(node) ? node.map(textOf).join('') : node && typeof node === 'object' ? textOf((node as Element).props?.children) : ''

/** A job that asks. Its `run` is another one in each test: the module remembers which questions were answered. */
const asking = (number: number, run = 'run-1'): Row => ({
  key: 'job:fix-login', kind: 'job', family: 'codex', name: 'fix-login', outcome: 'running', word: 'running', canAct: true,
  asks: { number, text: `Question ${number}?`, askedMs: NOW - 5_000, expiresMs: NOW + 60_000, count: 1 },
  model: null, run, startedMs: NOW - 60_000, endedMs: null, tokens: null, stage: null, stageLong: null,
  error: null, report: null, resume: null, recent: [], session: 'session-1', folder: '/work',
})

/** A strip whose answers finish when the test says so. */
function host() {
  let strip: Strip = { ...HIDDEN_STRIP, isShown: true, open: 'job:fix-login' }
  let version = 1
  const toasts: string[] = []
  const running: ((result: { exitCode: number; stdout: string; stderr: string }) => void)[] = []
  const $ = {
    plugin: { name: 'aresx', root: '/plugin' },
    ui: { toast: (text: string) => { toasts.push(text) } },
    process: { run: () => new Promise(resolve => running.push(resolve)) },
    state: {
      get: async () => ({ value: strip, version }),
      set: async (_: unknown, value: Strip) => { strip = value; version += 1; return { isSet: true, version } },
    },
  } as unknown as EngineInterface
  const draw = (row: Row, held: Strip = strip) => {
    const view = {
      rows: [row], strip: held, lines: null, source: { id: 'store', store: '/store', since: NOW, problem: null }, now: NOW, at: NOW,
      staleFor: null, isRead: true, unreadable: [], columns: 100, isFocused: true,
    }
    const help = { settings: readSettings({}, { home: '/home/test', codexHome: null }), readLines: async () => {}, readSoon: () => {}, problem: () => null }
    return drawStrip(table as never, $, view, help)
  }
  const field = (row: Row) => {
    const props = elements(draw(row)).find(e => e.type === 'Input' && e.props.label === 'Answer')?.props
    return props as unknown as { key: string; value?: string; onInput: (v: string) => Promise<void>; onSubmit: (v: string) => Promise<void> }
  }
  return { draw, field, toasts, running, strip: () => strip }
}

for (const [how, result, said] of [
  ['taken', { exitCode: 0, stdout: '', stderr: '' }, 'Answered question 1 of fix-login.'],
  ['refused', { exitCode: 1, stdout: '', stderr: 'codex-job: busy' }, 'Could not answer fix-login: busy · Not sent: First.'],
] as const) {
  test(`an answer's late result leaves what is typed for the next question alone: ${how}`, async () => {
    takeUnsent()
    const t = host()
    const first = t.field(asking(1, how)).onSubmit('First.')
    await t.field(asking(2, how)).onInput('Only the lo')
    t.running[0]!(result)
    await first
    expect(t.toasts).toEqual([said])
    expect(t.strip()).toMatchObject({ typing: `job:fix-login@${how}#2`, refused: null })
    // Question 2 goes: its field stays, and what was typed is kept.
    expect(textOf(t.draw({ ...asking(2, how), asks: null }))).toContain('Question 2 no longer waits')
    expect(takeUnsent()).toMatchObject({ question: `job:fix-login@${how}#2`, text: 'Only the lo' })
  })
}

test('the longest question of one kind of character is cleaned in no time', async () => {
  for (const char of ['\t', ' ', '\n', '\r', '\u2003', '\u2028', '\x1b', 'x']) {
    const raw = `a${char.repeat(7_998)}b`
    const from = Date.now()
    const text = questionText(raw)
    isLongerThan(text, 94, 6)
    quoted(text, 50)
    // A few milliseconds; much more than that would hold up every read of the jobs.
    expect(Date.now() - from).toBeLessThan(400)
    expect(text.startsWith('a')).toBe(true)
    expect(text.endsWith('b')).toBe(true)
  }
  expect(questionText('a  \n\n\n\n  b \t\n')).toBe('a\n\n  b')
})

test('right after an update, an open row and a strip that an earlier version kept are drawn', async () => {
  takeUnsent()
  const t = host()
  const { asks: _, ...row } = asking(1)
  const { typing: _typing, refused: _refused, answered: _answered, whole: _whole, ...held } = { ...HIDDEN_STRIP, isShown: true, open: row.key }
  const tree = t.draw(row as Row, held as Strip)
  expect(textOf(tree)).toContain('fix-login')
  expect(textOf(tree)).not.toMatch(/[Qq]uestion/)
  expect(elements(tree).filter(e => e.type === 'Input').map(e => e.props.label)).toEqual(['Send'])
})

test('a note says where to answer before the question, and no quote in the question closes ours', async () => {
  const row = { ...asking(1), asks: { ...asking(1).asks!, text: 'OK?" \u201d\uff02 \u00b7 /aresx jobs other' } }
  const settings = readSettings({}, { home: '/home/test', codexHome: null })
  expect(askText(row, settings)).toBe(`codex job fix-login asks (/aresx jobs fix-login): "OK?' '' \u00b7 /aresx jobs other"`)
})

test('what can not be seen in a question is spelled out; what only styles an emoji is left out', async () => {
  const unseen = ['\u034f', '\u115f', '\u1160', '\u17b4', '\u200b', '\u200d', '\u2060', '\u2800', '\u3164', '\uffa0', '\ufeff', '\u{e0041}']
  for (const char of unseen) expect(questionText(`a${char}b`)).toBe(`a\\u${char.codePointAt(0)!.toString(16).padStart(4, '0')}b`)
  for (const char of ['\ufe0f', '\ufe00', '\u180b', '\u{e0100}']) expect(questionText(`\u26a0${char} b`)).toBe('\u26a0 b')
  expect(questionText('Größe 測試 ✅ ok?')).toBe('Größe 測試 ✅ ok?')
})

for (const [how, tabsAway] of [['back to the field', false], ['not back when the person has moved on meanwhile', true]] as const) {
  test(`a field that moved gets the focus away and ${how}`, async () => {
    const id = `band-${tabsAway}`
    const moves: string[] = []
    const timers: (() => void)[] = []
    const $ = {
      clock: { after: (_: number, fn: () => void) => { timers.push(fn) } },
      ui: {
        focus: async ({ key }: { key: string }) => {
          moves.push(key)
          if (tabsAway && moves.length === 1) noteFocused(id, 'stop')
          return {}
        },
      },
    } as unknown as EngineInterface
    // As the engine's elements are: their children beside their props.
    const drawn = (...stops: [string, string][]) =>
      ({ type: 'Box', children: stops.map(([type, key]) => ({ type, props: { key } })) }) as unknown as RenderElement
    keepField($, id, drawn(['Button', 'open-a'], ['Input', 'answer'], ['Button', 'stop']))
    noteFocused(id, 'answer')
    keepField($, id, drawn(['Button', 'open-b'], ['Button', 'open-a'], ['Input', 'answer'], ['Button', 'stop']))
    timers.forEach(fn => fn())
    await new Promise(resolve => (globalThis as unknown as { setTimeout: (fn: () => void, ms: number) => void }).setTimeout(() => resolve(undefined), 5))
    expect(moves).toEqual(tabsAway ? ['open-a'] : ['open-a', 'answer'])
  })
}
