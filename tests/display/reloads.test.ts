import { expect, test } from 'claude-code/testing'
import type { ClientKeyEvent, EngineInterface, PluginOptions } from 'claude-code'
import type { Command as MenuCommand } from '../../display/menu'
import { load, groundOf, derive } from '../../display/ground'
import { startPolling } from '../../display/poll'
import { answerQuestion, drawPanel, leaveQuestion, menuTurn, openPanel } from '../../display/panel'
import MenuClient from '../../display/menu'
import type { MenuView } from '../../display/menu'
import type { AccountUsage, Panel } from '../../display/state'

const threeHomes = { codex_accounts: 'a=/one, b=/two, c=/three' }
const removeTwo: MenuCommand[] = [
  { seq: 1, kind: 'tick', row: 'account:/two', value: false },
  { seq: 2, kind: 'move', row: 'account:/three' },
  { seq: 3, kind: 'tick', row: 'account:/three', value: false },
]

// Panel versions only grow in a session, across reloads too: each host starts above the last one's.
let versions = 0

// Run both sides of a reload in this copy of the module. The kit's installed plugin has its own globals.
async function menuHost(given: PluginOptions = threeHomes) {
  load(given)
  const writes: unknown[] = []
  const panels: Panel[] = []
  const reads: string[] = []
  const passes: AccountUsage[][] = []
  versions += 1000
  let version = versions
  let snapshot: { value: Panel; version: number } | undefined
  let panel: Panel = { opened: 'menu', note: null }
  const replace = (next: Panel) => { panel = structuredClone(next); version++ }
  const host = {
    afterPanel: async () => {},
    duringSave: (options: PluginOptions): void | Promise<void> => load(options),
    duringAsk: () => {},
    duringUsage: () => {},
    plugin: { name: 'aresx', root: '/plugin' },
    env: { get: async (name: string): Promise<string | undefined> => name === 'CODEX_HOME' ? '/two' : undefined },
    fs: { exists: async (path: string) => path === '/two/auth.json' },
    ui: { open: async () => ({ isPlaced: true }), invalidate() {}, focus: async () => ({}), ask: async () => { host.duringAsk(); return 'zed' } },
    state: {
      get: async ({ key }: { key: string }) => key === 'panel' ? snapshot ?? { value: structuredClone(panel), version } : { version: 0 },
      set: async ({ key }: { key: string }, value: Panel | AccountUsage[], opts?: { ifVersion?: number }) => {
        if (key === 'usage' && Array.isArray(value)) passes.push(value)
        if (key !== 'panel' || Array.isArray(value)) return { isSet: true, version: 1 }
        if (opts?.ifVersion !== version) return { isSet: false, version }
        replace(value)
        panels.push(panel)
        await host.afterPanel()
        return { isSet: true, version }
      },
    },
    config: { set: async ({ key, value }: { key: string; value: string }) => {
      writes.push(value)
      await host.duringSave({ ...given, [key.split('.').at(-1)!]: value })
      return host.deny ? { deny: host.deny } : { value }
    } },
    deny: undefined as string | undefined,
    clock: { now: async () => 1234567890000, after() {}, every() {} },
    process: { run: async (_: unknown, init: { env: { CODEX_HOME: string } }) => {
      reads.push(init.env.CODEX_HOME)
      host.duringUsage()
      return { exitCode: 0, stdout: '' }
    } },
  }
  const engine = host as unknown as EngineInterface
  await openPanel(engine, 26)
  panels.length = 0
  const post = (commands: MenuCommand[]) => menuTurn(engine, {
    opened: panel.opened!, instance: '12345678-1234-1234-1234-123456789abc', commands,
  })
  const freeze = () => { snapshot = { value: panel, version } }
  return { host, engine, post, writes, panels, reads, passes, replace, panel: () => panel, freeze }
}

test('two account saves in one post survive a reload before each answer', async () => {
  const t = await menuHost()
  await t.post(removeTwo)
  expect(t.writes).toEqual(['a=/one, c=/three', 'a=/one'])
  expect(t.panels.map(p => p.receipts?.[0]?.seq)).toEqual([undefined, 1, 2, 2, 3, 3])
  expect(t.panels.at(-1)?.cursor).toBe('add-folder')
  expect(t.panels[1]?.saved?.codex_accounts).toBe('a=/one, c=/three')
})

test('lagging reload options cannot undo either account save in this opening', async () => {
  // A rediscovered /two is offered under its folder name. Use that name in both lists.
  const initial = { codex_accounts: 'a=/one, two=/two, c=/three' }
  const t = await menuHost(initial)
  t.host.duringSave = () => load(initial)
  await t.post(removeTwo)
  load(initial)
  expect(t.panel().saved?.codex_accounts).toBe('a=/one')
  expect(derive(await groundOf(t.engine, t.panel())).accounts).toEqual([{ name: 'a', home: '/one' }])
  await t.post([{ seq: 4, kind: 'tick', row: 'account:/two', value: true }])
  expect(t.writes).toEqual(['a=/one, c=/three', 'a=/one', 'a=/one, two=/two'])
})

test('Right then Left saves both choices with a reload between them', async () => {
  const t = await menuHost()
  await t.post([
    { seq: 1, kind: 'set', row: 'usage_warning', value: '95%' },
    { seq: 2, kind: 'set', row: 'usage_warning', value: '85%' },
  ])
  expect(t.writes).toEqual(['95%', '85%'])
})

test('a newer panel writer stops a batch without losing its cursor or receipt', async () => {
  const t = await menuHost()
  const newer = { note: 'newer', cursor: 'terminal', opened: t.panel().opened, receipts: [{ instance: 'other', seq: 9 }] }
  t.host.duringSave = () => t.replace(newer)
  await t.post(removeTwo)
  expect(t.writes).toEqual(['a=/one, c=/three'])
  expect(t.panel()).toEqual(newer)
  expect(t.panels[0]?.cursor).toBe('account:/two')
})

test('an inline dialog discards the rest of the batch and keys queued during the ask', async () => {
  const t = await menuHost()
  t.replace({ ...t.panel(), cursor: 'account:/one' })
  const pending: ClientKeyEvent[] = [{ key: 'return' }, { key: 'space' }]
  let queued: Promise<void> | undefined
  t.host.duringAsk = () => {
    expect(t.panel().cursor).toBe('account:/one')
    pending.push({ key: 'space' })
    queued = menuTurn(t.engine, pending)
  }
  await menuTurn(t.engine, pending)
  await queued
  expect(pending).toEqual([])
  expect(t.writes).toEqual(['zed=/one, b=/two, c=/three'])
})

test('the next usage pass reads the new accounts after a reload during a read', async () => {
  const t = await menuHost({ codex_accounts: 'a=/one' })
  t.host.duringUsage = () => load({ codex_accounts: 'b=/two' })
  const poller = startPolling(t.engine)
  await poller.usage()
  await poller.usage()
  expect(t.reads).toEqual(['/one', '/two'])
  expect(t.passes[0]?.map(a => a.home)).toEqual(['/two'])
})

test('ui.key publishes each change and carries the row and saved settings across dispatch snapshots', async () => {
  const t = await menuHost()
  t.host.duringSave = () => {}
  t.freeze()
  const keys = (...events: string[]) => menuTurn(t.engine, events.map(key => ({ key })))
  await keys('home', 'down', 'right', 'paste')
  expect(t.panels.map(p => p.cursor)).toEqual(['display', 'jobs_where', 'jobs_where', 'jobs_where'])
  expect(t.panels.at(-1)?.saved?.jobs_where).toBe('beside the prompt')
  await keys('right', ...Array(8).fill('down'), 'space', 'space')
  expect(t.writes).toEqual(['beside the prompt', 'off', 'b=/two, c=/three'])
})

test('a replaced panel during a rename prevents saving the stale answer', async () => {
  const t = await menuHost()
  const newer = { ...t.panel(), cursor: 'terminal', note: 'newer' }
  t.host.duringAsk = () => {
    expect(t.panel().cursor).toBe('account:/one')
    expect(t.panel().receipts).toBeUndefined()
    t.replace(newer)
  }
  t.replace({ ...t.panel(), cursor: 'account:/one' })
  await menuTurn(t.engine, [{ key: 'return' }])
  expect(t.writes).toEqual([])
  expect(t.panel()).toEqual(newer)
})

test('a version miss before a save does not call the writer or acknowledge the command', async () => {
  const t = await menuHost()
  t.freeze()
  const newer = { ...t.panel(), cursor: 'line_color' }
  t.replace(newer)
  await t.post(removeTwo)
  expect(t.writes).toEqual([])
  expect(t.panels).toEqual([])
  expect(t.panel()).toEqual(newer)
})

test('discovery that finishes after load cannot restore an older set of homes', async () => {
  const t = await menuHost()
  let folder = '/two'
  t.host.env.get = async name => name === 'CODEX_HOME' ? folder : undefined
  t.host.fs.exists = async path => {
    if (path === '/two/auth.json') {
      folder = '/other'
      load({ usage_warning: 'off' })
    }
    return true
  }
  const settings = derive(await groundOf(t.engine))
  expect(settings.found.map(a => a.home)).toEqual(['/other'])
  expect(settings.warning).toBe('off')
})

// ---- What the person sees for one change, frame by frame ----

type Node = { type?: unknown; props?: Record<string, unknown> } | null
// The JSX factory calls an element's function with its props, children inside.
const element = (type: string) => (props: Record<string, unknown> | null) => ({ type, props: { ...props } })
const table = { Box: element('Box'), Text: element('Text'), Client: element('Client') }

/** The strings a tree holds, in order, one per Text run. */
function strings(node: unknown): string[] {
  if (typeof node === 'string') return [node]
  if (Array.isArray(node)) return node.flatMap(strings)
  if (!node || typeof node !== 'object') return []
  return strings((node as Node)?.props?.children)
}

/** The props the pane hands the menu's Client. */
function clientProps(node: unknown): MenuView | undefined {
  if (!node || typeof node !== 'object') return undefined
  const props = (node as Node)?.props
  if (typeof props?.module === 'string' && props.key === 'menu') return props.props as MenuView
  for (const value of Object.values(node as Record<string, unknown>)) {
    const found = clientProps(value)
    if (found) return found
  }
  return undefined
}

/** One Client instance as the surface keeps it: its state lives as long as the instance. */
function clientInstance() {
  let listen: (event: { key: string }) => void = () => {}
  const surface = {
    elements: table,
    state: undefined as unknown,
    setState(next: unknown) { this.state = next },
    onKey(fn: typeof listen) { listen = fn },
    post(data: unknown) { surface.posted = data },
    posted: null as unknown,
  }
  return {
    surface,
    draw: (view: MenuView) => strings(MenuClient(view, surface as never)).join('|'),
    key: (key: string) => listen({ key }),
  }
}

/**
 * Records the row as drawn from the first frame to the settled one: the Client's own frames, each redraw after a
 * panel write, and a reload during the save that remounts the Client with the props it last had (its state lost)
 * before the reloaded module draws again.
 */
async function framesOf(t: Awaited<ReturnType<typeof menuHost>>, row: RegExp, key: string, cursor: string) {
  t.replace({ ...t.panel(), cursor })
  const frames: string[] = []
  const props = async (): Promise<MenuView> => {
    const panel = t.panel()
    const ground = await groundOf(t.engine, panel)
    const view = { settings: derive(ground), usage: [], panel, isFullscreen: true, now: 0 }
    const place = { surface: 'terminal' as const, placement: 'full', columns: 120, rows: 39 }
    return clientProps(await drawPanel(table as never, view, place, ground.homes.home))!
  }
  const seen = (text: string) => frames.push(row.exec(text)?.[1] ?? `(no row in ${text})`)
  let client = clientInstance()
  let last = await props()
  seen(client.draw(last))
  client.key(key)
  seen(client.draw(last))
  const data = client.surface.posted as { opened: string; instance: string; commands: MenuCommand[] }
  t.host.afterPanel = async () => {
    last = await props()
    seen(client.draw(last))
  }
  const reload = t.host.duringSave
  t.host.duringSave = async options => {
    client = clientInstance()
    seen(client.draw(last))
    await reload(options)
    last = await props()
    seen(client.draw(last))
  }
  await menuTurn(t.engine, data)
  t.host.afterPanel = async () => {}
  seen(client.draw(await props()))
  return frames.filter((frame, i) => frame !== frames[i - 1])
}

test('a changed value goes from the old value to the new one once, across the reload its save starts', async () => {
  const t = await menuHost()
  expect(await framesOf(t, /\|Warning\|([^|]+)/, 'right', 'usage_warning')).toEqual(['at 85%', 'at 95%'])
})

test('a tick goes from [x] to [ ] once, across the reload its save starts', async () => {
  const t = await menuHost()
  expect(await framesOf(t, /\|(\[.\]) [a-z]+\|\/two/, 'space', 'account:/two')).toEqual(['[x]', '[ ]'])
})

test('a refused change shows the new value, then the saved one once with its note', async () => {
  const t = await menuHost()
  t.host.deny = 'locked'
  t.host.duringSave = async () => {}
  expect(await framesOf(t, /\|Warning\|([^|]+)/, 'right', 'usage_warning')).toEqual(['at 85%', 'at 95%', 'at 85%'])
  expect(t.panel().note).toContain('Not saved: locked')
})

test('an account list changed elsewhere wins over this opening\'s confirmed list', async () => {
  const t = await menuHost()
  await t.post([{ seq: 1, kind: 'tick', row: 'account:/two', value: false }])
  expect(t.panel().saved?.codex_accounts).toBe('a=/one, c=/three')
  load({ codex_accounts: 'x=/four' })
  expect(derive(await groundOf(t.engine, t.panel())).accounts).toEqual([{ name: 'x', home: '/four' }])
  await t.post([{ seq: 2, kind: 'tick', row: 'account:/two', value: true }])
  expect(t.writes.at(-1)).toBe('x=/four, two=/two')
})

test('an inline key after a save and a reload in the same scope is kept', async () => {
  const t = await menuHost()
  t.freeze()
  const keys = (...events: string[]) => menuTurn(t.engine, events.map(key => ({ key })))
  await keys('home', 'down', 'right')
  load({ ...threeHomes, jobs_where: 'beside the prompt' })
  await keys('down')
  expect(t.panels.at(-1)?.cursor).toBe('job_details')
})

test('a rename from the Client is a question in the window; going back from it saves nothing and keeps the row', async () => {
  const t = await menuHost()
  await t.post([{ seq: 1, kind: 'rename', row: 'account:/one' }])
  const question = t.panel().question!
  expect(question).toMatchObject({ kind: 'rename', row: 'account:/one', home: '/one', name: 'a' })
  expect(t.panel().receipts?.[0]?.seq).toBe(1)
  // A menu post while the question is up is dropped.
  await t.post([{ seq: 2, kind: 'set', row: 'usage_warning', value: 'off' }])
  t.replace({ ...t.panel(), cursor: 'usage_warning' })
  await leaveQuestion(t.engine, question.id)
  expect(t.panel().question).toBeUndefined()
  expect(t.panel().cursor).toBe('account:/one')
  expect(t.writes).toEqual([])
})

test('a delayed answer or Back from an earlier question does nothing to a later one', async () => {
  const t = await menuHost()
  await t.post([{ seq: 1, kind: 'rename', row: 'account:/one' }])
  const first = t.panel().question!
  await leaveQuestion(t.engine, first.id)
  expect(t.panel().question).toBeUndefined()
  await t.post([{ seq: 2, kind: 'rename', row: 'account:/three' }])
  const second = t.panel().question!
  expect(second.id).not.toBe(first.id)
  await answerQuestion(t.engine, first.id, { text: 'late' })
  await leaveQuestion(t.engine, first.id)
  expect(t.panel().question).toEqual(second)
  expect(t.writes).toEqual([])
  await answerQuestion(t.engine, second.id, { text: 'see' })
  expect(t.writes).toEqual(['a=/one, b=/two, see=/three'])
})

test('a rename answer saves nothing when the account was renamed elsewhere while the question was open', async () => {
  const t = await menuHost()
  await t.post([{ seq: 1, kind: 'rename', row: 'account:/one' }])
  const question = t.panel().question!
  load({ codex_accounts: 'z=/one, b=/two, c=/three' })
  await answerQuestion(t.engine, question.id, { text: 'a' })
  expect(t.writes).toEqual([])
  expect(t.panel().note).toBe('Not renamed: the account changed meanwhile.')
  expect(t.panel().question).toBeUndefined()
  expect(t.panel().cursor).toBe('account:/one')
})

test('a question left in the pane state never comes back on a reopen', async () => {
  const t = await menuHost()
  await t.post([{ seq: 1, kind: 'rename', row: 'account:/one' }])
  expect(t.panel().question).toBeDefined()
  // An unload closes the pane without any hook: only the next open can clear it.
  await openPanel(t.engine, 26)
  expect(t.panel().question).toBeUndefined()
  expect(t.panel().cursor).toBeUndefined()
})
