// The jobs display, driven through the engine with made-up jobs, accounts and sessions.
import { expect, mock, test } from 'claude-code/testing'
import type { ClientKeyEvent, CommandSpec, JsonValue, On } from 'claude-code'
import type { Engine, MockClock, Mounted } from 'claude-code/testing'
import MenuClient, { isMenuKey, type MenuLine, type MenuView } from '../../display/menu'
import type { Panel } from '../../display/state'

const T0 = Date.parse('2026-12-16T12:00:00Z')
const iso = (ms: number) => new Date(ms).toISOString()

type Json = Record<string, unknown>

function job(label: string, over: Json = {}): Json {
  const started = (over.started as string | undefined) ?? iso(T0 - 248_000)
  const tokens = over.tokens ?? { input: 30_000, cached: 0, output: 7_000, reasoning: 0 }
  return {
    label,
    agent: 'codex',
    lead: 'example',
    state: 'running',
    model: 'gpt-test',
    effort: 'low',
    sandbox: 'workspace-write',
    started,
    last_activity: iso(T0),
    quiet: false,
    tokens,
    run: 1,
    run_key: `${label}-1`,
    run_started: started,
    run_tokens: tokens,
    ended: null,
    error: null,
    worktree: '/work',
    caller: { claude_session: 'session-1' },
    report: null,
    resume: null,
    review: null,
    ...over,
  }
}

function review(id: string, over: Json = {}): Json {
  return {
    version: 1,
    id,
    name: 'toy',
    repo: '/work',
    what: 'main..HEAD',
    folder: '/state/run',
    lead: 'example',
    caller: { claude_session: 'session-1' },
    started: iso(T0 - 718_000),
    ended: null,
    state: 'running',
    phase: 'checking',
    finders: { total: 2, done: 2 },
    checks: { total: 6, done: 3 },
    report: null,
    recent: ['v1: CONFIRMED', 'v2: REFUTED', 'v3: CONFIRMED'],
    ...over,
  }
}

const limits = (week: number, five: number, over: { weekResets?: number; source?: string; ageSeconds?: number } = {}) =>
  JSON.stringify({
    version: 2,
    limits: {
      five_hour: { used_percent: five, resets_at: T0 / 1000 + 3_600 },
      weekly: { used_percent: week, resets_at: (over.weekResets ?? T0 + 3 * 86_400_000) / 1000 },
      source: over.source ?? 'app-server',
      age_seconds: over.ageSeconds ?? 0,
      error: over.source ? 'Codex timed out' : null,
    },
  })

type Command = { name: string; description: string; source: 'builtin' | 'plugin' | 'user' | 'mcp'; plugin?: string }

type World = {
  jobs: Json[]
  reviews: Json[]
  /** Usage by Codex home. */
  usage: Record<string, string>
  /** The commands other plugins and the person hold: a registration naming one as an alias is refused. */
  commands: Command[]
  /** Commands a plugin beneath registers while the session starts. */
  registersAtStart?: Command[]
  /** Variables beside HOME; a test may change them while it runs. */
  env?: Record<string, string>
  /** What the shared store holds at the start (another session's reads). */
  store?: Record<string, unknown>
  /** Overview reads fail while this is set. */
  overviewFails?: boolean
  /** How long an overview read takes, on the test's clock. */
  overviewMs?: number
  /** Other job stores, by the ARESX_JOBS_DIR an overview runs with: their jobs, or 'fails'. Any other store has `jobs`. */
  stores?: Record<string, { jobs: Json[] } | 'fails'>
  /** Writing a jobs read to the shared store (not a claim) fails while this is set. */
  publishFails?: boolean
  /** How long a usage read takes, on the test's clock. */
  usageMs?: number
  /** What the overview names as unreadable. */
  errors?: string[]
  /**
   * The folders in the home folder (full paths) and the ones that hold a Codex sign-in (auth.json): without them,
   * the home folder can't be listed and nothing is found.
   */
  fs?: { dirs: string[]; signedIn: string[] }
  /** How an opened pane fares: placed, or not placed for this reason. Without it, opening a pane fails. */
  panes?: { isPlaced: true } | { isPlaced: false; reason: string }
  /** A `/config` write from the panel is refused with this reason. */
  configDeny?: string
  savedAs?: string
  answers?: (string | null)[]
  beforeSave?: () => Promise<void>
  /** A job's log, as read at the launch of each log read, and how long a log read takes. */
  log?: string
  logMs?: number
  /** An `answer` command is refused with this line, and ends only once this is settled. */
  answerFails?: string
  answerArrives?: Promise<unknown>
}

type Seen = {
  ran: string[][]
  envs: (Record<string, string> | undefined)[]
  toasts: string[]
  /** Each command registration, with the aliases it asked for. */
  specs: CommandSpec[]
  /** The conversation and folder the session holds: a load or a folder change moves them. */
  place: { id: string; cwd: string }
  /** The panes opened and closed, and the settings written through `$.config.set`. */
  opens: Json[]
  closes: string[]
  questions: string[][]
  configSets: { key: string; value: unknown }[]
  /** The elements the plugin moved the focus to. */
  moves: (string | undefined)[]
}

const LOG = [
  { type: 'turn_started', turn: 1 },
  { type: 'agent', turn: 1, text: 'Looking at the login form.' },
  { type: 'command', turn: 1, command: 'npm test', exit_code: 1 },
  { type: 'files', turn: 1, paths: ['/work/src/login.ts'] },
  { type: 'agent', turn: 1, text: 'One test still fails.' },
]
  .map(e => JSON.stringify(e))
  .join('\n')

/**
 * The shared store, as `mock.store` keeps it, with versions for claims; and a write of a jobs read (not a claim)
 * that fails while `world.publishFails` is set, as a store over its size would.
 */
function memoryStore(on: On, world: World): void {
  let last = 0
  const entries = new Map<string, { value: unknown; version: number }>()
  for (const [key, value] of Object.entries(world.store ?? {})) entries.set(key, { value, version: ++last })
  const copy = (value: unknown) => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)))
  on('store.get', (_, e) => {
    const entry = entries.get(e.key)
    return e.isVersioned ? { value: copy(entry?.value), version: entry?.version ?? 0 } : { value: copy(entry?.value) }
  })
  on('store.set', (_, e) => {
    const standing = entries.get(e.key)?.version ?? 0
    if (e.ifVersion !== undefined && e.ifVersion !== standing) return { value: { isSet: false, version: standing } }
    if (e.ifVersion === undefined && world.publishFails && e.key.startsWith('feed:')) throw new Error('the store is full')
    entries.set(e.key, { value: copy(e.value), version: ++last })
    return { value: e.ifVersion === undefined ? undefined : { isSet: true, version: last } }
  })
  on('store.keys', () => ({ value: [...entries.keys()] }))
}

/** The engine beneath the plugin: the scripts it runs, the session, commands, toasts, store, clock, environment. */
async function start($: Engine, on: On, world: World): Promise<{ clock: MockClock; seen: Seen }> {
  const seen: Seen = { ran: [], envs: [], toasts: [], specs: [], place: { id: 'session-1', cwd: '/work' }, opens: [], closes: [], questions: [], configSets: [], moves: [] }
  const clock = mock.clock(on, { now: T0 })
  on('process.run', async (_, e) => {
    seen.ran.push([...e.argv])
    seen.envs.push(e.init?.env)
    const argv = e.argv
    let stdout = ''
    let stderr = ''
    if (argv.includes('overview')) {
      if (world.overviewMs) await clock.sleep(world.overviewMs)
      const other = world.stores?.[e.init?.env?.ARESX_JOBS_DIR ?? '']
      if (world.overviewFails || other === 'fails') stderr = 'the job store is locked'
      else {
        const jobs = other?.jobs ?? world.jobs
        stdout = JSON.stringify({ version: 1, now: iso(T0), within: 1800, jobs, reviews: world.reviews, errors: world.errors ?? [] })
      }
    } else if (argv.includes('usage')) {
      if (world.usageMs) await clock.sleep(world.usageMs)
      stdout = world.usage[e.init?.env?.CODEX_HOME ?? ''] ?? ''
      if (!stdout) stderr = 'no such account'
    } else if (argv.includes('logs')) {
      // The log as it stands when the read starts, however long the read takes.
      stdout = world.log ?? LOG
      if (world.logMs) await clock.sleep(world.logMs)
    } else if (argv.includes('answer')) {
      await world.answerArrives
      stderr = world.answerFails ?? ''
    }
    const exitCode = stderr ? 1 : 0
    return { value: { exitCode, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('session.id', () => ({ value: seen.place.id }))
  on('session.cwd', () => ({ value: seen.place.cwd }))
  on('classic.CwdChanged', () => ({}))
  on('command.register', (_, e) => {
    // As Claude Code does: an alias another command holds refuses the whole registration.
    const held = (e.aliases ?? []).find(alias => world.commands.some(c => c.name === alias))
    if (held) throw new Error(`/${held} is another command's`)
    seen.specs.push({ ...e, aliases: [...(e.aliases ?? [])] })
    return { value: { command: e.name } }
  })
  on('ui.toast', (_, e) => {
    seen.toasts.push(e.text)
    return { value: undefined }
  })
  on('ui.copy', () => ({ value: { isCopied: true } }))
  on('ui.focus', { plugin: '*' }, (_, e) => {
    if (e.origin.kind === 'plugin') seen.moves.push(e.element)
    return {}
  })
  on('command.list', () => ({ value: world.commands.map(c => ({ ...c })) }))
  on('session.start', (_, e) => {
    world.commands.push(...(world.registersAtStart ?? []))
    return { cwd: e.cwd }
  })
  memoryStore(on, world)
  if (world.fs) {
    const fs = world.fs
    on('fs.list', (_, e) => ({
      value: fs.dirs
        .filter(dir => dir.slice(0, dir.lastIndexOf('/')) === e.path)
        .map(dir => ({ name: dir.slice(dir.lastIndexOf('/') + 1), kind: 'dir' as const, size: 0, mtimeMs: 0, isLink: false })),
    }))
    on('fs.exists', (_, e) => ({ value: fs.dirs.includes(e.path) || fs.signedIn.some(folder => `${folder}/auth.json` === e.path) }))
  }
  if (world.panes) {
    const panes = world.panes
    on('ui.open', (_, e) => {
      seen.opens.push({ ...e })
      return { value: panes }
    })
    on('ui.close', (_, e) => {
      seen.closes.push(e.id)
      return { value: undefined }
    })
  }
  on('tool.call', { tool: 'AskUserQuestion' }, (_, e) => {
    const { questions } = e as unknown as { questions: { question: string; options: { label: string }[] }[] }
    const question = questions[0]!
    seen.questions.push(question.options.map(o => o.label))
    const answer = world.answers?.shift()
    return answer == null ? { deny: 'dismissed' } : { result: { questions, answers: { [question.question]: answer } } }
  })
  on('config.set', async (_, e) => {
    await world.beforeSave?.()
    seen.configSets.push({ key: e.key, value: e.value })
    return world.configDeny ? { deny: world.configDeny } : { value: world.savedAs ?? e.value }
  })
  // The environment as it is at each read: a test may change world.env (another job store).
  const env: Record<string, string> = { HOME: '/home/test', ...world.env }
  world.env = env
  on('env.get', (_, e) => ({ value: env[e.name] }))
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  // The first jobs read, then the first usage read.
  await clock.settle()
  await clock.advance(2_500)
  return { clock, seen }
}

/**
 * What the session held before a reload: `$.state` values an earlier load of the plugin wrote, answered until the
 * plugin writes its own.
 */
function heldState(on: On, held: Record<string, unknown>): void {
  on('state.get', async (_, e, next) => {
    const answer = await next(e)
    const key = (e as { key: string }).key
    if (e.plugin !== 'aresx' || !(key in held) || (answer.value?.version ?? 0) !== 0) return answer
    return { value: { value: held[key], version: 0 } }
  })
}

const run = async ($: Engine, args = '', command = 'aresx') => {
  const result = await $.command.run({
    command,
    args,
    origin: { kind: 'composer' },
    presentation: { isFullscreen: false, columns: 120 },
  })
  return result.text ?? ''
}

const statusLine = (columns: number, text: string | null = 'my own line') =>
  ({
    plugin: 'aresx',
    surface: 'terminal',
    component: 'StatusLine',
    props: { text, isManaged: false, isWorking: false, maxRows: 3, columns },
  }) as const

const strip = {
  plugin: 'aresx',
  surface: 'terminal',
  component: 'AbovePrompt',
  requestId: 'band',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 20,
    bodyColumns: 100,
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
} as const

type Piece = { text: string; color?: unknown; dim: boolean }

/** The drawn row's runs of text with the color each is drawn in. */
function pieces(node: unknown, inherited: { color?: unknown; dim: boolean } = { dim: false }): Piece[] {
  if (typeof node === 'string') return node ? [{ text: node, ...inherited }] : []
  if (typeof node !== 'object' || node === null) return []
  const element = node as { type?: string; props?: Json; children?: unknown[] }
  const props = element.props ?? {}
  const style =
    element.type === 'Text'
      ? { color: props.color ?? inherited.color, dim: props.dimColor === true || inherited.dim }
      : inherited
  const children = element.children ?? (props.children as unknown[] | undefined) ?? []
  return (Array.isArray(children) ? children : [children]).flatMap(child => pieces(child, style))
}

/** Our row: the last Text row of the status line (the person's own line comes first). */
async function ourLine($: Engine, columns: number): Promise<{ text: string; parts: Piece[] }> {
  const ui = await $.ui.mount(statusLine(columns))
  const texts = await ui.findAll({ type: 'Text' })
  const own = texts.filter(t => !t.text.includes('my own line'))
  const longest = own.reduce((a, b) => (b.text.length > a.text.length ? b : a), own[0]!)
  const parts = pieces(longest)
  await ui.unmount()
  return { text: longest.text, parts }
}

const partOf = (parts: Piece[], text: string) => parts.find(p => p.text.includes(text))

const RUNNING = [job('fix-login')]
const REVIEWING = [review('rv-toy-1')]

/** The settings menu in the whole window (the fullscreen layout), as /aresx settings opens it. */
const fullPane = {
  plugin: 'aresx',
  surface: 'terminal',
  component: 'Pane',
  requestId: 'aresx-settings',
  viewport: { columns: 120, rows: 40, isFullscreen: true },
  props: { title: 'aresx settings', isFocused: true, bodyColumns: 120, placement: 'full', scroll: { offset: 0, bodyRows: 39 }, view: {} },
} as const

/** The same off the fullscreen layout: the tallest inline seat, framed by the engine. */
const inlinePane = {
  ...fullPane,
  viewport: { columns: 120, rows: 40, isFullscreen: false },
  props: { ...fullPane.props, bodyColumns: 116, placement: 'inline', scroll: { offset: 0, bodyRows: 30 } },
} as const

const paneWorld = (): World => ({ jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })

type Menu = Mounted<'terminal', 'Pane'>

/** What the menu's surface module was handed to draw: its rows, cursor, note and keys. */
async function menuOf(ui: Menu): Promise<MenuView> {
  const client = await ui.find({ type: 'Client', key: 'menu' })
  expect(client).toBeDefined()
  return client!.props.props as MenuView
}

type Row = Extract<MenuLine, { kind: 'row' }>
const rowsOf = (view: MenuView): Row[] => view.lines.filter((line): line is Row => line.kind === 'row')
/** Each row's value by its id. */
const valuesOf = (view: MenuView) => Object.fromEntries(rowsOf(view).map(row => [row.id, row.value]))
const namesOf = (view: MenuView) => rowsOf(view).map(row => row.name)

/** Presses keys in the menu, one after another, as the person does. */
async function press(ui: Menu, ...keys: string[]): Promise<void> {
  for (const key of keys) await ui.key({ key, in: 'menu' })
}

/** Moves the cursor to the row with this id with up and down. */
async function moveTo(ui: Menu, id: string): Promise<void> {
  for (let i = 0; i < 40; i += 1) {
    const view = await menuOf(ui)
    if (view.cursor === id) return
    const ids = rowsOf(view).map(row => row.id)
    expect(ids).toContain(id)
    await press(ui, ids.indexOf(id) > ids.indexOf(view.cursor) ? 'down' : 'up')
  }
  throw new Error(`the cursor never reached ${id}`)
}

/** Answers the question shown in the menu's window: types into its field and presses Enter. */
async function answer(ui: Menu, text: string): Promise<void> {
  expect(await ui.find({ type: 'Client' })).toBeUndefined()
  await ui.input({ key: 'answer', text })
}

async function openMenu($: Engine, pane: typeof fullPane | typeof inlinePane = fullPane): Promise<Menu> {
  await run($, 'settings')
  return (await $.ui.mount(pane)) as Menu
}

// A text painting of a drawn tree, the subset the menu uses (column and row Boxes, widths, padding, a round border,
// margins, Texts that wrap or cut), so a test can pin how the menu reads. The kit hands over the tree, not paint.
type Drawn = string | { type: string; props?: Record<string, unknown>; children?: Drawn[] }

// An inverse Text (the caret of a field) is painted as a block, so the painting shows where it stands.
const textIn = (node: Drawn): string => {
  if (typeof node === 'string') return node
  const text = (node.children ?? []).map(textIn).join('')
  return node.type === 'Text' && node.props?.inverse ? text.replace(/ /g, '█') : text
}
const pad = (props: Record<string, unknown>, side: 'Left' | 'Right') => Number(props[`padding${side}`] ?? props.paddingX ?? props.padding ?? 0)

function naturalWidth(node: Drawn): number {
  if (typeof node === 'string') return node.length
  const props = node.props ?? {}
  if (typeof props.width === 'number') return props.width
  if (node.type === 'Text') return Math.max(0, ...textIn(node).split('\n').map(line => line.length))
  const sizes = (node.children ?? []).map(naturalWidth)
  const frame = pad(props, 'Left') + pad(props, 'Right') + (props.borderStyle ? 2 : 0)
  return frame + (props.flexDirection === 'column' ? Math.max(0, ...sizes) : sizes.reduce((a, b) => a + b, 0))
}

function wrapText(text: string, width: number, isCut: boolean): string[] {
  const lines: string[] = []
  for (const part of text.split('\n')) {
    if (isCut || part.length <= width) {
      lines.push(part.slice(0, width))
      continue
    }
    let line = ''
    for (const word of part.split(' ')) {
      const longer = line ? `${line} ${word}` : word
      if (longer.length <= width) line = longer
      else {
        if (line) lines.push(line)
        line = word.slice(0, width)
      }
    }
    lines.push(line)
  }
  return lines
}

function paint(node: Drawn, width: number): string[] {
  if (typeof node === 'string') return wrapText(node, width, false)
  const props = node.props ?? {}
  if (node.type === 'Text') return wrapText(textIn(node), width, props.wrap === 'truncate')
  const border = props.borderStyle ? 1 : 0
  const left = pad(props, 'Left')
  const right = pad(props, 'Right')
  const inner = Math.max(0, width - 2 * border - left - right)
  const children = (node.children ?? []).filter(child => child !== '')
  const sized = (child: Drawn, room: number) => (typeof child !== 'string' && typeof child.props?.width === 'number' ? child.props.width : room)
  let body: string[] = []
  if (props.flexDirection === 'column') {
    for (const child of children) {
      const top = typeof child === 'string' ? 0 : Number(child.props?.marginTop ?? 0)
      body.push(...Array.from({ length: top }, () => ''), ...paint(child, sized(child, inner)))
    }
  } else {
    const fixed = children.map(child => (typeof child !== 'string' && child.props?.flexGrow ? null : naturalWidth(child)))
    const rest = inner - fixed.reduce<number>((sum, w) => sum + (w ?? 0), 0)
    const widths = fixed.map(w => w ?? Math.max(0, rest))
    const columns = children.map((child, i) => paint(child, widths[i]!))
    const height = Math.max(0, ...columns.map(c => c.length))
    body = Array.from({ length: height }, (_, row) => columns.map((c, i) => (c[row] ?? '').padEnd(widths[i]!)).join(''))
  }
  const lines = body.map(line => `${' '.repeat(left)}${line.padEnd(inner)}${' '.repeat(right)}`)
  if (!border) return lines
  const across = '─'.repeat(width - 2)
  return [`╭${across}╮`, ...lines.map(line => `│${line}│`), `╰${across}╯`]
}

/** The menu as text: the surface module's tree painted at its width, centred in `columns` in the whole window. */
async function painted(ui: Menu, columns: number): Promise<string> {
  const view = await menuOf(ui)
  const lines = paint((await ui.drawn({ in: 'menu' })) as Drawn, view.width)
  const indent = ' '.repeat(view.isFramed ? Math.max(0, Math.floor((columns - view.width) / 2)) : 0)
  return lines.map(line => `${indent}${line}`.trimEnd()).join('\n')
}

test('/aresx-settings is listed as an immediate command and opens the same pane as /aresx settings', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const spec = seen.specs.find(s => s.name === 'aresx-settings')
  expect(spec).toMatchObject({ description: 'Open the aresx settings menu', immediate: true })
  expect(spec?.isHidden).toBeUndefined()
  const original = await run($, 'settings')
  expect(await run($, '', 'aresx-settings')).toBe(original)
  expect(seen.opens).toHaveLength(2)
  expect(seen.opens[1]).toEqual(seen.opens[0])
})

test('/aresx settings opens a menu in the whole window: each setting a row with its value, the cursor on the first', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(39, 62) }, commands: [], panes: { isPlaced: true } })
  expect(await run($, 'settings')).toBe('aresx settings are open: ↑↓ to move, ←→ to change (saved at once), Esc to close.')
  expect(seen.opens).toHaveLength(1)
  expect(seen.opens[0]).toMatchObject({ id: 'aresx-settings', placement: 'full', focus: true, closeOnEscape: true, holdToasts: true, rows: 26 })
  const ui = (await $.ui.mount(fullPane)) as Menu
  // The surface module draws it and has the keys from the start.
  const client = await ui.find({ type: 'Client', key: 'menu' })
  expect(client?.props).toMatchObject({ module: 'display/menu.tsx', autoFocus: true })
  const view = await menuOf(ui)
  expect(view).toMatchObject({ title: 'aresx settings', cursor: 'display', isFramed: true, note: null })
  expect(view.footer).toBe('↑↓ to move · ←→ to change · Esc to close')
  expect(valuesOf(view)).toEqual({
    display: 'on',
    jobs_where: 'status line',
    job_details: 'time and tokens',
    strip: 'when I ask (/aresx)',
    which_jobs: 'this session',
    toasts: 'ends, questions and failures',
    usage_where: 'status line',
    usage_warning: 'at 85%',
    five_hour: 'when high (50%+)',
    'account:/home/test/.codex': '~/.codex  week 39%',
    'add-folder': '',
    'look-again': '',
    line_color: 'normal',
    terminal: 'this terminal (copies the command)',
  })
  // Quiet section headers, the accounts under a label of their own.
  expect(view.lines.filter(line => line.kind !== 'row')).toEqual([
    { kind: 'section', text: 'JOBS' },
    { kind: 'section', text: 'CODEX USAGE' },
    { kind: 'label', text: 'Accounts' },
    { kind: 'section', text: 'LOOK' },
  ])
  expect(namesOf(view)).toContain('[x] main')
  // A sensible width, centred in the window.
  expect(view.width).toBeLessThan(80)
  expect((await ui.drawn()) as Drawn).toMatchObject({ type: 'Box', props: { alignItems: 'center', justifyContent: 'center' } })
  expect(seen.configSets).toEqual([])
  await ui.unmount()
})

test('up and down move the cursor over the rows past the headers, and stop at the ends; Home and End go there', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  const ui = await openMenu($)
  await press(ui, 'up')
  expect((await menuOf(ui)).cursor).toBe('display')
  await press(ui, 'down')
  expect((await menuOf(ui)).cursor).toBe('jobs_where')
  // Down past the CODEX USAGE header, then back.
  await press(ui, 'down', 'down', 'down', 'down', 'down')
  expect((await menuOf(ui)).cursor).toBe('usage_where')
  await press(ui, 'up')
  expect((await menuOf(ui)).cursor).toBe('toasts')
  await press(ui, 'end')
  expect((await menuOf(ui)).cursor).toBe('terminal')
  await press(ui, 'down')
  expect((await menuOf(ui)).cursor).toBe('terminal')
  await press(ui, 'home')
  expect((await menuOf(ui)).cursor).toBe('display')
  // Moving saves nothing and opens nothing; a letter does nothing.
  await press(ui, 'x', 'q')
  expect((await menuOf(ui)).cursor).toBe('display')
  expect(seen.configSets).toEqual([])
  await ui.unmount()
})

test('left and right step a pick through its choices, each saved at once with a note; Enter and Space step on', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  const ui = await openMenu($)
  await moveTo(ui, 'usage_warning')
  await press(ui, 'right')
  expect(seen.configSets).toEqual([{ key: 'aresx.usage_warning', value: '95%' }])
  let view = await menuOf(ui)
  expect(valuesOf(view).usage_warning).toBe('at 95%')
  expect(view.note).toEqual({ text: 'Saved: Warning at 95%.', isRefusal: false })
  // Around from the last choice to the first, and back.
  await press(ui, 'right')
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('off')
  await press(ui, 'left')
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('at 95%')
  await press(ui, 'return', 'space')
  view = await menuOf(ui)
  expect(valuesOf(view).usage_warning).toBe('at 75%')
  expect(view.note?.text).toBe('Saved: Warning at 75%.')
  expect(seen.configSets.map(s => s.value)).toEqual(['95%', 'off', '95%', 'off', '75%'])
  // The menu stays, the cursor where it was; the row's change shows on the status line's settings at once.
  expect(view.cursor).toBe('usage_warning')
  await moveTo(ui, 'jobs_where')
  await press(ui, 'right')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.jobs_where', value: 'beside the prompt' })
  expect((await menuOf(ui)).note?.text).toBe('Saved: Show jobs on beside the prompt.')
  await ui.unmount()
})

test('the on/off row steps between on and off, saved as the toggle /config shows', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  const ui = await openMenu($)
  await press(ui, 'right')
  expect(seen.configSets).toEqual([{ key: 'aresx.display', value: false }])
  expect(valuesOf(await menuOf(ui)).display).toBe('off')
  expect((await menuOf(ui)).note?.text).toBe('Saved: aresx display off.')
  await press(ui, 'left')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.display', value: true })
  expect(valuesOf(await menuOf(ui)).display).toBe('on')
  await ui.unmount()
})

test('settings saved by an earlier version keep working; a value no choice names shows as set earlier until a step', {
  options: { warn_at: 70, five_hour_from: 0, show_tokens: false, show_stage: false, color: 'accent', terminal: 'iTerm' },
}, async ($, on) => {
  const { clock, seen } = await start($, on, { jobs: RUNNING, reviews: [], usage: { '/home/test/.codex': limits(72, 20) }, commands: [], panes: { isPlaced: true } })
  await clock.advance(1_000)
  const { text, parts } = await ourLine($, 160)
  // 72% is past the old 70% warning; the 5-hour figure shows from 0%; tokens are off; accent is orange now.
  expect(text).toBe('codex fix-login 4m 11s   Codex week: 72% (5h 20%)')
  expect(partOf(parts, '72%')?.color).toBe('warning')
  expect(partOf(parts, ' fix-login')?.color).toBe('#D77757')
  const ui = await openMenu($)
  expect(valuesOf(await menuOf(ui))).toMatchObject({
    job_details: 'time only, no review stage (set earlier)',
    usage_warning: 'at 70% (set earlier)',
    five_hour: 'always',
    line_color: 'orange',
    terminal: 'iTerm',
  })
  // Left from the earlier value is the last choice; it is gone from the choices once a choice is saved.
  await moveTo(ui, 'usage_warning')
  await press(ui, 'left')
  expect(seen.configSets).toEqual([{ key: 'aresx.usage_warning', value: '95%' }])
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('at 95%')
  await press(ui, 'right')
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('off')
  // Right from an earlier value is the first choice.
  await moveTo(ui, 'job_details')
  await press(ui, 'right')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.job_details', value: 'time and tokens' })
  await ui.unmount()
})

test('a change the settings refuse says why in the note, with the /config line, and the value stays', {
  options: { usage_warning: '95%' },
}, async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true }, configDeny: 'set by your organization' }
  const { seen } = await start($, on, world)
  const ui = await openMenu($)
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('at 95%')
  await moveTo(ui, 'line_color')
  await press(ui, 'right')
  expect(seen.configSets).toEqual([{ key: 'aresx.line_color', value: 'grey' }])
  const view = await menuOf(ui)
  expect(view.note).toEqual({ text: 'Not saved: set by your organization. In /config: /config aresx.line_color=grey', isRefusal: true })
  expect(valuesOf(view).line_color).toBe('normal')
  await ui.unmount()
  // The next step starts from the value in use.
  const again = (await $.ui.mount(fullPane)) as Menu
  await press(again, 'right')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.line_color', value: 'grey' })
  await again.unmount()
})

test('Esc closes the menu and no key holds the person: the pane closes on Esc; in a docked or inline pane Esc and Tab go on', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  const ui = await openMenu($, inlinePane)
  // Escape never reaches a surface module (it hands the keys back); the pane is opened so that it also closes.
  expect(seen.opens[0]).toMatchObject({ closeOnEscape: true })
  // Off the fullscreen layout the menu is not framed twice, and "beside the prompt" says where it shows meanwhile.
  const view = await menuOf(ui)
  expect(view.isFramed).toBe(false)
  await moveTo(ui, 'jobs_where')
  await press(ui, 'right')
  expect(valuesOf(await menuOf(ui)).jobs_where).toBe('beside the prompt (fullscreen layout only: the status line now)')
  await ui.unmount()
  // The kit cannot raise ui.key directly.
  for (const key of ['up', 'down', 'left', 'right', 'return', 'space', 'home', 'end']) expect(isMenuKey({ key })).toBe(true)
  for (const key of ['escape', 'tab', 'x', 'backspace', '/', '~/.codex-work']) expect(isMenuKey({ key })).toBe(false)
  expect(isMenuKey({ key: 'down', ctrl: true })).toBe(false)
  expect(isMenuKey({ key: 'c', ctrl: true })).toBe(false)
})

test('Codex homes are offered unticked and only the default is read until a list is saved; Space ticks one', async ($, on) => {
  const fs = {
    dirs: ['/home/test/.codex', '/home/test/.codex-work', '/home/test/.codex-old', '/home/test/.config'],
    signedIn: ['/home/test/.codex', '/home/test/.codex-work', '/other/codex-b'],
  }
  const world: World = {
    jobs: [],
    reviews: [],
    usage: { '/home/test/.codex': limits(39, 10), '/home/test/.codex-work': limits(86, 10) },
    commands: [],
    fs,
    panes: { isPlaced: true },
  }
  const { seen } = await start($, on, world)
  expect(seen.ran.filter(argv => argv.includes('usage'))).toHaveLength(1)
  expect(await lineText($)).toBe('Codex week: 39%')
  const ui = await openMenu($)
  let view = await menuOf(ui)
  expect(namesOf(view).filter(name => name.startsWith('['))).toEqual(['[x] main', '[ ] work'])
  expect(valuesOf(view)['account:/home/test/.codex-work']).toBe('~/.codex-work')
  await moveTo(ui, 'account:/home/test/.codex-work')
  expect((await menuOf(ui)).footer).toBe('↑↓ to move · Space to tick · Esc to close')
  // Tick: the list is saved, the default account in it by its folder's name; the cursor stays on the row.
  await press(ui, 'space')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.codex_accounts', value: 'main=~/.codex, work=~/.codex-work' })
  view = await menuOf(ui)
  expect(namesOf(view).filter(name => name.startsWith('['))).toEqual(['[x] main', '[x] work'])
  expect(view.cursor).toBe('account:/home/test/.codex-work')
  expect(view.footer).toBe('↑↓ to move · Space to untick · Enter to rename · Esc to close')
  expect(view.note?.text).toBe('Saved: tick work.')
  // Left or right ticks and unticks too.
  await press(ui, 'left')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.codex_accounts', value: 'main=~/.codex' })
  expect(namesOf(await menuOf(ui)).filter(name => name.startsWith('['))).toEqual(['[x] main', '[ ] work'])
  await ui.unmount()
})

test('Enter on a ticked account asks for a name and a refused name saves nothing', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex')
  await press(ui, 'return')
  expect((await ui.find({ type: 'Input', key: 'answer' }))?.props.value).toBe('main')
  expect(await ui.find({ type: 'Text', text: '↑↓ to move · Enter to save · Esc to close' })).toBeDefined()
  await answer(ui, 'a=b')
  expect(seen.questions).toEqual([])
  expect((await menuOf(ui)).note).toEqual({ text: 'Not renamed: a name holds no = or comma.', isRefusal: true })
  expect(seen.configSets).toEqual([])
  await press(ui, 'return')
  await answer(ui, 'my main')
  expect(seen.configSets).toEqual([{ key: 'aresx.codex_accounts', value: 'my main=~/.codex' }])
  const view = await menuOf(ui)
  expect(view.note?.text).toBe('Saved: main is now my main.')
  expect(namesOf(view)).toContain('[x] my main')
  expect(view.cursor).toBe('account:/home/test/.codex')
  await ui.unmount()
})

test('Add a folder… accepts Other and refuses a folder that is no Codex home', async ($, on) => {
  const fs = { dirs: ['/home/test/.codex'], signedIn: ['/home/test/.codex', '/other/codex-b'] }
  const { seen } = await start($, on, { ...paneWorld(), fs })
  const ui = await openMenu($)
  await moveTo(ui, 'add-folder')
  expect((await menuOf(ui)).footer).toBe('↑↓ to move · Enter to add a folder · Esc to close')
  await press(ui, 'return')
  expect(await ui.find({ type: 'Text', text: '↑↓ to move · Enter to add · Esc to close' })).toBeDefined()
  await answer(ui, '/other/nothing')
  expect((await menuOf(ui)).note?.text).toBe('Not added: /other/nothing is no Codex home (no auth.json or config.toml).')
  await press(ui, 'return')
  await answer(ui, '/other/codex-b')
  expect(seen.configSets).toEqual([{ key: 'aresx.codex_accounts', value: 'main=~/.codex, codex-b=/other/codex-b' }])
  expect(namesOf(await menuOf(ui)).filter(name => name.startsWith('['))).toEqual(['[x] main', '[x] codex-b'])
  await ui.unmount()
})

test('discovered accounts with the same long name prefix have distinct labels within the name limit', {
  options: { codex_accounts: 'main=~/.codex' },
}, async ($, on) => {
  const prefix = 'x'.repeat(24)
  const folders = [`/home/test/.codex-${prefix}a`, `/home/test/.codex-${prefix}b`]
  await start($, on, {
    jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true },
    fs: { dirs: folders, signedIn: folders },
  })
  const ui = await openMenu($)
  expect(namesOf(await menuOf(ui)).filter(name => name.startsWith('[ ]'))).toEqual([`[ ] ${prefix}`, `[ ] ${prefix.slice(0, -2)}-2`])
  await ui.unmount()
})

test('ticking and adding accounts with a taken name saves both folders under unique names', {
  options: { codex_accounts: 'work=~/.codex-alt' },
}, async ($, on) => {
  const { seen } = await start($, on, {
    jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true },
    fs: { dirs: ['/home/test/.codex-work'], signedIn: ['/home/test/.codex-work', '/other/.codex-work'] },
  })
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex-work')
  await press(ui, 'space')
  await moveTo(ui, 'add-folder')
  await press(ui, 'return')
  await answer(ui, '/other/.codex-work')
  // The second change starts from the list the first one saved.
  expect(seen.configSets.map(s => s.value)).toEqual([
    'work=~/.codex-alt, work-2=~/.codex-work',
    'work=~/.codex-alt, work-2=~/.codex-work, work-3=/other/.codex-work',
  ])
  await ui.unmount()
})

test('the menu shows the config refusal and keeps a folder that cannot round-trip out of the list', async ($, on) => {
  const { seen } = await start($, on, {
    jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true },
    fs: { dirs: [], signedIn: ['/other/one,two', '/other/one,two=/elsewhere'] },
  })
  const ui = await openMenu($)
  await moveTo(ui, 'add-folder')
  await press(ui, 'return')
  await answer(ui, '/other/one,two')
  expect((await menuOf(ui)).note?.text).toMatch(/^Not saved: .*not name=folder/)
  await press(ui, 'return')
  await answer(ui, '/other/one,two=/elsewhere')
  expect((await menuOf(ui)).note?.text).toMatch(/^Not saved: .*read back/)
  expect(seen.configSets).toEqual([])
  await ui.unmount()
})

for (const [field, value] of [['usage_where', 'off'], ['display', false]] as const) {
  test(`Look again discovers accounts without reading usage with ${field} off`, { options: { [field]: value } }, async ($, on) => {
    const fs = { dirs: ['/home/test/.codex'], signedIn: ['/home/test/.codex'] }
    const { clock, seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], fs, panes: { isPlaced: true } })
    const ui = await openMenu($)
    fs.dirs.push('/home/test/.codex-work')
    fs.signedIn.push('/home/test/.codex-work')
    await moveTo(ui, 'look-again')
    expect((await menuOf(ui)).footer).toBe('↑↓ to move · Enter to look again · Esc to close')
    await press(ui, 'return')
    await clock.advance(2_000)
    const view = await menuOf(ui)
    expect(view.note?.text).toMatch(/^Looked again: 2 Codex accounts/)
    expect(namesOf(view)).toContain('[ ] work')
    expect(view.cursor).toBe('look-again')
    expect(seen.ran.filter(argv => argv.includes('usage'))).toEqual([])
    await ui.unmount()
  })
}

test('a saved account list is read as it is; accounts found since are offered unticked', {
  options: { codex_accounts: 'personal=~/.codex' },
}, async ($, on) => {
  const fs = { dirs: ['/home/test/.codex', '/home/test/.codex-work'], signedIn: ['/home/test/.codex', '/home/test/.codex-work'] }
  const { seen } = await start($, on, {
    jobs: [],
    reviews: [],
    usage: { '/home/test/.codex': limits(39, 10), '/home/test/.codex-work': limits(86, 10) },
    commands: [],
    fs,
    panes: { isPlaced: true },
  })
  // Only the saved one is read: the work home found since is not.
  expect(await lineText($)).toBe('Codex week: personal 39%')
  const ui = await openMenu($)
  expect(namesOf(await menuOf(ui)).filter(name => name.startsWith('['))).toEqual(['[x] personal', '[ ] work'])
  // The only ticked one stays: unticking it says how to show no usage instead.
  await moveTo(ui, 'account:/home/test/.codex')
  await press(ui, 'space')
  expect((await menuOf(ui)).note?.text).toBe('One account stays ticked. To show no usage, set Show usage on to off.')
  expect(seen.configSets).toHaveLength(0)
  await press(ui, 'down', 'space')
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.codex_accounts', value: 'personal=~/.codex, work=~/.codex-work' })
  await ui.unmount()
})

test('keys the surface module sends again are handled once, and keys sent together in order', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  const ui = await openMenu($)
  const first = frame(await menuOf(ui), 'down', 'down', 'right') as { commands: JsonValue[] }
  const moves = { ...first, commands: first.commands.slice(0, 2) }
  await ui.post(moves)
  expect((await menuOf(ui)).cursor).toBe('job_details')
  await ui.post(moves)
  expect((await menuOf(ui)).cursor).toBe('job_details')
  await ui.post({ ...first, commands: first.commands.slice(1) })
  expect(seen.configSets).toEqual([{ key: 'aresx.job_details', value: 'time only' }])
  expect((await menuOf(ui)).receipts[0]?.seq).toBe(3)
  // Malformed posts and old relative keys do nothing. The mounted instance has its own counter.
  await ui.post({ keys: 'down' })
  await ui.post({ keys: [{ seq: 'x', key: 'down' }] })
  await ui.post({ keys: [{ seq: 4, key: 'right' }] })
  expect((await menuOf(ui)).cursor).toBe('job_details')
  await press(ui, 'down')
  expect((await menuOf(ui)).cursor).toBe('strip')
  expect((await menuOf(ui)).receipts.map(r => r.seq)).toEqual([3, 1])
  expect(seen.configSets).toHaveLength(1)
  await ui.unmount()
})

test('the cursor and the note stay through a redraw after a save; a new /aresx settings starts on the first row', async ($, on) => {
  await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  const ui = await openMenu($)
  await moveTo(ui, 'line_color')
  await press(ui, 'right')
  await ui.unmount()
  // The pane drawn again (as after the reload a saved setting causes).
  const again = (await $.ui.mount(fullPane)) as Menu
  let view = await menuOf(again)
  expect(view.cursor).toBe('line_color')
  expect(valuesOf(view).line_color).toBe('grey')
  expect(view.note?.text).toBe('Saved: Color grey.')
  // Its keys carry on from the ones handled.
  await press(again, 'up')
  expect((await menuOf(again)).cursor).toBe('look-again')
  await again.unmount()
  const fresh = await openMenu($)
  view = await menuOf(fresh)
  expect(view.cursor).toBe('display')
  expect(view.note).toBeNull()
  await fresh.unmount()
})

test('a menu taller than its room shows the rows around the cursor, and says there are more', async ($, on) => {
  await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  await run($, 'settings')
  const short = { ...fullPane, props: { ...fullPane.props, scroll: { offset: 0, bodyRows: 16 } } }
  const ui = (await $.ui.mount(short)) as Menu
  let text = await painted(ui, 120)
  expect(text.split('\n').length).toBeLessThanOrEqual(16)
  expect(text).toContain('↓ more')
  expect(text).not.toContain('↑ more')
  expect(text).toContain('❯ aresx display')
  // Every row in turn is in view, and the menu never takes more than its room.
  for (let i = 0; i < 16; i += 1) {
    await press(ui, 'down')
    text = await painted(ui, 120)
    expect(text.split('\n').length).toBeLessThanOrEqual(16)
    expect(text).toContain('❯ ')
  }
  expect(text).toContain('↑ more')
  expect(text).not.toContain('↓ more')
  expect(text).toMatch(/❯ Open in/)
  await ui.unmount()
})

test('where surface modules do not run (VS Code, the phone) the menu is drawn to read; the desktop app gets the menu', async ($, on) => {
  await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: true } })
  await run($, 'settings')
  const shown = await $.ui.mount({ ...fullPane, surface: 'vscode' })
  expect(await shown.find({ type: 'Client' })).toBeUndefined()
  expect(await shown.find({ type: 'Text', text: 'aresx settings' })).toBeDefined()
  expect(await shown.find({ type: 'Text', text: /Shown only here/ })).toBeDefined()
  await shown.unmount()
  const desktop = (await $.ui.mount({ ...fullPane, surface: 'desktop' })) as unknown as Menu
  const view = await menuOf(desktop)
  // The app frames its panes itself.
  expect(view.isFramed).toBe(false)
  await press(desktop, 'down')
  expect((await menuOf(desktop)).cursor).toBe('jobs_where')
  await desktop.unmount()
})

test('the menu as drawn: the whole window at 120 columns with the cursor on a pick, and the inline seat', {
  options: { codex_accounts: 'main=~/.codex' },
}, async ($, on) => {
  const fs = { dirs: ['/home/test/.codex', '/home/test/.codex-work'], signedIn: ['/home/test/.codex', '/home/test/.codex-work'] }
  await start($, on, { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(39, 10) }, commands: [], fs, answers: ['~/.codex-old'], panes: { isPlaced: true } })
  const ui = await openMenu($)
  await moveTo(ui, 'usage_warning')
  await press(ui, 'left')
  expect(await painted(ui, 120)).toBe(FULL_WINDOW)
  await ui.unmount()
  const inline = await openMenu($, inlinePane)
  await moveTo(inline, 'add-folder')
  await press(inline, 'return')
  await answer(inline, '~/.codex-old')
  expect(await painted(inline, 116)).toBe(INLINE_SEAT)
  await inline.unmount()
})

const FULL_WINDOW = `
                         ╭───────────────────────────────────────────────────────────────────╮
                         │ aresx settings                                                    │
                         │                                                                   │
                         │ JOBS                                                              │
                         │   aresx display  on                                               │
                         │   Show jobs on   status line                                      │
                         │   Job details    time and tokens                                  │
                         │   Jobs list      when I ask (/aresx)                              │
                         │   Whose jobs     this session                                     │
                         │   Notes          ends, questions and failures                     │
                         │                                                                   │
                         │ CODEX USAGE                                                       │
                         │   Show usage on  status line                                      │
                         │ ❯ Warning        at 75%                                           │
                         │   5-hour figure  when high (50%+)                                 │
                         │   Accounts                                                        │
                         │   [x] main       ~/.codex  week 39%                               │
                         │   [ ] work       ~/.codex-work                                    │
                         │   Add a folder…                                                   │
                         │   Look again                                                      │
                         │                                                                   │
                         │ LOOK                                                              │
                         │   Color          normal                                           │
                         │   Open in        this terminal (copies the command)               │
                         │                                                                   │
                         │ Saved: Warning at 75%.                                            │
                         ╰───────────────────────────────────────────────────────────────────╯
                           ↑↓ to move · ←→ to change · Esc to close`.slice(1)
const INLINE_SEAT = `
 aresx settings

 JOBS
   aresx display  on
   Show jobs on   status line
   Job details    time and tokens
   Jobs list      when I ask (/aresx)
   Whose jobs     this session
   Notes          ends, questions and failures

 CODEX USAGE
   Show usage on  status line
   Warning        at 75%
   5-hour figure  when high (50%+)
   Accounts
   [x] main       ~/.codex  week 39%
   [ ] work       ~/.codex-work
 ❯ Add a folder…
   Look again

 LOOK
   Color          normal
   Open in        this terminal (copies the command)

 Not added: ~/.codex-old is no Codex home (no auth.json or
 config.toml).

 ↑↓ to move · Enter to add a folder · Esc to close`.slice(1)

test('the new settings win over the ones they replace: warning off, 5-hour never, name only', {
  options: { warn_at: 10, usage_warning: 'off', five_hour: 'never', job_details: 'name only', line_color: 'grey' },
}, async ($, on) => {
  await start($, on, { jobs: RUNNING, reviews: [], usage: { '/home/test/.codex': limits(99, 99) }, commands: [] })
  const { text, parts } = await ourLine($, 160)
  expect(text).toBe('codex fix-login   Codex week: 99%')
  expect(partOf(parts, '99%')?.color).toBeUndefined()
  expect(partOf(parts, ' fix-login')?.dim).toBe(true)
})

test('where the panel is not shown, /aresx settings answers in words: each setting, its value and its /config line', {
  options: { usage_minutes: 1, codex_accounts: 'personal=~/.codex, broken, work=accounts/work', short_name: 'a b' },
}, async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], panes: { isPlaced: false, reason: 'the terminal is 90 columns wide, under 110' } })
  const text = await run($, 'settings')
  // Not left open, to turn up later by itself.
  expect(seen.closes).toEqual(['aresx-settings'])
  for (const line of [
    /aresx display +on\n +aresx\.display: true, false/,
    /Show jobs on +status line\n +aresx\.jobs_where: status line, beside the prompt, off/,
    /Job details +time and tokens\n +aresx\.job_details: time and tokens, time only, name only/,
    /Warning +at 85%\n +aresx\.usage_warning: off, 75%, 85%, 95%/,
    /Color +normal\n +aresx\.line_color: normal, grey, blue, green, cyan, purple, orange/,
    /Open in +this terminal \(copies the command\)/,
    /Accounts +personal \(~\/\.codex\)/,
    /short name for \/aresx \(none; aresx\.short_name\)/,
    /every 2 minutes; aresx\.usage_minutes, at least 2/,
  ]) {
    expect(text).toMatch(line)
  }
  expect(text).toContain('Not used as given')
  expect(text).toContain('The usage refresh is at least 2 minutes; 1 reads as 2.')
  expect(text).toContain('Codex account "broken" is not name=folder')
  expect(text).toContain('Codex account work: its folder "accounts/work" must start with / or ~')
  expect(text).toContain('The short name "a b" can hold only letters')
  expect(text).toContain('(The menu is not shown here: the terminal is 90 columns wide, under 110.)')
})

test('/config keeps one aresx row; the others are hidden and still take /config key=value', async ($, on) => {
  // Beneath the plugins, the menu's own answer: the row as described.
  on('config.describe', (_, e) => ({ label: e.label, description: e.description, isHidden: e.isHidden }))
  await start($, on, { jobs: [], reviews: [], usage: {}, commands: [] })
  const row = (key: string, plugin = 'aresx') =>
    $.config.describe({ key: `${plugin}.${key}`, label: key, isHidden: false, provider: { plugin, tier: 'user' } })
  expect((await row('display')).isHidden).toBe(false)
  for (const key of ['jobs_where', 'usage_warning', 'line_color', 'codex_accounts', 'short_name', 'usage_minutes', 'warn_at', 'color']) {
    expect((await row(key)).isHidden).toBe(true)
  }
  // Another plugin's rows are left as they are.
  expect((await row('jobs_where', 'other')).isHidden).toBe(false)
})

test('a value typed in /config that the display could not use is refused with the reason', async ($, on) => {
  const { seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [] })
  const set = (key: string, value: string | number | boolean) =>
    $.config.set({ key: `aresx.${key}`, value, previous: '', provider: { plugin: 'aresx', tier: 'user' }, origin: { kind: 'composer' } })
  expect((await set('usage_minutes', 1)).deny).toBe('aresx: the usage refresh is at least 2 minutes')
  expect((await set('short_name', 'a b')).deny).toMatch(/^aresx: The short name "a b" can hold only letters/)
  expect((await set('codex_accounts', 'work=accounts/work')).deny).toMatch(/must start with \/ or ~/)
  expect((await set('warn_at', 90)).deny).toBe('aresx: warn_at is replaced by usage_warning (off, 75%, 85%, 95%); /aresx settings has them all')
  // Good values pass on to be written.
  expect((await set('usage_minutes', 10)).deny).toBeUndefined()
  expect((await set('usage_warning', '75%')).deny).toBeUndefined()
  expect(seen.configSets.map(s => s.key)).toEqual(['aresx.usage_minutes', 'aresx.usage_warning'])
})

test('the default Codex home counts without auth.json (its sign-in may be in the keyring); others need one', async ($, on) => {
  const fs = { dirs: ['/home/test/.codex', '/home/test/.codex-work', '/home/test/.codex-copy'], signedIn: ['/home/test/.codex-work'] }
  await start($, on, {
    jobs: [],
    reviews: [],
    usage: { '/home/test/.codex': limits(39, 10), '/home/test/.codex-work': limits(20, 10) },
    commands: [],
    fs,
  })
  expect(await lineText($)).toBe('Codex week: 39%')
})

test('the absolute CODEX_HOME is the only default read, even without a discoverable sign-in', async ($, on) => {
  const { seen } = await start($, on, {
    jobs: [], reviews: [], usage: { '/elsewhere/custom': limits(39, 10) }, commands: [],
    env: { CODEX_HOME: '/elsewhere/custom' },
    fs: { dirs: ['/home/test/.codex-work'], signedIn: ['/home/test/.codex-work'] },
  })
  expect(seen.envs.filter((_, i) => seen.ran[i]?.includes('usage')).map(e => e?.CODEX_HOME)).toEqual(['/elsewhere/custom'])
})

test('with the display off nothing is read or shown, and /aresx says how to turn it on', { options: { display: false } }, async ($, on) => {
  const { clock, seen } = await start($, on, { jobs: RUNNING, reviews: [], usage: { '/home/test/.codex': limits(39, 10) }, commands: [], panes: { isPlaced: true } })
  await clock.advance(60_000)
  expect(seen.ran).toHaveLength(0)
  expect(await lineText($)).toBe('')
  expect(await run($)).toBe('The aresx display is off. /aresx settings turns it on (aresx display), and so does /config.')
  expect(await run($, 'usage')).toContain('The aresx display is off.')
  expect(await run($, 'settings')).toContain('aresx settings are open')
})

test('what is set beside the prompt shows on the status line outside the fullscreen layout', {
  options: { jobs_where: 'beside the prompt', usage_where: 'beside the prompt' },
}, async ($, on) => {
  await start($, on, { jobs: RUNNING, reviews: [], usage: { '/home/test/.codex': limits(39, 10) }, commands: [] })
  const ui = await $.ui.mount({ ...statusLine(160), viewport: { columns: 160, rows: 40, isFullscreen: false } })
  expect((await ui.findAll({ type: 'Text' })).some(t => t.text === 'codex fix-login 4m 10s 37k   Codex week: 39%')).toBe(true)
  await ui.unmount()
  // In the fullscreen layout they stay beside the prompt.
  const full = await $.ui.mount({ ...statusLine(160), viewport: { columns: 160, rows: 40, isFullscreen: true } })
  expect((await full.findAll({ type: 'Text' })).some(t => t.text.includes('Codex week'))).toBe(false)
  await full.unmount()
})

test('the status line with one account: unnamed, the 5-hour figure from 50%', async ($, on) => {
  await start($, on, { jobs: RUNNING, reviews: REVIEWING, usage: { '/home/test/.codex': limits(39, 62) }, commands: [] })
  const { text, parts } = await ourLine($, 160)
  expect(text).toBe('review toy 12m 00s checking 3/6 · codex fix-login 4m 10s 37k   Codex week: 39% (5h 62%)')
  expect(partOf(parts, 'codex')?.dim).toBe(true)
  expect(partOf(parts, ' fix-login')?.color).toBeUndefined()
  expect(partOf(parts, ' fix-login')?.dim).toBe(false)
  expect(partOf(parts, '39%')?.color).toBeUndefined()
})

test('the status line with two accounts: each named, the one past the warning level in the warning color', {
  options: { codex_accounts: 'personal=~/.codex, work=/accounts/work' },
}, async ($, on) => {
  const { seen } = await start($, on, {
    jobs: RUNNING,
    reviews: REVIEWING,
    usage: { '/home/test/.codex': limits(39, 62), '/accounts/work': limits(86, 20) },
    commands: [],
  })
  const { text, parts } = await ourLine($, 160)
  expect(text).toBe('review toy 12m 00s checking 3/6 · codex fix-login 4m 10s 37k   Codex week: personal 39% (5h 62%) · work 86%')
  expect(partOf(parts, 'work 86%')?.color).toBe('warning')
  expect(partOf(parts, 'personal 39%')?.color).toBeUndefined()
  // Each account read under its own Codex home, without tokens.
  const reads = seen.ran.map((argv, i) => [argv, seen.envs[i]] as const).filter(([argv]) => argv.includes('usage'))
  expect(reads.map(([argv]) => argv.slice(-3))).toEqual([['usage', '--json', '--limits-only'], ['usage', '--json', '--limits-only']])
  expect(reads.map(([, env]) => env?.CODEX_HOME)).toEqual(['/home/test/.codex', '/accounts/work'])
})

test('the status line with three accounts fits the row: "+N more", then "N jobs"', {
  options: { codex_accounts: 'personal=~/.codex, work=/accounts/work, acct-a=/accounts/a', color: 'blue' },
}, async ($, on) => {
  await start($, on, {
    jobs: RUNNING,
    reviews: REVIEWING,
    usage: { '/home/test/.codex': limits(39, 62), '/accounts/work': limits(86, 20), '/accounts/a': limits(10, 90) },
    commands: [],
  })
  const usage = 'Codex week: personal 39% (5h 62%) · work 86% · acct-a 10% (5h 90%)'
  const wide = await ourLine($, 200)
  expect(wide.text).toBe(`review toy 12m 00s checking 3/6 · codex fix-login 4m 10s 37k   ${usage}`)
  // The line's color from the settings (an earlier version's `color` still holds), the warning color over it, the
  // family dim.
  expect(partOf(wide.parts, ' fix-login')?.color).toBe('blue')
  expect(partOf(wide.parts, 'acct-a')?.color).toBe('warning')
  expect(partOf(wide.parts, 'codex')?.dim).toBe(true)
  const narrower = await ourLine($, usage.length + 3 + 'review toy 12m 00s checking 3/6 · +1 more'.length + 1)
  expect(narrower.text).toBe(`review toy 12m 00s checking 3/6 · +1 more   ${usage}`)
  const narrowest = await ourLine($, usage.length + 12)
  expect(narrowest.text).toBe(`2 jobs   ${usage}`)
})

test('a failed job comes first, in the warning color, for a minute', async ($, on) => {
  const world: World = {
    jobs: [job('alpha', { started: iso(T0 - 60_000) }), job('beta', { started: iso(T0 - 30_000) })],
    reviews: [],
    usage: {},
    commands: [],
  }
  const { clock, seen } = await start($, on, world)
  expect((await ourLine($, 160)).text).toBe('codex alpha 1m 02s 37k · codex beta 32s 37k')
  world.jobs[1] = job('beta', {
    started: iso(T0 - 30_000),
    state: 'failed',
    ended: iso(T0 + 2_000),
    error: 'tests failed',
    last_activity: iso(T0 + 2_000),
  })
  await clock.advance(3_000)
  const line = await ourLine($, 160)
  expect(line.text).toMatch(/^codex beta failed · codex alpha /)
  expect(partOf(line.parts, ' beta failed')?.color).toBe('warning')
  expect(seen.toasts).toContain('codex job beta failed after 32s: tests failed')
  await clock.advance(61_000)
  expect((await ourLine($, 160)).text).toMatch(/^codex alpha /)
})

test('the strip is hidden by default and /aresx toggles it', async ($, on) => {
  const { seen } = await start($, on, { jobs: RUNNING, reviews: REVIEWING, usage: {}, commands: [] })
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ key: 'hide' })).toBeUndefined()

  expect(await run($)).toContain('Jobs strip shown')
  expect(await ui.find({ key: 'hide' })).toBeDefined()
  expect(await ui.find({ key: 'open-job:fix-login' })).toBeDefined()
  expect(await ui.find({ key: 'open-review:rv-toy-1' })).toBeDefined()

  // A press opens the job in place: its last output and what can be done while it runs.
  await ui.press({ key: 'open-job:fix-login' })
  expect(await ui.find({ type: 'Text', text: 'One test still fails.' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '$ npm test (failed)' })).toBeDefined()
  expect(await ui.find({ key: 'stop-job:fix-login' })).toBeDefined()
  await ui.input({ key: 'send-job:fix-login@fix-login-1-0', text: 'Look at the form too.' })
  expect(seen.ran.some(argv => argv.join(' ').endsWith('send fix-login --run fix-login-1 -- Look at the form too.'))).toBe(true)

  // Stop asks for a second press.
  await ui.press({ key: 'stop-job:fix-login' })
  expect(seen.ran.some(argv => argv.includes('stop'))).toBe(false)
  await ui.press({ key: 'stop-job:fix-login' })
  expect(seen.ran.some(argv => argv.slice(-4).join(' ') === 'stop fix-login --run fix-login-1')).toBe(true)

  expect(await run($)).toContain('hidden')
  expect(await ui.find({ key: 'hide' })).toBeUndefined()

  // /aresx jobs NAME shows it with that one open.
  expect(await run($, 'jobs nothing-here')).toBe('No job called nothing-here ran in the last 30 minutes here; the strip shows the ones that did.')
  expect(await run($, 'jobs toy')).toContain('toy is open')
  expect(await ui.find({ type: 'Text', text: 'v3: CONFIRMED' })).toBeDefined()
  await ui.press({ key: 'hide' })
  expect(await ui.find({ key: 'hide' })).toBeUndefined()
  await ui.unmount()
})

test('a finished job offers its report and its conversation', async ($, on) => {
  const done = job('docs-pass', {
    agent: 'claude',
    state: 'completed',
    ended: iso(T0 - 5_000),
    report: '/state/docs-pass/report-1.md',
    resume: { argv: ['/bin/claude', '--resume', 'abc'], cwd: '/work/docs', env: { CLAUDE_CONFIG_DIR: '/home/test/.claude-b' } },
  })
  // Open in is "this terminal" by default: here Terminal, from TERM_PROGRAM.
  const { seen } = await start($, on, { jobs: [done], reviews: [], usage: {}, commands: [], env: { TERM_PROGRAM: 'Apple_Terminal' } })
  await run($, 'jobs docs-pass')
  const ui = await $.ui.mount(strip)
  await ui.press({ key: 'report-job:docs-pass' })
  expect(seen.ran).toContainEqual(['/usr/bin/open', '/state/docs-pass/report-1.md'])
  await ui.press({ key: 'resume-job:docs-pass' })
  const script = seen.ran.find(argv => argv[0] === '/usr/bin/osascript')
  expect(script?.at(-1)).toBe("cd /work/docs && env CLAUDE_CONFIG_DIR=/home/test/.claude-b /bin/claude --resume abc")
  expect(script?.join(' ')).toContain('tell application "Terminal"')
  expect(seen.toasts).toContain('Opened docs-pass in Claude in a new Terminal window.')
  await ui.unmount()
})

test('a short name another command holds is left out, said once, and /aresx still works', {
  options: { short_name: 'jx' },
}, async ($, on) => {
  const { seen } = await start($, on, {
    jobs: RUNNING,
    reviews: [],
    usage: {},
    commands: [{ name: 'jx', description: 'Something of my own', source: 'user' }],
  })
  // The short name is never registered as a command of its own, so it never displaces one.
  expect(seen.specs.every(spec => spec.name === 'aresx' || spec.name === 'aresx-settings')).toBe(true)
  expect(seen.specs.at(-1)).toMatchObject({ name: 'aresx', aliases: [] })
  expect(seen.toasts.filter(t => t.includes('/jx is not set up'))).toHaveLength(1)
  expect(await run($, 'help')).toContain('/aresx usage')
  expect(await run($, 'help')).not.toContain('/jx')
  expect(await run($)).toContain('Jobs strip shown')
  expect(await run($, 'settings')).toContain('The short name /jx is not set up')
})

test('a free short name is an alias of /aresx, never a command of its own', { options: { short_name: '/jx' } }, async ($, on) => {
  const { seen } = await start($, on, { jobs: RUNNING, reviews: [], usage: {}, commands: [] })
  expect(seen.specs.every(spec => spec.name === 'aresx' || spec.name === 'aresx-settings')).toBe(true)
  expect(seen.specs.at(-1)).toMatchObject({ name: 'aresx', aliases: ['jx'] })
  // Claude Code hands an alias's run to /aresx's hook under the name "aresx".
  expect(await run($, 'help')).toContain('/jx ...')
  expect(seen.toasts.some(t => t.includes('/jx'))).toBe(false)
  // No hook of ours answers the short name itself: once another command takes it, that command runs.
  let answer: string | Error
  try {
    answer = await run($, 'help', 'jx')
  } catch (error) {
    answer = error as Error
  }
  expect(answer).toBeInstanceOf(Error)
})

test('/aresx usage prints every account in full', {
  options: { codex_accounts: 'personal=~/.codex, work=/accounts/work, acct-a=/accounts/missing' },
}, async ($, on) => {
  await start($, on, {
    jobs: [],
    reviews: [],
    usage: { '/home/test/.codex': limits(39, 62), '/accounts/work': limits(86, 20) },
    commands: [],
  })
  const text = await run($, 'usage')
  expect(text).toMatch(/personal +5 hours +62% \(resets \d\d:\d\d, in 1 h 0 min\) +week +39%/)
  expect(text).toMatch(/work +5 hours +20%/)
  expect(text).toContain('read just now')
  expect(text).toMatch(/acct-a +not read: no such account/)
})

test('beside the prompt: the job count and each account\'s week, and nothing of ours on the status line', {
  options: { jobs_where: 'beside the prompt', usage_where: 'beside the prompt', codex_accounts: 'personal=~/.codex, work=/accounts/work' },
}, async ($, on) => {
  await start($, on, {
    jobs: RUNNING,
    reviews: REVIEWING,
    usage: { '/home/test/.codex': limits(39, 62), '/accounts/work': limits(86, 20) },
    commands: [],
  })
  const beside = (maxColumns: number) =>
    $.ui.mount({
      plugin: 'aresx',
      surface: 'terminal',
      component: 'BesidePrompt',
      props: { maxColumns, floatRows: 1, floatColumns: maxColumns, isWorking: false, view: {} },
    })
  const wide = await beside(40)
  const cell = await wide.findAll({ type: 'Text' })
  expect(cell.map(t => t.text)).toContain('2 jobs · Codex personal 39% work 86%')
  expect(pieces(cell[0]).find(p => p.text === ' work 86%')?.color).toBe('warning')
  await wide.unmount()
  const narrow = await beside(10)
  expect((await narrow.findAll({ type: 'Text' })).map(t => t.text)).toContain('2 jobs')
  await narrow.unmount()
  const line = await $.ui.mount(statusLine(160))
  expect((await line.findAll({ type: 'Text' })).every(t => !t.text.includes('jobs') && !t.text.includes('Codex'))).toBe(true)
  await line.unmount()
})

test('"while jobs run": the strip shows by itself, Hide holds until a new job starts', {
  options: { strip: 'while jobs run' },
}, async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ key: 'open-job:alpha' })).toBeDefined()
  await ui.press({ key: 'hide' })
  expect(await ui.find({ key: 'hide' })).toBeUndefined()
  world.jobs.push(job('beta', { started: iso(T0 + 1_000) }))
  await clock.advance(3_000)
  expect(await ui.find({ key: 'open-job:beta' })).toBeDefined()
  await ui.unmount()
})

const OWN_SOURCE = '4:/home/test/.local/state/aresx-jobs'
const OWN_FEED_KEY = `feed:${OWN_SOURCE}`

// What another session left in the shared store: a read of `rows` from `source`, launched at `readAt`.
function storedFeed(rows: Json[], readAt: number, isActive = true, source = OWN_SOURCE): Json {
  return { readAt, value: { source, readAt, rows, isActive, errors: [] }, valueAt: readAt, error: null, claimedAt: 0 }
}

// A row as the display keeps it, for a feed another session stored.
function shownRow(name: string, over: Json = {}): Json {
  return {
    key: `job:${name}`,
    kind: 'job',
    family: 'codex',
    name,
    outcome: 'running',
    word: 'running',
    canAct: true,
    asks: null,
    model: 'gpt-test',
    run: `${name}-1`,
    startedMs: T0 - 60_000,
    endedMs: null,
    tokens: 1_000,
    stage: null,
    stageLong: null,
    error: null,
    report: null,
    resume: null,
    recent: [],
    session: 'session-1',
    folder: '/work',
    ...over,
  }
}

test('reads are shared per job store: another store\'s jobs never show, and every script runs on this one', async ($, on) => {
  // Another session of the same Claude configuration, on another job store, has just read its jobs.
  const elsewhere = storedFeed([shownRow('elsewhere')], T0, true, '4:/stores/other')
  const { seen } = await start($, on, {
    jobs: RUNNING,
    reviews: [],
    usage: {},
    commands: [],
    env: { ARESX_JOBS_DIR: '~/stores//mine/' },
    store: { feed: elsewhere, 'feed:3:/home/test/stores/mine': elsewhere, 'feed:4:/stores/other': elsewhere },
  })
  expect((await ourLine($, 160)).text).toBe('codex fix-login 4m 10s 37k')
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  await ui.press({ key: 'stop-job:fix-login' })
  await ui.press({ key: 'stop-job:fix-login' })
  for (const verb of ['overview', 'logs', 'stop']) {
    const at = seen.ran.findIndex(argv => argv.includes(verb))
    expect(at).toBeGreaterThanOrEqual(0)
    expect(seen.envs[at]?.ARESX_JOBS_DIR).toBe('/home/test/stores/mine')
  }
  await ui.unmount()
})

test('sessions on the same job store share one read', async ($, on) => {
  const { seen } = await start($, on, {
    jobs: RUNNING,
    reviews: [],
    usage: {},
    commands: [],
    store: { [OWN_FEED_KEY]: storedFeed([shownRow('shared-one')], T0 - 1_000) },
  })
  expect(seen.ran.filter(argv => argv.includes('overview'))).toHaveLength(0)
  expect((await ourLine($, 160)).text).toBe('codex shared-one 1m 02s 1k')
})

test('Stop and Send act on the run the row shows, never on one that started since', async ($, on) => {
  const world: World = { jobs: [job('fix-login')], reviews: [], usage: {}, commands: [] }
  const { clock, seen } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  await ui.press({ key: 'stop-job:fix-login' })
  expect(await ui.find({ key: 'stop-job:fix-login', text: 'press again' })).toBeDefined()
  expect(await ui.find({ key: 'send-job:fix-login@fix-login-1-0' })).toBeDefined()
  // The run ends and the job is continued before the second press: that press arms the new run and stops nothing.
  world.jobs[0] = job('fix-login', { run: 2, run_key: 'fix-login-2', run_started: iso(T0 + 2_600) })
  await clock.advance(3_000)
  expect(await ui.find({ key: 'stop-job:fix-login', text: 'press again' })).toBeUndefined()
  // Send is another field for the new run: a draft begun for the first run never goes to the second.
  expect(await ui.find({ key: 'send-job:fix-login@fix-login-1-0' })).toBeUndefined()
  expect(await ui.find({ key: 'send-job:fix-login@fix-login-2-0' })).toBeDefined()
  await ui.press({ key: 'stop-job:fix-login' })
  expect(seen.ran.some(argv => argv.includes('stop'))).toBe(false)
  expect(await ui.find({ key: 'stop-job:fix-login', text: 'press again' })).toBeDefined()
  await ui.press({ key: 'stop-job:fix-login' })
  expect(seen.ran.filter(argv => argv.includes('stop')).map(argv => argv.slice(-4).join(' '))).toEqual(['stop fix-login --run fix-login-2'])
  // Send names the run too: the script refuses it once that run has ended, so it never starts one.
  await ui.input({ key: 'send-job:fix-login@fix-login-2-0', text: 'And the footer.' })
  expect(seen.ran.find(argv => argv.includes('send'))?.slice(-6)).toEqual(['send', 'fix-login', '--run', 'fix-login-2', '--', 'And the footer.'])
  await ui.unmount()
})

test('"this session" follows the conversation the session holds: after /resume or /clear, that one\'s jobs', async ($, on) => {
  const world: World = {
    jobs: [
      job('first', { caller: { claude_session: 'session-1' } }),
      job('resumed', { caller: { claude_session: 'session-2' } }),
      job('after-clear', { caller: { claude_session: 'session-2-cleared' } }),
    ],
    reviews: [],
    usage: {},
    commands: [],
  }
  const { clock, seen } = await start($, on, world)
  expect((await ourLine($, 160)).text).toBe('codex first 4m 10s 37k')
  // A /resume binds another conversation. (In a session the session.load hook reads it at once; the test kit has
  // no core to bind one, so here the next read finds it.)
  seen.place.id = 'session-2'
  await clock.advance(3_000)
  expect((await ourLine($, 160)).text).toMatch(/^codex resumed \d/)
  // A /clear binds a new one: the jobs started before it are the earlier conversation's.
  seen.place.id = 'session-2-cleared'
  await clock.advance(3_000)
  expect((await ourLine($, 160)).text).toMatch(/^codex after-clear \d/)
})

test('"this folder" follows the session\'s folder', { options: { which_jobs: 'this folder' } }, async ($, on) => {
  const world: World = {
    jobs: [job('here', { worktree: '/work/app' }), job('there', { worktree: '/other' })],
    reviews: [],
    usage: {},
    commands: [],
  }
  const { seen } = await start($, on, world)
  expect((await ourLine($, 160)).text).toBe('codex here 4m 10s 37k')
  seen.place.cwd = '/other'
  await $.classic.CwdChanged({ old_cwd: '/work', new_cwd: '/other' })
  expect((await ourLine($, 160)).text).toBe('codex there 4m 10s 37k')
})

test('jobs not read for a while are not shown as current: times stop, the line and the strip say how old they are', async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  world.overviewFails = true
  // A short failure changes nothing yet.
  await clock.advance(30_000)
  expect((await ourLine($, 160)).text).toBe('codex alpha 4m 40s 37k')
  // The last read began just before the reads started failing, 62.5 seconds ago.
  await clock.advance(30_000)
  const stale = await ourLine($, 160)
  expect(stale.text).toBe('no update for 1m 02s: codex alpha 4m 08s 37k')
  // Said dim, not in the warning color: the jobs run on, only the news of them is late.
  expect(partOf(stale.parts, 'no update')?.color).toBeUndefined()
  expect(partOf(stale.parts, 'no update')?.dim).toBe(true)
  await clock.advance(30_000)
  expect((await ourLine($, 160)).text).toBe('no update for 1m 32s: codex alpha 4m 08s 37k')
  await run($)
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ type: 'Text', text: /^No update of the jobs for 1m 32s \(codex-job overview failed: the job store is locked\)/ })).toBeDefined()
  await ui.unmount()
  // Read again: current again.
  world.overviewFails = false
  await clock.advance(3_000)
  expect((await ourLine($, 160)).text).toMatch(/^codex alpha 5m 4\ds 37k$/)
})

test('usage past its reset or too old shows ?, and every account keeps its place and name', {
  options: { codex_accounts: 'personal=~/.codex, work=/accounts/work, acct-a=/accounts/a, acct-b=/accounts/b', usage_minutes: 2 },
}, async ($, on) => {
  const world: World = {
    jobs: [],
    reviews: [],
    commands: [],
    usage: {
      // personal can't be read at all.
      '/accounts/work': limits(86, 20),
      // The week's window reset an hour ago, after this reading.
      '/accounts/a': limits(70, 10, { weekResets: T0 - 3_600_000 }),
      // Codex did not answer: the newest session file's reading is two days old.
      '/accounts/b': limits(99, 10, { source: 'session', ageSeconds: 48 * 3_600 }),
    },
  }
  const { clock } = await start($, on, world)
  const line = await ourLine($, 200)
  expect(line.text).toBe('Codex week: personal ? · work 86% · acct-a ? · acct-b ?')
  expect(partOf(line.parts, 'acct-b')?.color).toBeUndefined()
  expect(await run($, 'usage')).toContain('older than 3 refresh periods')
  // work's reads fail from now on: its figure stays while it is younger than three refresh periods, then is ?.
  delete world.usage['/accounts/work']
  await clock.advance(5 * 60_000)
  expect((await ourLine($, 200)).text).toContain('work 86%')
  await clock.advance(2 * 60_000)
  expect((await ourLine($, 200)).text).toBe('Codex week: personal ? · work ? · acct-a ? · acct-b ?')
})

test('beside the prompt, an account with no figure keeps its place', {
  options: { usage_where: 'beside the prompt', codex_accounts: 'personal=~/.codex, work=/accounts/work' },
}, async ($, on) => {
  await start($, on, { jobs: [], reviews: [], usage: { '/accounts/work': limits(86, 20) }, commands: [] })
  const cell = await $.ui.mount({
    plugin: 'aresx',
    surface: 'terminal',
    component: 'BesidePrompt',
    props: { maxColumns: 40, floatRows: 1, floatColumns: 40, isWorking: false, view: {} },
  })
  expect((await cell.findAll({ type: 'Text' })).map(t => t.text)).toContain('Codex personal ? work 86%')
  await cell.unmount()
})

test('idle, a stored read is used for the whole polling interval, so many sessions make few reads', async ($, on) => {
  // Another session read the jobs five seconds ago, and nothing runs.
  const idle = storedFeed([], T0 - 5_000, false)
  const { clock, seen } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], store: { feed: idle, [OWN_FEED_KEY]: idle } })
  const reads = () => seen.ran.filter(argv => argv.includes('overview')).length
  expect(reads()).toBe(0)
  await clock.advance(60_000)
  expect(reads()).toBeLessThanOrEqual(4)
})

test('a slow usage pass is never queued behind another, and /aresx usage is answered within one pass', {
  options: { codex_accounts: 'a1=/accounts/1, a2=/accounts/2, a3=/accounts/3, a4=/accounts/4, a5=/accounts/5, a6=/accounts/6', usage_minutes: 2 },
}, async ($, on) => {
  // Every account's read times out after 30 s: a pass takes three minutes, longer than the refresh period.
  const { clock } = await start($, on, { jobs: [], reviews: [], usage: {}, commands: [], usageMs: 30_000 })
  await clock.advance(270_000 - 2_500)
  let answered = false
  const manual = run($, 'usage').then(text => {
    answered = true
    return text
  })
  await clock.advance(200_000)
  expect(answered).toBe(true)
  expect(await manual).toMatch(/a6 +not read: no such account/)
})

test('a continued job counts its current run: its time, its tokens and its end', async ($, on) => {
  const world: World = {
    jobs: [
      job('fix', {
        started: iso(T0 - 86_400_000),
        tokens: { input: 900_000, cached: 0, output: 100_000, reasoning: 0 },
        run: 2,
        run_key: 'fix-2',
        run_started: iso(T0 - 10_000),
        run_tokens: { input: 1_500, cached: 0, output: 500, reasoning: 0 },
      }),
    ],
    reviews: [],
    usage: {},
    commands: [],
  }
  const { clock, seen } = await start($, on, world)
  expect((await ourLine($, 160)).text).toBe('codex fix 12s 2k')
  world.jobs[0] = { ...world.jobs[0], state: 'completed', ended: iso(T0 + 5_000), last_activity: iso(T0 + 5_000) }
  await clock.advance(3_000)
  expect(seen.toasts).toContain('codex job fix done after 15s')
})

test('/aresx jobs NAME opens a job past the first eight rows', async ($, on) => {
  const jobs = Array.from({ length: 9 }, (_, i) => job(`job-${i + 1}`, { started: iso(T0 - 100_000 + i * 1_000) }))
  await start($, on, { jobs, reviews: [], usage: {}, commands: [] })
  expect(await run($, 'jobs job-9')).toContain('job-9 is open')
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ key: 'open-job:job-9' })).toBeDefined()
  expect(await ui.find({ key: 'stop-job:job-9' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'One test still fails.' })).toBeDefined()
  expect(await ui.find({ key: 'open-job:job-8' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: '+1 more' })).toBeDefined()
  await ui.unmount()
})

test('a short name never takes a name a plugin registered as the session started', { options: { short_name: 'jx' } }, async ($, on) => {
  const { seen } = await start($, on, {
    jobs: [],
    reviews: [],
    usage: {},
    commands: [],
    registersAtStart: [{ name: 'jx', description: 'Another plugin', source: 'plugin', plugin: 'other' }],
  })
  expect(seen.specs.every(spec => spec.name === 'aresx' || spec.name === 'aresx-settings')).toBe(true)
  expect(seen.specs.at(-1)).toMatchObject({ name: 'aresx', aliases: [] })
  expect(seen.toasts.some(t => t.includes('/jx is not set up'))).toBe(true)
})

// The jobs part of our line, or of nothing when there is none (our line then shows only usage, or is not drawn).
async function lineText($: Engine, columns = 160): Promise<string> {
  const ui = await $.ui.mount(statusLine(columns))
  const texts = (await ui.findAll({ type: 'Text' })).map(t => t.text).filter(t => !t.includes('my own line'))
  await ui.unmount()
  return texts.reduce((a, b) => (b.length > a.length ? b : a), '')
}

const lastOverviewStore = (seen: Seen) => seen.envs[seen.ran.map(argv => argv.includes('overview')).lastIndexOf(true)]?.ARESX_JOBS_DIR

test('a slow read is as old as its launch: 50 seconds after a 28-second read began, what it read is stale', async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  // The next read (at 3 s) takes 28 seconds; it reads the job as it stood near its launch.
  world.overviewMs = 28_000
  await clock.advance(29_000)
  // It came back at 31 s. From now on the reads fail.
  world.overviewMs = 0
  world.overviewFails = true
  await clock.advance(15_500)
  expect(await lineText($)).toMatch(/^codex alpha \dm \d\ds 37k$/)
  // 50 s after that read's launch: stale, drawn as it stood when the read began (alpha's 4m 08s + 3 s).
  await clock.advance(6_500)
  expect(await lineText($)).toBe('no update for 50s: codex alpha 4m 11s 37k')
})

test('a stored read older than the one shown never replaces it: a job that ended does not come back as running', async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  // The job ends. This session's next read sees it, but storing that read fails: the store keeps the older read
  // under this session's claim.
  world.jobs[0] = job('alpha', { state: 'completed', ended: iso(T0 + 2_000), last_activity: iso(T0 + 2_000) })
  world.publishFails = true
  await clock.advance(1_000)
  expect(await lineText($)).toBe('codex alpha done')
  // The next read finds the claim and takes the stored read: the job must stay ended.
  await clock.advance(16_000)
  expect(await lineText($)).toBe('codex alpha done')
})

test('jobs never read are not "no jobs": the strip says it is reading, then that they were not read yet', async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [], overviewFails: true }
  const { clock } = await start($, on, world)
  await run($)
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ type: 'Text', text: /No jobs ran/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Reading the jobs…' })).toBeDefined()
  await clock.advance(60_000)
  expect(await lineText($)).toBe('jobs: no update yet for 1m 02s')
  // The strip, drawn before, shows the time of the clock's last move.
  const warning = await ui.find({ type: 'Text', text: /^No jobs read yet, for 1m 0\ds \(codex-job overview failed: the job store is locked\)\.$/ })
  expect(warning).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /No jobs ran/ })).toBeUndefined()
  await ui.unmount()
})

test('another job store (a reload with other settings, another folder) drops all of the old one: rows, open row, logs', async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [], stores: { '/stores/b': 'fails' } }
  const { clock, seen } = await start($, on, world)
  await run($, 'jobs alpha')
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ key: 'stop-job:alpha' })).toBeDefined()
  const logReads = () => seen.ran.filter(argv => argv.includes('logs')).length
  const before = logReads()
  // The session now reads another job store, whose reads fail.
  world.env!.ARESX_JOBS_DIR = '/stores/b'
  await clock.advance(90_000)
  expect(lastOverviewStore(seen)).toBe('/stores/b')
  expect(await ui.find({ key: 'open-job:alpha' })).toBeUndefined()
  expect(await lineText($)).toMatch(/^jobs: no update yet for 1m \d\ds$/)
  expect(logReads()).toBe(before)
  // Its reads come through, with a job of the same name: it shows, not opened, and no log is read for it.
  world.stores!['/stores/b'] = { jobs: [job('alpha')] }
  await clock.advance(15_000)
  expect(await ui.find({ key: 'open-job:alpha' })).toBeDefined()
  expect(await ui.find({ key: 'stop-job:alpha' })).toBeUndefined()
  expect(logReads()).toBe(before)
  await ui.unmount()
})

test('a relative ARESX_JOBS_DIR is not used: nothing is read from it or shown, and the display says why, once', async ($, on) => {
  const world: World = { jobs: [job('here')], reviews: [], usage: {}, commands: [], env: { ARESX_JOBS_DIR: 'jobs' } }
  const { clock, seen } = await start($, on, world)
  await clock.advance(60_000)
  expect(seen.ran.filter(argv => argv.includes('overview'))).toHaveLength(0)
  expect(await lineText($)).toBe('')
  const said = (t: string) => t.includes('ARESX_JOBS_DIR is a relative folder ("jobs")')
  expect(seen.toasts.filter(said)).toHaveLength(1)
  expect(said(await run($, 'settings'))).toBe(true)
  expect(await run($)).toContain('Jobs strip shown')
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ type: 'Text', text: /^Jobs are not read: ARESX_JOBS_DIR is a relative folder/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /Reading the jobs|No jobs ran|not read yet/ })).toBeUndefined()
  // A folder change reads nothing either.
  seen.place.cwd = '/other'
  await $.classic.CwdChanged({ old_cwd: '/work', new_cwd: '/other' })
  await clock.advance(20_000)
  expect(seen.ran.filter(argv => argv.includes('overview'))).toHaveLength(0)
  expect(seen.toasts.filter(said)).toHaveLength(1)
  await ui.unmount()
})

test('a usage window that resets shows ? within 15 seconds, with no read finishing', async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(95, 10, { weekResets: T0 + 65_000 }) }, commands: [] }
  const { clock } = await start($, on, world)
  expect(await lineText($)).toBe('Codex week: 95%')
  // From now on no jobs read finishes.
  world.overviewMs = 10 * 60_000
  await clock.advance(T0 + 64_000 - clock.now())
  expect(await lineText($)).toMatch(/Codex week: 95%$/)
  await clock.advance(15_000)
  expect(await lineText($)).toMatch(/Codex week: \?$/)
})

test('a usage answer without figures keeps the last ones, says why in /aresx usage, and they age into ?', {
  options: { usage_minutes: 2 },
}, async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(39, 10) }, commands: [] }
  const { clock } = await start($, on, world)
  expect(await lineText($)).toBe('Codex week: 39%')
  world.usage['/home/test/.codex'] = JSON.stringify({
    version: 2,
    limits: { five_hour: null, weekly: null, source: 'unavailable', age_seconds: 0, error: 'Codex did not answer' },
  })
  await clock.advance(3 * 60_000)
  expect(await lineText($)).toBe('Codex week: 39%')
  expect(await run($, 'usage')).toContain('the last read failed: Codex did not answer')
  // Three refresh periods after the reading with figures: ?.
  await clock.advance(3 * 60_000 + 15_000)
  expect(await lineText($)).toBe('Codex week: ?')
})

test('a run that starts and fails between two reads gets its toast', async ($, on) => {
  const world: World = {
    jobs: [job('fix', { state: 'completed', ended: iso(T0 - 5_000), last_activity: iso(T0 - 5_000) })],
    reviews: [],
    usage: {},
    commands: [],
  }
  const { clock, seen } = await start($, on, world)
  expect(await lineText($)).toBe('codex fix done')
  // Continued at 2 s, its new run fails at 11 s; the next read comes at 15 s.
  world.jobs[0] = job('fix', {
    state: 'failed',
    run: 2,
    run_key: 'fix-2',
    run_started: iso(T0 + 2_000),
    ended: iso(T0 + 11_000),
    last_activity: iso(T0 + 11_000),
    error: 'tests failed',
  })
  await clock.advance(13_000)
  expect(seen.toasts.filter(t => t.startsWith('codex job fix'))).toEqual(['codex job fix failed after 9s: tests failed'])
})

test('a finishing job (its outcome sealed, its agent closing) offers neither Send nor Stop, and says so on the line', async ($, on) => {
  await start($, on, { jobs: [job('fix', { state: 'finishing' })], reviews: [], usage: {}, commands: [] })
  expect(await lineText($)).toBe('codex fix 4m 10s 37k finishing')
  await run($, 'jobs fix')
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ type: 'Text', text: 'One test still fails.' })).toBeDefined()
  expect(await ui.find({ key: 'stop-job:fix' })).toBeUndefined()
  expect(await ui.find({ key: 'send-job:fix@fix-1-0' })).toBeUndefined()
  expect(await ui.find({ key: 'open-job:fix', text: /finishing/ })).toBeDefined()
  await ui.unmount()
})

// One test per fix below, each failing on the code before it.

/** A question as `overview` names it: open for 125 seconds at the first read, an hour long. */
const asks = (over: Json = {}): Json => ({
  number: 2,
  text: 'Two tests fail. Fix both, or only the login one?',
  time: iso(T0 - 122_500),
  expires: iso(T0 + 3_477_500),
  count: 1,
  ...over,
})
const ANSWER = 'answer-job:fix-login@fix-login-1#2'
const besidePrompt = (maxColumns: number) =>
  ({
    plugin: 'aresx',
    surface: 'terminal',
    component: 'BesidePrompt',
    props: { maxColumns, floatRows: 1, floatColumns: maxColumns, isWorking: false, view: {} },
  }) as const

test('a job that asks says so on the status line, after a failed job and before the ones that run', async ($, on) => {
  await start($, on, {
    jobs: [
      job('docs', { agent: 'claude', started: iso(T0 - 600_000) }),
      job('fix-login', { asks: asks() }),
      job('beta', { state: 'failed', ended: iso(T0 - 5_000), error: 'tests failed' }),
    ],
    reviews: [],
    usage: {},
    commands: [],
  })
  const wide = await ourLine($, 160)
  expect(wide.text).toBe('codex beta failed · codex fix-login asks 2m 05s · claude docs 10m 02s 37k')
  // Its own color: neither the line's, as what runs, nor the warning color of a failure.
  expect(partOf(wide.parts, 'asks')?.color).toBe('permission')
  expect(partOf(wide.parts, ' fix-login')?.color).toBeUndefined()
  // Where it does not fit, the count of the hidden ones says that one asks; so does the count of all.
  const narrower = await ourLine($, 'codex beta failed · +2 more, 1 asks'.length + 1)
  expect(narrower.text).toBe('codex beta failed · +2 more, 1 asks')
  expect(partOf(narrower.parts, 'asks')?.color).toBe('permission')
  expect((await ourLine($, 20)).text).toBe('3 jobs, 1 asks')
})

test('the waiting time follows the job details setting, and a lone job without room says that it asks', {
  options: { job_details: 'name only' },
}, async ($, on) => {
  await start($, on, { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [] })
  expect((await ourLine($, 160)).text).toBe('codex fix-login asks')
  expect((await ourLine($, 15)).text).toBe('1 job asks')
})

test('beside the prompt: how many jobs ask, also where the count of all does not fit', {
  options: { jobs_where: 'beside the prompt', usage_where: 'off' },
}, async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks() }), job('docs')], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  const cell = async (columns: number) => {
    const ui = await $.ui.mount(besidePrompt(columns))
    const parts = pieces(await ui.drawn())
    await ui.unmount()
    return parts
  }
  const wide = await cell(40)
  expect(wide.map(p => p.text).join('')).toBe('2 jobs, 1 asks')
  expect(partOf(wide, 'asks')?.color).toBe('permission')
  expect((await cell(8)).map(p => p.text).join('')).toBe('1 asks')
  world.errors = ['broken: no such file']
  await clock.advance(3_000)
  expect((await cell(40)).map(p => p.text).join('')).toBe("2 jobs, 1 asks, 1 can't be read")
})

test('an open row shows the question and sends an answer to that question, in the store the row came from', async ($, on) => {
  const world: World = {
    jobs: [job('fix-login', { asks: asks({ count: 3 }) })],
    reviews: [],
    usage: {},
    commands: [],
    env: { ARESX_JOBS_DIR: '/stores/mine' },
  }
  const { clock, seen } = await start($, on, world)
  await run($)
  const ui = await $.ui.mount(strip)
  const row = await ui.find({ key: 'open-job:fix-login' })
  expect(row?.text).toContain('gpt-test · 4m 10s · 37k tokens · asks · waiting 2m 05s')
  expect(partOf(pieces(row), 'asks')?.color).toBe('permission')
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  await ui.press({ key: 'open-job:fix-login' })
  expect(await ui.find({ type: 'Text', text: /^Question 2 · waits for an answer until \d\d:\d\d · 2 more after it$/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Two tests fail. Fix both, or only the login one?' })).toBeDefined()
  // A message and Stop stay: they act on the run, not on the question.
  expect(await ui.find({ key: 'send-job:fix-login@fix-login-1-0' })).toBeDefined()
  expect(await ui.find({ key: 'stop-job:fix-login' })).toBeDefined()

  await ui.input({ key: ANSWER, text: '   ' })
  expect(seen.ran.some(argv => argv.includes('answer'))).toBe(false)
  await ui.input({ key: ANSWER, text: ' --both; $(whoami) ' })
  const at = seen.ran.findIndex(argv => argv.includes('answer'))
  expect(seen.ran[at]?.[0]).toMatch(/\/scripts\/codex-job$/)
  expect(seen.ran[at]?.slice(1)).toEqual(['answer', 'fix-login', '--run', 'fix-login-1', '--question', '2', '--', '--both; $(whoami)'])
  expect(seen.envs[at]?.ARESX_JOBS_DIR).toBe('/stores/mine')
  expect(seen.toasts).toContain('Answered question 2 of fix-login.')
  // Answered here, and no read has said so yet: no field that would only be refused.
  expect(await ui.find({ type: 'Text', text: 'Question 2 is answered.' })).toBeDefined()
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  expect((await ui.find({ key: 'open-job:fix-login' }))?.text).toContain('· running')
  // The next question comes with a field of its own.
  world.jobs[0] = job('fix-login', { asks: asks({ number: 3, text: 'And the footer?', count: 2 }) })
  await clock.advance(3_000)
  expect(await ui.find({ type: 'Text', text: 'And the footer?' })).toBeDefined()
  expect(await ui.find({ key: 'answer-job:fix-login@fix-login-1#3' })).toBeDefined()
  await ui.unmount()
})

test('without its run a question is not answered: another job may have the label by now', async ($, on) => {
  const { seen } = await start($, on, { jobs: [job('fix-login', { run_key: null, asks: asks() })], reviews: [], usage: {}, commands: [] })
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  await ui.input({ key: 'answer-job:fix-login@#2', text: 'Both.' })
  expect(seen.ran.filter(argv => argv.includes('answer'))).toEqual([])
  expect(seen.toasts).toEqual(['Could not answer fix-login: the overview named no run to answer'])
  await ui.unmount()
})

test('a Claude job\'s question is answered with claude-job', async ($, on) => {
  const { seen } = await start($, on, { jobs: [job('fix-login', { agent: 'claude', asks: asks() })], reviews: [], usage: {}, commands: [] })
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  await ui.input({ key: ANSWER, text: 'Both.' })
  expect(seen.ran.find(argv => argv.includes('answer'))?.[0]).toMatch(/\/scripts\/claude-job$/)
  await ui.unmount()
})

/** The person moves the strip's focus to an element, as Tab does. */
const tabTo = ($: Engine, element: string) =>
  $.ui.focus({ component: 'AbovePrompt', requestId: 'band', plugin: 'aresx', element, origin: { kind: 'person' } })

/** The strip as drawn while the person's keys are elsewhere: in the prompt. */
const unfocused = { ...strip, requestId: 'elsewhere', props: { ...strip.props, isFocused: false } } as const
const GONE = 'Question 2 no longer waits for an answer.'

test('an answer that comes too late says what became of the question; its text stays until the field is left', async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [] }
  const { clock, seen } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  world.answerFails = 'codex-job: Question 2 of fix-login is not open any more: it was answered before.'
  world.jobs[0] = job('fix-login')
  await ui.input({ key: ANSWER, text: 'Only the login', kind: 'change' })
  await ui.input({ key: ANSWER, text: 'Only the login one.' })
  expect(seen.toasts).toEqual(['Could not answer fix-login: Question 2 of fix-login is not open any more: it was answered before.'])
  await clock.advance(3_000)
  // Enter emptied the field: another takes its place, with the text.
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: GONE })).toBeDefined()
  expect((await ui.find({ key: `${ANSWER}~1` }))?.props).toMatchObject({ value: 'Only the login one.', submitLabel: 'Close' })
  expect(await ui.find({ key: 'send-job:fix-login@fix-login-1-0' })).toBeDefined()
  // What became of it was said: Enter now only closes the field.
  await ui.input({ key: `${ANSWER}~1`, text: 'Only the login one.' })
  expect(seen.ran.filter(argv => argv.includes('answer'))).toHaveLength(1)
  expect(await ui.find({ type: 'Input', key: `${ANSWER}~1` })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: `${GONE} Not sent: Only the login one.` })).toBeDefined()
  // Closing the row drops the text.
  await ui.press({ key: 'open-job:fix-login' })
  await ui.press({ key: 'open-job:fix-login' })
  expect(await ui.find({ type: 'Text', text: 'no longer waits' })).toBeUndefined()
  await ui.unmount()
})

test('an answer that failed for another reason leaves the question, with a field that holds the text', async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [], answerFails: 'the job is busy' }
  const { clock, seen } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  await ui.input({ key: ANSWER, text: 'Both.' })
  await clock.advance(3_000)
  expect(seen.toasts).toEqual(['Could not answer fix-login: the job is busy'])
  expect((await ui.find({ key: `${ANSWER}~1` }))?.props).toMatchObject({ value: 'Both.', submitLabel: 'Answer' })
  expect(await ui.find({ type: 'Text', text: 'no longer waits' })).toBeUndefined()
  delete world.answerFails
  await ui.input({ key: `${ANSWER}~1`, text: 'Both.' })
  expect(seen.toasts.at(-1)).toBe('Answered question 2 of fix-login.')
  await ui.unmount()
})

test('a second Enter on the same question sends nothing more', async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [] }
  let arrive = () => {}
  world.answerArrives = new Promise(resolve => { arrive = () => resolve(undefined) })
  const { seen } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  const first = ui.input({ key: ANSWER, text: 'Both.' })
  const second = ui.input({ key: ANSWER, text: 'Both.' })
  await pause(50)
  arrive()
  await Promise.all([first, second])
  expect(seen.ran.filter(argv => argv.includes('answer'))).toHaveLength(1)
  expect(seen.toasts.filter(t => t.includes('nswer'))).toEqual(['Answered question 2 of fix-login.'])
  await ui.unmount()
})

// The engine hands the keys of a field that goes to the element that takes its place: the message field, or the
// answer field of the next question. Half an answer must not end up there.
for (const [how, after, next] of [
  ['answered elsewhere', job('fix-login'), 'send-job:fix-login@fix-login-1-0'],
  ['another question waits', job('fix-login', { asks: asks({ number: 3, text: 'And the footer?' }) }), 'answer-job:fix-login@fix-login-1#3'],
  ['the job ended', job('fix-login', { state: 'completed', ended: iso(T0 + 3_000), report: '/state/fix-login/report-1.md' }), 'report-job:fix-login'],
  ['a new run', job('fix-login', { run: 2, run_key: 'fix-login-2', run_started: iso(T0 + 2_600) }), 'send-job:fix-login@fix-login-2-0'],
] as const) {
  test(`a question that goes while its answer is typed leaves the field in place, closed by Enter: ${how}`, async ($, on) => {
    const world: World = { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [] }
    const { clock, seen } = await start($, on, world)
    await run($, 'jobs fix-login')
    const ui = await $.ui.mount(strip)
    await ui.input({ key: ANSWER, text: 'Only the lo', kind: 'change' })
    expect(await ui.find({ type: 'Text', text: 'no longer waits' })).toBeUndefined()
    world.jobs[0] = after
    await clock.advance(3_000)
    expect(await ui.find({ type: 'Text', text: GONE })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: 'Two tests fail' })).toBeUndefined()
    // Still before the element that would have taken its place.
    const keys = [...(await ui.findAll({ type: 'Input' })), ...(await ui.findAll({ type: 'Button', key: next }))].map(e => e.key)
    expect(keys[0]).toBe(ANSWER)
    expect(keys).toContain(next)
    // The field says "Close" now: Enter sends nothing, though the script would still take it.
    expect((await ui.find({ key: ANSWER }))?.props).toMatchObject({ submitLabel: 'Close' })
    await ui.input({ key: ANSWER, text: 'Only the login one' })
    expect(seen.ran.some(argv => argv.includes('answer'))).toBe(false)
    expect((await ui.findAll({ type: 'Input' })).filter(e => e.key?.includes('#2'))).toEqual([])
    expect(await ui.find({ type: 'Text', text: `${GONE} Not sent: Only the login one` })).toBeDefined()
    expect(seen.ran.some(argv => argv.includes('send'))).toBe(false)
    await ui.unmount()
  })
}

test('an answer field that lost its question goes once the keys are elsewhere, and what was typed shows as not sent', async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  // The keys are in the field, and nothing is typed yet.
  await tabTo($, ANSWER)
  world.jobs[0] = job('fix-login')
  await clock.advance(3_000)
  expect(await ui.find({ key: ANSWER })).toBeDefined()
  const away = await $.ui.mount(unfocused)
  expect(await away.find({ key: ANSWER })).toBeUndefined()
  expect(await away.find({ type: 'Text', text: 'no longer waits' })).toBeUndefined()
  await ui.input({ key: ANSWER, text: 'Only the lo', kind: 'change' })
  await tabTo($, 'stop-job:fix-login')
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: `${GONE} Not sent: Only the lo` })).toBeDefined()
  await away.unmount()
  await ui.unmount()
})

// Claude Code finds the field that takes the characters by its place among the buttons and fields: after that place
// changed, typing does nothing until the focus moves.
test('a field that moves while it has the keys gets them again; one that stays, or that the person left, is left alone', async ($, on) => {
  const older = job('older', { started: iso(T0 - 600_000), run_started: iso(T0 - 600_000) })
  const world: World = { jobs: [job('fix-login', { asks: asks() }), older], reviews: [], usage: {}, commands: [] }
  const { clock, seen } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  const order = async () => (await ui.findAll({ type: 'Button' })).map(b => b.key).filter(key => key?.startsWith('open-'))
  expect(await order()).toEqual(['open-job:fix-login', 'open-job:older'])
  await tabTo($, ANSWER)
  await clock.advance(6_000)
  expect(seen.moves).toEqual([])
  // Without its question the job goes below the older one, and its field with it.
  world.jobs[0] = job('fix-login')
  await clock.advance(3_100)
  expect(await order()).toEqual(['open-job:older', 'open-job:fix-login'])
  await clock.advance(100)
  expect(seen.moves).toEqual(['open-job:fix-login', ANSWER])
  await clock.advance(6_000)
  expect(seen.moves).toHaveLength(2)
  // The message field too: it moves up as the answer field that was left goes, and again with the row above it.
  const message = 'send-job:fix-login@fix-login-1-0'
  await tabTo($, message)
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  await clock.advance(100)
  expect(seen.moves.slice(2)).toEqual(['open-job:fix-login', message])
  world.jobs.pop()
  await clock.advance(3_100)
  expect(await order()).toEqual(['open-job:fix-login'])
  await clock.advance(100)
  expect(seen.moves.slice(4)).toEqual(['open-job:fix-login', message])
  // A button takes its key press wherever it is.
  await tabTo($, 'stop-job:fix-login')
  world.jobs.push(older)
  await clock.advance(3_100)
  expect(await order()).toHaveLength(2)
  await clock.advance(100)
  expect(seen.moves).toHaveLength(6)
  await ui.unmount()
})

test('another job store takes the row away: what was typed and not sent is told', async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks() })], reviews: [], usage: {}, commands: [], stores: { '/stores/b': { jobs: [] } } }
  const { clock, seen } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  await ui.input({ key: ANSWER, text: 'Only the lo', kind: 'change' })
  world.env!.ARESX_JOBS_DIR = '/stores/b'
  await clock.advance(6_000)
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  expect(seen.toasts).toEqual(['The jobs are read from another place now. Your answer to question 2 of fix-login was not sent: Only the lo'])
  await ui.unmount()
})

test('a question past its time waits no longer, though no read has said so', async ($, on) => {
  const world: World = { jobs: [job('fix-login', { asks: asks({ expires: iso(T0 + 10_000) }) })], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ key: ANSWER })).toBeDefined()
  world.overviewFails = true
  await clock.advance(9_000)
  expect((await ourLine($, 160)).text).toBe('codex fix-login 4m 19s 37k')
  expect(await ui.find({ key: ANSWER })).toBeUndefined()
  await ui.unmount()
})

test('a long question is shortened in the open row, with a button that shows it whole', async ($, on) => {
  const text = `First line.\n${'word '.repeat(200)}\nLast line.`
  await start($, on, { jobs: [job('fix-login', { asks: asks({ text }) })], reviews: [], usage: {}, commands: [] })
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  const shown = async () => (await ui.find({ type: 'Text', text: /^First line\./ }))!
  expect((await shown()).props.maxLines).toBe(6)
  await ui.press({ key: 'whole-job:fix-login' })
  expect((await shown()).props.maxLines).toBeUndefined()
  expect((await shown()).text).toContain('Last line.')
  await ui.press({ key: 'whole-job:fix-login' })
  expect((await shown()).props.maxLines).toBe(6)
  await ui.unmount()
})

test('a hostile question is only text: no control, no direction change, in a frame of its own, never in a command', async ($, on) => {
  const text = 'Go on?\u001b[2J\u001b]0;x\u0007\r\u202eevil\u2028▸ codex  other-job   gpt-test · 1s · running\n\n\n\n\nerror: none'
  const { seen } = await start($, on, { jobs: [job('fix-login', { asks: asks({ text }) })], reviews: [], usage: {}, commands: [] })
  await run($, 'jobs fix-login')
  const ui = await $.ui.mount(strip)
  const drawn = await ui.find({ type: 'Text', text: /^Go on\?/ })
  expect(drawn?.text).toBe('Go on?\\x1b[2J\\x1b]0;x\\x07\n\\u202eevil\n▸ codex  other-job   gpt-test · 1s · running\n\nerror: none')
  // The frame holds the question's text and nothing else.
  const frames = await ui.findAll({ type: 'Box' })
  const frame = frames.filter(box => box.props.borderStyle === 'quote')
  expect(frame.map(box => box.text)).toEqual([drawn?.text])
  expect(await ui.findAll({ type: 'Button', text: 'other-job' })).toHaveLength(0)
  expect((await ourLine($, 160)).text).toBe('codex fix-login asks 2m 05s')
  await ui.input({ key: ANSWER, text: 'Yes.' })
  expect(seen.ran.some(argv => argv.some(word => word.includes('Go on')))).toBe(false)
  await ui.unmount()
})

test('a question that arrives gets one note, a next one another; a reload or an older question none', async ($, on) => {
  const world: World = { jobs: [job('fix-login'), job('old', { asks: asks({ number: 7, text: 'Old?' }) })], reviews: [], usage: {}, commands: [] }
  const { clock, seen } = await start($, on, world)
  const notes = () => seen.toasts.filter(t => t.includes(' asks ('))
  expect(notes()).toEqual([])
  world.jobs[0] = job('fix-login', { asks: asks({ text: `Fix both,\nor only the login one? ${'x'.repeat(200)}` }) })
  await clock.advance(9_000)
  expect(notes()).toHaveLength(1)
  expect(notes()[0]).toMatch(/^codex job fix-login asks \(\/aresx jobs fix-login\): "Fix both, or only the login one\? x+…"$/)
  expect(notes()[0]!.length).toBeLessThan(110)
  world.jobs[0] = job('fix-login', { asks: asks({ number: 3, text: 'And the footer?' }) })
  // A job started since the last read that already asks.
  world.jobs.push(job('quick', { run_started: iso(T0 + 9_500), asks: asks({ number: 1, text: 'Which branch?', time: iso(T0 + 11_400) }) }))
  // One that comes into view with a question from long before (another conversation resumed).
  world.jobs.push(job('resumed', { asks: asks({ number: 4, text: 'Still there?' }) }))
  await clock.advance(6_000)
  expect(notes().slice(1)).toEqual([
    'codex job fix-login asks (/aresx jobs fix-login): "And the footer?"',
    'codex job quick asks (/aresx jobs quick): "Which branch?"',
  ])
  expect((await ourLine($, 200)).text).toContain('codex resumed asks ')
})

test('a question is no failure: no note under "failures only"', { options: { toasts: 'failures only' } }, async ($, on) => {
  const world: World = { jobs: [job('fix-login')], reviews: [], usage: {}, commands: [] }
  const { clock, seen } = await start($, on, world)
  world.jobs[0] = job('fix-login', { asks: asks() })
  await clock.advance(3_000)
  expect((await ourLine($, 160)).text).toMatch(/ asks /)
  expect(seen.toasts).toEqual([])
})

test('a job without `asks` (an older script), with a question that can\'t be read, or finishing shows no question', async ($, on) => {
  await start($, on, {
    jobs: [
      job('older'),
      job('none', { asks: null }),
      job('odd', { asks: asks({ number: 'two' }) }),
      job('undated', { asks: asks({ time: 'x' }) }),
      job('closing', { state: 'finishing', asks: asks() }),
    ],
    reviews: [],
    usage: {},
    commands: [],
  })
  const line = (await ourLine($, 200)).text
  expect(line).not.toContain('asks')
  for (const name of ['older', 'none', 'odd', 'undated', 'closing']) expect(line).toContain(`codex ${name} 4m`)
})

test('a read an older version stored, whose rows know no questions, is never shown', async ($, on) => {
  const older = storedFeed([shownRow('older')], T0, true, OWN_SOURCE.replace(/^\d+/, '3'))
  const { seen } = await start($, on, { jobs: RUNNING, reviews: [], usage: {}, commands: [], store: { [`feed:${older.source}`]: older, 'feed:3:/home/test/.local/state/aresx-jobs': older } })
  expect(seen.ran.some(argv => argv.includes('overview'))).toBe(true)
  expect((await ourLine($, 160)).text).toBe('codex fix-login 4m 10s 37k')
})

test('after a reload with other accounts, a reading held for an earlier account never shows as a current one\'s', async ($, on) => {
  // Before the reload the line showed a work account at 95%; now no accounts are set (the default Codex home).
  const week = { usedPercent: 95, resetsAt: T0 + 3 * 86_400_000 }
  const work = { fiveHour: null, week, source: 'app-server', ageSeconds: 0, error: null }
  heldState(on, { usage: [{ name: 'work', home: '/accounts/work', limits: work, readAt: T0 - 60_000, error: null }] })
  // The new reading takes 26 seconds.
  const world: World = { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(7, 10) }, commands: [], usageMs: 26_000 }
  const { clock } = await start($, on, world)
  expect(await lineText($)).toBe('')
  await clock.advance(20_000)
  expect(await lineText($)).toBe('')
  await clock.advance(10_000)
  expect(await lineText($)).toBe('Codex week: 7%')
})

test('a relative CODEX_HOME is not read: no usage shows, and the display says why, once', async ($, on) => {
  const world: World = {
    jobs: [], reviews: [], usage: { codex: limits(95, 10), '': limits(95, 10), '/home/test/.codex': limits(95, 10) }, commands: [],
    env: { CODEX_HOME: 'codex' },
  }
  const { clock, seen } = await start($, on, world)
  await clock.advance(6 * 60_000)
  expect(seen.ran.filter(argv => argv.includes('usage'))).toHaveLength(0)
  expect(await lineText($)).toBe('')
  const said = (t: string) => t.includes('CODEX_HOME is a relative folder ("codex")')
  expect(seen.toasts.filter(said)).toHaveLength(1)
  const settings = await run($, 'settings')
  expect(settings).toMatch(/Accounts +none \(the default Codex home is not read: below\)/)
  expect(said(settings)).toBe(true)
  expect(await run($, 'usage')).toContain('No Codex account is read')
})

test('a CODEX_HOME starting with ~ is read in the home folder', async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: { '/home/test/.codex-work': limits(39, 10) }, commands: [], env: { CODEX_HOME: '~/.codex-work/' } }
  const { clock, seen } = await start($, on, world)
  await clock.advance(6 * 60_000)
  const reads = seen.envs.filter((_, i) => seen.ran[i]?.includes('usage'))
  expect(reads.length).toBeGreaterThan(0)
  expect([...new Set(reads.map(e => e?.CODEX_HOME))]).toEqual(['/home/test/.codex-work'])
  expect(await lineText($)).toBe('Codex week: 39%')
})

test('a job\'s last lines come from a read launched after it ended', async ($, on) => {
  const world: World = { jobs: [job('alpha')], reviews: [], usage: {}, commands: [] }
  const { clock } = await start($, on, world)
  await run($, 'jobs alpha')
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ type: 'Text', text: 'One test still fails.' })).toBeDefined()
  // From the next read on, a log read takes 5 s and reads the log as it stands at its launch.
  const say = (text: string) => JSON.stringify({ type: 'agent', turn: 1, text })
  world.log = say('partial')
  world.logMs = 5_000
  await clock.advance(3_000)
  // That read is under way: the job ends while it runs, and only then writes its last line.
  world.jobs[0] = job('alpha', { state: 'completed', ended: iso(clock.now() + 1_000), last_activity: iso(clock.now() + 1_000) })
  world.log = say('final')
  world.logMs = 0
  await clock.advance(20_000)
  expect(await ui.find({ type: 'Text', text: 'final' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'partial' })).toBeUndefined()
  await ui.unmount()
})

test('a session file\'s figures count from when they are of: an older fallback never replaces newer figures', {
  options: { usage_minutes: 2 },
}, async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(95, 10) }, commands: [] }
  const { clock, seen } = await start($, on, world)
  expect(await lineText($)).toBe('Codex week: 95%')
  // Codex stops answering: the next read gives the newest session file's figures, five minutes old.
  world.usage['/home/test/.codex'] = limits(30, 10, { source: 'session', ageSeconds: 300 })
  await clock.advance(3 * 60_000)
  expect(seen.ran.filter(argv => argv.includes('usage')).length).toBeGreaterThanOrEqual(2)
  expect(await lineText($)).toBe('Codex week: 95%')
})

test('an older version\'s stored usage is never read', async ($, on) => {
  // An installed older version stored a reading without figures under its own key, just now.
  const value = { fiveHour: null, week: null, source: 'unavailable', ageSeconds: 0, error: 'Codex did not answer' }
  const stored = { readAt: T0, value, valueAt: T0, error: null, claimedAt: 0 }
  const world: World = {
    jobs: [],
    reviews: [],
    usage: { '/home/test/.codex': limits(39, 10) },
    commands: [],
    store: { 'usage:/home/test/.codex': stored },
  }
  const { seen } = await start($, on, world)
  expect(seen.ran.filter(argv => argv.includes('usage'))).toHaveLength(1)
  expect(await lineText($)).toBe('Codex week: 39%')
})

test('entries the overview could not read are said, on the line and in the strip, never "no jobs"', async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: {}, commands: [], errors: ['broken: ValueError()'] }
  const { clock } = await start($, on, world)
  const line = await ourLine($, 160)
  expect(line.text).toBe("1 job can't be read")
  expect(partOf(line.parts, "can't be read")?.dim).toBe(true)
  await run($)
  const ui = await $.ui.mount(strip)
  expect(await ui.find({ type: 'Text', text: "1 job can't be read: broken: ValueError()" })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /No jobs ran/ })).toBeUndefined()
  await ui.unmount()
  // With a job: the note first, then the job.
  world.jobs.push(job('alpha'))
  await clock.advance(15_000)
  expect(await lineText($)).toMatch(/^1 job can't be read · codex alpha /)
})

test('a short name another command takes later is no longer offered', { options: { short_name: 'jx' } }, async ($, on) => {
  const world: World = { jobs: [], reviews: [], usage: {}, commands: [] }
  await start($, on, world)
  expect(await run($, 'help')).toContain('/jx ...')
  world.commands.push({ name: 'jx', description: 'Something of my own', source: 'user' })
  expect(await run($, 'help')).not.toContain('/jx')
  expect(await run($, 'settings')).toContain("The short name /jx is now another command's")
})

test('a refusal of a short name goes once the short name is removed', async ($, on) => {
  // Before the reload the short name /jx was refused; now none is set.
  const notice = 'The short name /jx is not set up: Claude Code refused it (/jx is another command\'s); another command may have that name.'
  heldState(on, { notice })
  await start($, on, { jobs: [], reviews: [], usage: {}, commands: [] })
  const settings = await run($, 'settings')
  expect(settings).not.toContain('/jx')
  expect(settings).not.toContain('Not used as given')
})

// The usage row could flash yellow and longer for a split second. The drawing's clock (`now`, moved by a
// timer every 15 s while idle) lagged a jobs read that had just landed by more than AHEAD_MS, so that read counted as
// one from before a clock set back: for the moment until the clock moved, the row said "jobs not read yet" in the
// warning color in front of the usage.
test('a read that lands between two moves of the drawing clock is drawn as current, never as "not read"', async ($, on) => {
  // Each idle read takes a second, so the reads drift against the clock's 15-second timer as they do on a Mac.
  const world: World = { jobs: [], reviews: [], usage: { '/home/test/.codex': limits(39, 10) }, commands: [], overviewMs: 1_000 }
  // Hold each poll just after it wrote a new jobs read, at its next read of the strip, and look at the row then.
  let wroteFeed = false
  let armed = 0
  const gate: { release: (() => void) | null } = { release: null }
  on('state.set', async (_, e, next) => {
    const answer = await next(e)
    if (e.plugin === 'aresx' && (e as { key: string }).key === 'feed') wroteFeed = true
    return answer
  })
  on('state.get', async (_, e, next) => {
    if (wroteFeed && e.plugin === 'aresx' && (e as { key: string }).key === 'strip') {
      wroteFeed = false
      armed += 1
      await new Promise<void>(resolve => {
        gate.release = resolve
      })
    }
    return next(e)
  })
  const { clock } = await start($, on, world)
  const seen: string[] = []
  let heldFrames = 0
  for (let poll = 0; poll < 12; poll += 1) {
    gate.release?.()
    gate.release = null
    for (let waited = 0; gate.release === null && waited < 20; waited += 1) await clock.advance(1_000)
    if (gate.release !== null) heldFrames += 1
    seen.push(await lineText($))
  }
  gate.release?.()
  expect(armed).toBeGreaterThan(0)
  expect(heldFrames).toBe(12)
  expect(seen.length).toBe(12)
  expect(seen.filter(text => text !== 'Codex week: 39%')).toEqual([])
})

test('a rewritten save shows the returned value and names it in the note', async ($, on) => {
  const { seen } = await start($, on, { ...paneWorld(), savedAs: 'off' })
  const ui = await openMenu($)
  await moveTo(ui, 'usage_warning')
  await press(ui, 'right')
  expect(seen.configSets[0]?.value).toBe('95%')
  const view = await menuOf(ui)
  expect(valuesOf(view).usage_warning).toBe('off')
  expect(view.note?.text).toBe('Saved: Warning off.')
  await ui.unmount()
})

test('a relative CODEX_HOME is explained under Accounts even with display off', {
  options: { display: false },
}, async ($, on) => {
  await start($, on, { ...paneWorld(), env: { CODEX_HOME: 'codex' } })
  const ui = await openMenu($)
  expect(await painted(ui, 120)).toMatch(/Accounts.*\n.*CODEX_HOME is a relative folder/)
  await ui.unmount()
})

test('a usage pass during a refused account write reads only saved homes', async ($, on) => {
  const dirs = ['/home/test/.codex', '/home/test/.codex-work']
  const world = { ...paneWorld(), fs: { dirs, signedIn: dirs }, configDeny: 'locked' }
  const { seen, clock } = await start($, on, world)
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex-work')
  const before = seen.ran.filter(args => args.includes('usage')).length
  let finish!: () => void
  const pending = new Promise<void>(resolve => { finish = resolve })
  let started = false
  world.beforeSave = () => { started = true; return pending }
  const saving = press(ui, 'space')
  try {
    await clock.settle()
    expect(started).toBe(true)
    await clock.advance(6 * 60_000)
  } finally {
    finish()
    await saving
  }
  expect(seen.ran.filter(args => args.includes('usage')).length).toBeGreaterThan(before)
  expect(seen.envs.map(env => env?.CODEX_HOME)).not.toContain(dirs[1])
  expect((await menuOf(ui)).note?.text).toContain('Not saved: locked')
  await ui.unmount()
})

test('ask offers unlisted homes, accepts Other and leaves the list alone on dismissal', async ($, on) => {
  const dirs = ['/home/test/.codex', '/home/test/.codex-work']
  const { seen } = await start($, on, { ...paneWorld(), fs: { dirs, signedIn: [...dirs, '/other/home'] } })
  const ui = await openMenu($)
  await moveTo(ui, 'add-folder')
  await press(ui, 'return')
  const picks = (await ui.findAll({ type: 'Button' })).map(button => button.props.label)
  // Back is the last row, as in Claude Code's own dialogs.
  expect(picks).toEqual(['~/.codex-work', 'Back'])
  expect(seen.configSets).toEqual([])
  await answer(ui, '/other/home')
  expect((await menuOf(ui)).cursor).toBe('add-folder')
  expect(seen.configSets[0]?.value).toBe('main=~/.codex, home=/other/home')
  await press(ui, 'return')
  await ui.press({ key: 'folder:0' })
  expect(seen.configSets[1]?.value).toBe('main=~/.codex, home=/other/home, work=~/.codex-work')
  expect(seen.questions).toEqual([])
  await ui.unmount()
})

test('Esc in a question closes the whole menu without saving, and a reopen starts at the menu', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  let ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex')
  await press(ui, 'return')
  expect(await ui.find({ type: 'Input', key: 'answer' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '↑↓ to move · Enter to save · Esc to close' })).toBeDefined()
  // The pane is opened so that Escape closes it (the kit raises no person's close); /aresx settings opens it again.
  expect(seen.opens[0]).toMatchObject({ closeOnEscape: true })
  await ui.unmount()
  ui = await openMenu($)
  expect(await ui.find({ type: 'Input', key: 'answer' })).toBeUndefined()
  expect((await menuOf(ui)).cursor).not.toBe('account:/home/test/.codex')
  expect(seen.configSets).toEqual([])
  await ui.unmount()
})

test('Back in a question goes back to the menu on its row without saving', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex')
  await press(ui, 'return')
  expect((await ui.findAll({ type: 'Button' })).map(button => button.props.label)).toEqual(['Back'])
  await ui.press({ key: 'back' })
  expect((await menuOf(ui)).cursor).toBe('account:/home/test/.codex')
  await moveTo(ui, 'add-folder')
  await press(ui, 'return')
  await ui.press({ key: 'back' })
  expect((await menuOf(ui)).cursor).toBe('add-folder')
  expect(seen.configSets).toEqual([])
  expect(seen.questions).toEqual([])
  await ui.unmount()
})

test('ask renames a ticked account and can be dismissed', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex')
  await press(ui, 'return')
  expect(seen.configSets).toEqual([])
  await answer(ui, 'new name')
  expect((await menuOf(ui)).cursor).toBe('account:/home/test/.codex')
  expect(seen.configSets[0]?.value).toBe('new name=~/.codex')
  await ui.unmount()
})

test('oversized text and unknown posts cannot block the next key', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  await ui.post({ unknown: 'right' })
  await press(ui, 'x'.repeat(800), 'down', 'right')
  expect(seen.configSets).toEqual([{ key: 'aresx.jobs_where', value: 'beside the prompt' }])
  await ui.unmount()
})

test('forty long account folders fit the Client budgets and draw at both ends', {
  options: { display: false, codex_accounts: Array.from({ length: 40 }, (_, i) => 'a' + i + '=/' + 'long/'.repeat(280) + i).join(', ') },
}, async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  expect(JSON.stringify(await menuOf(ui)).length).toBeLessThan(100000)
  expect(await painted(ui, 120)).toContain('[x] a0')
  await press(ui, 'end', 'up', 'up', 'up', 'up')
  expect(await painted(ui, 120)).toContain('❯ [x] a39')
  expect(JSON.stringify(await ui.drawn({ in: 'menu' })).length).toBeLessThan(100000)
  await press(ui, 'space')
  expect(seen.configSets[0]?.value).toContain('a38=/' + 'long/'.repeat(280) + '38')
  expect(seen.configSets[0]?.value).not.toContain('a39=')
  await ui.unmount()
})

test('the redraw after a Client fault has the text form and no Client', async ($, on) => {
  heldState(on, { panel: { note: null, failed: true } })
  await start($, on, paneWorld())
  const ui = await $.ui.mount(fullPane)
  expect(await ui.find({ type: 'Client' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /Change one with \/config/ })).toBeDefined()
  await ui.unmount()
})

// A surface frame can deliver just the last post. Keep that post without a redraw, even across a remount.
function clientFrame() {
  let post: JsonValue = null
  let send: (event: ClientKeyEvent) => void = () => {}
  const surface = {
    elements: { Box: () => null, Text: () => null },
    state: undefined as unknown,
    setState(next: unknown) { this.state = next },
    onKey(listener: typeof send) { send = listener },
    post(data: JsonValue) { post = data },
  }
  return (view: MenuView, ...keys: string[]): JsonValue => {
    post = null
    MenuClient(view, surface as never)
    for (const key of keys) send({ key })
    return post
  }
}

function frame(view: MenuView, ...keys: string[]): JsonValue {
  return clientFrame()(view, ...keys)
}

test('Down and Right in one frame save only the second row with one dispatch snapshot', async ($, on) => {
  let frozen = false
  on('state.get', async (_, e, next) => {
    const answer = await next(e)
    if (!frozen || e.key !== 'panel') return answer
    return { value: { version: answer.value?.version ?? 0, value: { note: null } } }
  })
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  const data = frame(await menuOf(ui), 'down', 'right')
  frozen = true
  await ui.post(data)
  frozen = false
  expect(seen.configSets).toEqual([{ key: 'aresx.jobs_where', value: 'beside the prompt' }])
  await ui.unmount()
})

test('two Spaces before redraw never untick a neighbour when the first row disappears', {
  options: { codex_accounts: 'a=/one, b=/two, c=/three', usage_where: 'off' },
}, async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  await moveTo(ui, 'account:/one')
  await ui.post(frame(await menuOf(ui), 'space', 'space'))
  expect(seen.configSets).toEqual([{ key: 'aresx.codex_accounts', value: 'b=/two, c=/three' }])
  await ui.unmount()
})

test('posts in flight across a remount each save once even on replay', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  const old = frame(await menuOf(ui), 'down', 'right')
  await ui.unmount()
  const again = (await $.ui.mount(fullPane)) as Menu
  const client = clientFrame()
  const fresh = client(await menuOf(again), 'end', 'left')
  await again.post(fresh)
  await again.post(old)
  await again.post(old)
  await again.post(fresh)
  expect(seen.configSets.map(s => s.key)).toEqual(['aresx.terminal', 'aresx.jobs_where'])
  await again.post(client(await menuOf(again), 'right'))
  expect(seen.configSets.at(-1)).toEqual({ key: 'aresx.terminal', value: 'this terminal' })
  await again.unmount()
})

test('an off-window jump carries a following step to the destination and clears it on acknowledgement', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  await run($, 'settings')
  const ui = (await $.ui.mount({ ...fullPane, props: { ...fullPane.props, scroll: { offset: 0, bodyRows: 10 } } })) as Menu
  const client = clientFrame()
  await ui.post(client(await menuOf(ui), 'end', 'right'))
  await ui.post(client(await menuOf(ui)))
  expect(seen.configSets).toEqual([{ key: 'aresx.terminal', value: 'Terminal' }])
  expect(client(await menuOf(ui))).toBeNull()
  await ui.unmount()
})

test('malformed entries are skipped independently and the optimistic choice advances before redraw', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  const data = frame(await menuOf(ui), 'down', 'right', 'right') as { commands: JsonValue[] }
  await ui.post({ ...data, commands: [
    { seq: 10, kind: 'move', row: 'no-such-row' },
    { seq: 11, kind: 'set', row: 'display', value: 'no-such-choice' },
  ] })
  data.commands.splice(1, 0, null, { seq: 2, kind: 'unknown', row: 'display' }, { seq: 2, kind: 'set', row: 'display', value: 'x'.repeat(800) })
  await ui.post(data)
  await ui.post(data)
  expect(seen.configSets.map(s => s.value)).toEqual(['beside the prompt', 'off'])
  await ui.unmount()
})

test('two account choices build on the rewritten saved list', async ($, on) => {
  const dirs = ['/home/test/.codex-a', '/home/test/.codex-b']
  const world = { ...paneWorld(), fs: { dirs, signedIn: dirs }, savedAs: 'custom=/elsewhere' }
  const { seen } = await start($, on, world)
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex-a')
  await ui.post(frame(await menuOf(ui), 'space', 'down', 'space'))
  expect(seen.configSets.map(s => s.value)).toEqual(['main=~/.codex, a=~/.codex-a', 'custom=/elsewhere, b=~/.codex-b'])
  const view = await menuOf(ui)
  expect(view.note?.text).toBe('Saved: Accounts custom=/elsewhere.')
  expect(namesOf(view)).toContain('[x] custom')
  await ui.unmount()
})

test('an old post cannot edit a newly opened menu', async ($, on) => {
  const { seen } = await start($, on, paneWorld())
  const ui = await openMenu($)
  const old = frame(await menuOf(ui), 'right')
  await ui.unmount()
  const fresh = await openMenu($)
  await fresh.post(old)
  expect(seen.configSets).toEqual([])
  await fresh.unmount()
})

test('an outside config write supersedes the menu confirmation for that key', async ($, on) => {
  const panels: Panel[] = []
  on('state.set', async (_, e, next) => {
    const result = await next(e)
    if (e.plugin === 'aresx' && e.key === 'panel') panels.push(e.value as Panel)
    return result
  })
  const world = paneWorld()
  await start($, on, world)
  const ui = await openMenu($)
  await moveTo(ui, 'usage_warning')
  await press(ui, 'right')
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('at 95%')
  const outside = () => $.config.set({
    key: 'aresx.usage_warning', value: 'off', previous: '95%', provider: { plugin: 'aresx', tier: 'user' }, origin: { kind: 'composer' },
  })
  world.configDeny = 'locked'
  expect((await outside()).deny).toBe('locked')
  expect(panels.at(-1)?.saved?.usage_warning).toBe('95%')
  delete world.configDeny
  await outside()
  await ui.redraw()
  expect(panels.at(-1)?.saved?.usage_warning).toBeUndefined()
  expect(valuesOf(await menuOf(ui)).usage_warning).toBe('off')
  await ui.unmount()
})

test('a waiting rename retries its outbox on a key or changed note only until acknowledged', async ($, on) => {
  const { seen } = await start($, on, { ...paneWorld(), answers: ['zed'] })
  const ui = await openMenu($)
  await moveTo(ui, 'account:/home/test/.codex')
  const view = await menuOf(ui)
  const client = clientFrame()
  const first = client(view, 'return')
  expect(client(view, 'space')).toEqual(first)
  const changed = { ...view, note: { text: 'another save', isRefusal: false } }
  expect(client(changed)).toEqual(first)
  expect(client(changed)).toBeNull()
  await ui.post(first)
  expect(seen.questions).toHaveLength(0)
  await answer(ui, 'zed')
  // The menu comes back as a new Client: the old one's outbox is gone with it.
  await ui.post(first)
  expect(client(await menuOf(ui))).toBeNull()
  expect(seen.configSets).toHaveLength(1)
  await ui.unmount()
})

test('after a menu save the usage timer and /aresx usage both follow the newly ticked home', async ($, on) => {
  const work = '/home/test/.codex-work'
  const { seen, clock } = await start($, on, {
    ...paneWorld(), fs: { dirs: [work], signedIn: [work] },
    usage: { '/home/test/.codex': limits(12, 14), [work]: limits(42, 18) },
  })
  const ui = await openMenu($)
  await moveTo(ui, 'account:' + work)
  await press(ui, 'space')
  await clock.advance(60_000)
  expect(seen.envs.map(env => env?.CODEX_HOME)).toContain(work)
  expect(valuesOf(await menuOf(ui))['account:' + work]).toContain('week 42%')
  expect(await run($, 'usage')).toMatch(/work +5 hours +18%.*week +42%/)
  await ui.unmount()
})

test('the pane uses confirmed values over lagging options only until the next opening', async ($, on) => {
  heldState(on, { panel: { opened: 'old', note: null, saved: { usage_warning: 'off', codex_accounts: 'custom=/other' } } })
  await start($, on, paneWorld())
  const reloaded = (await $.ui.mount(fullPane)) as Menu
  const view = await menuOf(reloaded)
  expect(valuesOf(view).usage_warning).toBe('off')
  expect(namesOf(view)).toContain('[x] custom')
  await reloaded.unmount()
  const fresh = await openMenu($)
  expect(valuesOf(await menuOf(fresh)).usage_warning).toBe('at 85%')
  expect(namesOf(await menuOf(fresh))).not.toContain('[x] custom')
  await fresh.unmount()
})

const pause = (ms: number) => new Promise(resolve => (globalThis as unknown as { setTimeout: (fn: () => void, ms: number) => void }).setTimeout(() => resolve(undefined), ms))

test('an outside config write is answered while a menu save waits', async ($, on) => {
  const world = paneWorld()
  await start($, on, world)
  const ui = await openMenu($)
  await moveTo(ui, 'usage_warning')
  let release = () => {}
  world.beforeSave = () => new Promise<void>(resolve => {
    release = resolve
    delete world.beforeSave
  })
  const saving = press(ui, 'right')
  await pause(20)
  let isAnswered = false
  const outside = $.config.set({
    key: 'aresx.line_color', value: 'grey', previous: 'normal', provider: { plugin: 'aresx', tier: 'user' }, origin: { kind: 'composer' },
  }).then(() => { isAnswered = true })
  await pause(20)
  expect(isAnswered).toBe(true)
  release()
  await saving
  await outside
  await ui.unmount()
})
