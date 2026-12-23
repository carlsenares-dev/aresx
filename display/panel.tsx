// The settings menu /aresx settings opens, worked as Claude Code's own /config menu: up and down move a cursor over
// the rows, left and right step the row's value through its choices (Enter and Space as right), each change is
// saved as it is made, Esc closes. The Codex accounts found or saved are rows too: Space ticks one, Enter renames a
// ticked one, "Add a folder…" asks for a folder, "Look again" looks for accounts again.
//
// The Client and the inline key handler share the same key bindings. Only the hook can save a setting.
import type { Ground } from './ground'
import { confirm, derive, givenOptions, groundOf, keptSaved, relook } from './ground'
import type { ClientKeyEvent, ConfigValue, ElementTable, EngineInterface, RenderSurface } from 'claude-code'
import type { AccountUsage, Panel } from './state'
import type { Account, Settings } from './settings'
import {
  COLORS,
  DETAILS,
  FIVE_HOURS,
  HIGH_FIVE_HOUR,
  PLACES,
  STRIP_MODES,
  TERMINALS,
  TOASTS,
  WARNINGS,
  WHICH,
  accountNameProblem,
  accountsText,
  configRefusal,
  expandHome,
  parseAccounts,
  tildeHome,
} from './settings'
import { NO_PANEL } from './atoms'
import { accountName, panelAccounts, uniqueAccountName } from './accounts'
import { weekFigure } from './usage'
import { actionFor, drawMenu, footerFor, FOOTERS, isMenuKey, MAX_WAITING, visibleLines } from './menu'
import type { Action, Command, MenuLine, MenuRow, MenuView, Receipt } from './menu'

const panelRef = { plugin: 'aresx', key: 'panel' } as const

export const PANEL_ID = 'aresx-settings'
export const PANEL_TITLE = 'aresx settings'

export type Choice = { value: string; label: string }

/** One setting: its `/config` key, its name, its choices in words, and the one in use. */
export type SettingRow = { key: string; name: string; section: Section; choices: Choice[]; current: string }

type Section = 'JOBS' | 'CODEX USAGE' | 'LOOK'

/** The value standing for a setting saved before whose value no choice names: shown, never stepped back to. */
const EARLIER = '(set earlier)'

const plain = (values: readonly string[]): Choice[] => values.map(value => ({ value, label: value }))

/**
 * Every setting the menu offers, in its order. `isFullscreen`: whether the session draws the fullscreen layout
 * (false: "beside the prompt" is not in use now, and the status line shows those parts meanwhile).
 */
export function settingRows(settings: Settings, isFullscreen?: boolean): SettingRow[] {
  const besideLabel = isFullscreen === false ? 'beside the prompt (fullscreen layout only: the status line now)' : 'beside the prompt'
  const places = PLACES.map(value => ({ value, label: value === 'beside the prompt' ? besideLabel : value }))
  const earlier = (choices: Choice[], current: string | null, said: string): [Choice[], string] =>
    current === null ? [[...choices, { value: EARLIER, label: `${said} (set earlier)` }], EARLIER] : [choices, current]
  // An earlier version's three switches, said as the picks say them.
  const shown = settings.showTime ? (settings.showTokens ? 'time and tokens' : 'time only') : settings.showTokens ? 'tokens only' : 'name only'
  const [details, detail] = earlier(plain(DETAILS), settings.details, settings.showStage ? shown : `${shown}, no review stage`)
  const [warnings, warning] = earlier(
    WARNINGS.map(value => ({ value, label: value === 'off' ? 'off' : `at ${value}` })),
    settings.warning,
    `at ${settings.warnAt ?? 0}%`,
  )
  const [fiveHours, fiveHour] = earlier(
    FIVE_HOURS.map(value => ({ value, label: value === 'when high' ? `when high (${HIGH_FIVE_HOUR}%+)` : value })),
    settings.fiveHour,
    `from ${settings.fiveHourFrom ?? 0}%`,
  )
  const inUse = settings.terminalPick === 'this terminal' ? settings.terminal : null
  return [
    { key: 'display', name: 'aresx display', section: 'JOBS', choices: plain(['on', 'off']), current: settings.isOn ? 'on' : 'off' },
    { key: 'jobs_where', name: 'Show jobs on', section: 'JOBS', choices: places, current: settings.jobsPlace },
    { key: 'job_details', name: 'Job details', section: 'JOBS', choices: details, current: detail },
    {
      key: 'strip',
      name: 'Jobs list',
      section: 'JOBS',
      choices: STRIP_MODES.map(value => ({ value, label: value === 'on demand' ? 'when I ask (/aresx)' : 'also while jobs run' })),
      current: settings.strip,
    },
    { key: 'which_jobs', name: 'Whose jobs', section: 'JOBS', choices: plain(WHICH), current: settings.which },
    {
      key: 'toasts',
      name: 'Notes',
      section: 'JOBS',
      choices: TOASTS.map(value => ({ value, label: value === 'ends and failures' ? 'ends, questions and failures' : value })),
      current: settings.toasts,
    },
    { key: 'usage_where', name: 'Show usage on', section: 'CODEX USAGE', choices: places, current: settings.usagePlace },
    { key: 'usage_warning', name: 'Warning', section: 'CODEX USAGE', choices: warnings, current: warning },
    { key: 'five_hour', name: '5-hour figure', section: 'CODEX USAGE', choices: fiveHours, current: fiveHour },
    { key: 'line_color', name: 'Color', section: 'LOOK', choices: plain(COLORS), current: settings.color },
    {
      key: 'terminal',
      name: 'Open in',
      section: 'LOOK',
      choices: TERMINALS.map(value => ({
        value,
        label: value !== 'this terminal' ? value : inUse === null || inUse === 'copy the command' ? 'this terminal (copies the command)' : `this terminal (${inUse})`,
      })),
      current: settings.terminalPick,
    },
  ]
}

/** The word a choice is saved as: the display row is a toggle, the rest are their choice's words. */
const stored = (key: string, value: string): string | boolean => (key === 'display' ? value === 'on' : value)

type Revision = { panel: Panel; version: number }
/** `inWindow`: the menu's Client sent the keys, so a question is asked inside its window, not as a dialog. */
type Batch = Revision & { ground: Ground; asked: boolean; inWindow: boolean; refreshUsage?: () => void }

/** The writer can rewrite a request. Describe the confirmed choice or account list in that case. */
function savedAs(key: string, value: ConfigValue, settings: Settings): string {
  const row = settingRows(settings).find(r => r.key === key)
  if (!row) return `Accounts ${value || '(default)'}`
  const choice = row.choices.find(c => stored(key, c.value) === value)
  return `${row.name} ${choice?.label ?? value}`
}

async function save($: EngineInterface, help: Batch, key: string, value: string | boolean, said: string, accounts?: Account[]): Promise<void> {
  const home = help.ground.homes.home
  let refusal = configRefusal(key, value, home)
  if (refusal === null && accounts && typeof value === 'string') {
    const saved = parseAccounts(value, home).accounts
    if (saved.length !== accounts.length || !saved.every((a, i) => a.name === accounts[i]?.name && a.home === accounts[i]?.home)) {
      refusal = 'the account list does not read back as chosen'
    }
  }
  if (refusal === null) {
    // A dialog or a filesystem check may have let another copy take over since the cursor moved. The value asked
    // for goes out with it, so every redraw until the answer (a remounted Client's too) draws it.
    help.panel.saving = { key, value }
    await publish($, help)
    try {
      const result = await $.config.set({ key: `${$.plugin.name}.${key}`, value })
      delete help.panel.saving
      if (result.deny !== undefined) refusal = result.deny
      else {
        const earlier = help.panel.was?.[key] ?? []
        const replaced = help.ground.options[key] ?? null
        help.panel.was = { ...help.panel.was, [key]: [...earlier.slice(-7), replaced] }
        help.ground.options = { ...help.ground.options, [key]: result.value }
        help.panel.saved = { ...help.panel.saved, [key]: result.value }
        confirm(key, result.value)
        const message = result.value === value ? said : savedAs(key, result.value, derive(help.ground))
        help.panel.note = `Saved: ${message}.`
      }
    } catch (error) {
      delete help.panel.saving
      refusal = error instanceof Error ? error.message : String(error)
    }
  }
  if (refusal === null) return
  const fallback = typeof value === 'string' && value.includes(' ') ? `"${value}"` : String(value)
  help.panel.note = `Not saved: ${refusal}. In /config: /config ${$.plugin.name}.${key}=${fallback}`
}

/** The accounts read now, as the list to save: an unnamed default account is saved under its folder's name. */
function shownAccounts(settings: Settings, home: string | null): Account[] {
  return settings.accounts.map(a => (settings.isDefaultAccount && a.home !== null ? { name: accountName(a.home, home), home: a.home } : a))
}

async function setTick($: EngineInterface, help: Batch, account: Account, ticked: boolean): Promise<void> {
  const home = help.ground.homes.home
  const shown = shownAccounts(derive(help.ground), home)
  const name = ticked
    ? uniqueAccountName(account.name, new Set(shown.map(a => a.name)))
    : shown.find(a => a.home === account.home)?.name ?? account.name
  const list = ticked ? [...shown, { ...account, name }] : shown.filter(a => a.home !== account.home)
  if (list.length === 0) {
    help.panel.note = 'One account stays ticked. To show no usage, set Show usage on to off.'
    return
  }
  await save($, help, 'codex_accounts', accountsText(list, home), `${ticked ? 'tick' : 'untick'} ${name}`, list)
}

async function rename($: EngineInterface, help: Batch, account: Account, text: string): Promise<void> {
  const name = text.trim()
  const home = help.ground.homes.home
  const shown = shownAccounts(derive(help.ground), home)
  const was = shown.find(a => a.home === account.home)?.name ?? account.name
  const problem = accountNameProblem(name) ?? (shown.some(a => a.name === name && a.home !== account.home) ? 'another account has that name' : null)
  if (problem) {
    help.panel.note = `Not renamed: ${problem}.`
    return
  }
  const list = shown.map(a => (a.home === account.home ? { ...a, name } : a))
  return save($, help, 'codex_accounts', accountsText(list, home), `${was} is now ${name}`, list)
}

async function addFolder($: EngineInterface, help: Batch, text: string): Promise<void> {
  const home = help.ground.homes.home
  const folder = expandHome(text.trim(), home).replace(/\/+$/, '')
  if (!folder.startsWith('/')) {
    help.panel.note = 'Not added: give the folder from / or ~ (a Codex home, such as ~/.codex-work).'
    return
  }
  const shown = shownAccounts(derive(help.ground), home)
  if (shown.some(a => a.home === folder)) {
    help.panel.note = `Not added: ${tildeHome(folder, home)} is listed already.`
    return
  }
  // A Codex home holds its sign-in (auth.json) or, with the sign-in in the keyring, its config.toml.
  const isHome = async (file: string) => $.fs.exists(`${folder}/${file}`).catch(() => false)
  if (!(await isHome('auth.json')) && !(await isHome('config.toml'))) {
    help.panel.note = `Not added: ${tildeHome(folder, home)} is no Codex home (no auth.json or config.toml).`
    return
  }
  const name = uniqueAccountName(accountName(folder, home), new Set(shown.map(a => a.name)))
  const list = [...shown, { name, home: folder }]
  return save($, help, 'codex_accounts', accountsText(list, home), `added ${name}`, list)
}

// ---- The menu's rows ----

/** A row the cursor can stand on: a setting, a Codex account, or one of the two account actions. */
type Item =
  | { kind: 'setting'; id: string; row: SettingRow }
  | { kind: 'account'; id: string; account: Account; isTicked: boolean }
  | { kind: 'add'; id: string }
  | { kind: 'look'; id: string }

const ADD = 'add-folder'
const LOOK = 'look-again'
const ADD_NAME = 'Add a folder…'
const LOOK_NAME = 'Look again'

/** An account row's id is its folder, so the cursor stays on it through a tick or a rename. */
async function accountId(account: Account): Promise<string> {
  const folder = account.home ?? ''
  if (folder.length <= 56) return `account:${folder}`
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(folder))
  return 'folder:' + Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
}

function shorten(text: string, limit: number): string {
  if (text.length <= limit) return text
  const side = Math.floor((limit - 1) / 2)
  return `${text.slice(0, side)}…${text.slice(-side)}`
}

/** The rows in their order: the jobs settings, the usage settings, the accounts and their actions, the look. */
async function menuItems(settings: Settings, isFullscreen?: boolean): Promise<Item[]> {
  const rows = settingRows(settings, isFullscreen)
  const section = (name: Section): Item[] => rows.filter(r => r.section === name).map(row => ({ kind: 'setting', id: row.key, row }))
  const accounts = await Promise.all(panelAccounts(settings.accounts, settings.found).map(async ({ account, isTicked }): Promise<Item> => ({
    kind: 'account',
    id: await accountId(account),
    account,
    isTicked,
  })))
  return [...section('JOBS'), ...section('CODEX USAGE'), ...accounts, { kind: 'add', id: ADD }, { kind: 'look', id: LOOK }, ...section('LOOK')]
}

const sectionOf = (item: Item): Section => (item.kind === 'setting' ? item.row.section : 'CODEX USAGE')

/** A removed account must never transfer selection to another account. */
function cursorId(items: Item[], cursor: Panel['cursor']): string {
  if (typeof cursor !== 'string') return 'display'
  return items.some(item => item.id === cursor) ? cursor : ADD
}

/** An account's name in the menu: the default account, unnamed on the status line, by its folder's name. */
function shownName(settings: Settings, account: Account, isTicked: boolean, home: string | null): string {
  return isTicked && settings.isDefaultAccount && account.home !== null ? accountName(account.home, home) : account.name
}

function menuRow(item: Item, settings: Settings, home: string | null): MenuRow {
  const id = item.id
  if (item.kind === 'setting') {
    const { name, current, choices } = item.row
    const value = choices.find(c => c.value === current)?.label ?? current
    return { kind: 'row', id, name, value, isDim: false, choices: choices.filter(c => c.value !== EARLIER), current }
  }
  if (item.kind === 'account') {
    const name = `${item.isTicked ? '[x]' : '[ ]'} ${shownName(settings, item.account, item.isTicked, home)}`
    return { kind: 'row', id, name, value: '', isDim: true, ticked: item.isTicked }
  }
  return { kind: 'row', id, name: item.kind === 'add' ? ADD_NAME : LOOK_NAME, value: '', isDim: true }
}

/** What the menu draws from: the settings, the usage held, its state, the layout, and the time. */
export type PanelView = { settings: Settings; usage: AccountUsage[]; panel: Panel; isFullscreen?: boolean; now: number }

/** Where the menu is drawn: the surface, the pane's seat, and the body's room in cells. */
export type PanelPlace = { surface: RenderSurface; placement: string; columns: number; rows: number }

/** Whether the surface runs surface modules (a `Client`): the terminal and the desktop app. */
const hasMenu = (surface: RenderSurface) => surface === 'terminal' || surface === 'desktop'

/** The menu's widest line it never wraps: the footers and the title. */
const MIN_WIDTH = Math.max(...Object.values(FOOTERS).map(f => f.length)) + 4

/** The menu as the surface module draws it: lines, cursor, note, keys, and its size. */
async function menuView(view: PanelView, place: PanelPlace, home: string | null): Promise<MenuView> {
  const { settings, usage, panel, isFullscreen, now } = view
  const items = await menuItems(settings, isFullscreen)
  const cursor = cursorId(items, panel.cursor)
  const lines: MenuLine[] = []
  let section: Section | null = null
  let hasAccounts = false
  for (const item of items) {
    if (sectionOf(item) !== section) {
      section = sectionOf(item)
      lines.push({ kind: 'section', text: section })
    }
    if (item.kind !== 'setting' && !hasAccounts) {
      hasAccounts = true
      lines.push({ kind: 'label', text: 'Accounts' })
      if (settings.unusedEnv.length) lines.push({ kind: 'label', text: 'CODEX_HOME is a relative folder, so usage is not read.' })
    }
    const row = menuRow(item, settings, home)
    if (item.kind === 'account') {
      const { account, isTicked } = item
      const figure = isTicked ? weekFigure(usage, account, settings, now) : null
      const folder = account.home === null ? '(default Codex home)' : tildeHome(account.home, home)
      row.value = `${shorten(folder, Math.max(20, Math.min(96, place.columns - 48)))}${figure === null ? '' : `  week ${figure}`}`
    }
    lines.push(row)
  }
  const rows = lines.filter((line): line is MenuRow => line.kind === 'row')
  const nameWidth = Math.max(...rows.map(r => r.name.length))
  const valueWidth = Math.max(...rows.map(r => r.value.length))
  // Framed in the whole window of the terminal, as Claude Code frames its own menus; a docked or inline pane has a
  // frame of its own, and the other surfaces draw panes as app UI.
  const isFramed = place.surface === 'terminal' && place.placement === 'full'
  const natural = Math.max(2 + nameWidth + 2 + valueWidth, MIN_WIDTH) + 2 + (isFramed ? 2 : 0)
  // Reserve the title, blank lines, note, footer and frame before crossing the Client boundary.
  // Cap even an unusually tall pane to leave room for both the props and the expanded element tree.
  const fixed = 2 + (panel.note ? 2 : 0) + 1 + (isFramed ? 2 : 1)
  const shown = visibleLines(lines, cursor, Math.min(52, Math.max(8, place.rows) - fixed))
  const window = shown.lines.filter((line): line is MenuRow => line.kind === 'row')
  const first = rows.indexOf(window[0]!)
  return {
    title: PANEL_TITLE,
    ...shown,
    cursor,
    before: rows[first - 1]?.id ?? null,
    after: rows[first + window.length]?.id ?? null,
    note: panel.note === null ? null : { text: shorten(panel.note, 512), isRefusal: panel.note.startsWith('Not ') },
    footer: hasMenu(place.surface) ? footerFor(rows.find(r => r.id === cursor)!) : FOOTERS.readOnly,
    isFramed,
    width: Math.max(1, Math.min(place.columns, natural)),
    nameWidth,
    opened: panel.opened ?? '',
    receipts: panel.receipts?.slice(-8) ?? [],
  }
}

/** The rows the menu takes, for the pane's wanted height while it is seated inline. */
export function menuHeight(settings: Settings): number {
  const accounts = panelAccounts(settings.accounts, settings.found).length
  // Title and a blank line, three section headers and the blank lines between them, the settings, the accounts'
  // label, its rows and two actions, a note with its blank line, a blank line and the keys.
  return 2 + 3 + 2 + settingRows(settings).length + 1 + settings.unusedEnv.length + accounts + 2 + 2 + 2
}

/**
 * The menu in the pane: centred and framed in the whole window; at the left of a docked or inline pane, which the
 * engine frames. Where the surface runs surface modules it is a `Client`, which hears the keys; elsewhere (VS Code,
 * the phone) the same drawing, shown only.
 */
/** Where a question's answer and its Back row go: each carries the id of the question it was drawn for. */
export type QuestionHandlers = { answer: (id: string, answer: Answer) => void; back: (id: string) => void }

export async function drawPanel(ui: ElementTable, view: PanelView, place: PanelPlace, home: string | null, handlers?: QuestionHandlers) {
  if (view.panel.failed) {
    const { Text } = ui
    return <Text>{shorten(settingsText(view.settings, [], 'aresx', home), 12000)}</Text>
  }
  if (view.panel.question && handlers && hasMenu(place.surface)) return drawQuestion(ui as ElementTable<'terminal' | 'desktop'>, view.panel.question, place, handlers)
  const menu = await menuView(view, place, home)
  // Every table carries every element's name (one a surface lacks draws nothing): ask the surface, not the table.
  if (!hasMenu(place.surface)) return drawMenu(ui, menu)
  const { Box, Client } = ui as ElementTable<'terminal' | 'desktop'>
  const isFull = place.placement === 'full'
  return (
    <Box flexDirection="column" width="100%" {...(isFull ? { alignItems: 'center', justifyContent: 'center', height: place.rows } : {})}>
      <Client key="menu" module="./menu.tsx" props={menu} width={menu.width} autoFocus />
    </Box>
  )
}

export const QUESTION_FOOTERS = {
  rename: '↑↓ to move · Enter to save · Esc to close',
  add: '↑↓ to move · Enter to add · Esc to close',
}

/**
 * A rename or folder question in the menu's own window and frame: its title, the found folders to pick (or Look
 * again), a one-line field and, last as in Claude Code's own dialogs, Back to the menu; the keys under it as the
 * menu's own footers say them. Every answer names the question it was drawn for, so a late one changes nothing.
 */
function drawQuestion(ui: ElementTable<'terminal' | 'desktop'>, question: NonNullable<Panel['question']>, place: PanelPlace, handlers: QuestionHandlers) {
  const answer = (given: Answer) => handlers.answer(question.id, given)
  const { Box, Text, Input, Button } = ui
  const isFramed = place.surface === 'terminal' && place.placement === 'full'
  const isFull = place.placement === 'full'
  const frame = isFramed ? { borderStyle: 'round' as const, borderColor: 'permission' as const, paddingX: 1 } : { paddingX: 1 }
  const isRename = question.kind === 'rename'
  const title = isRename ? `Rename ${shorten(question.name, 60)}` : ADD_NAME.replace('…', '')
  const width = Math.max(1, Math.min(place.columns, MIN_WIDTH + 2 + (isFramed ? 2 : 0)))
  const picks = question.kind === 'add'
    ? question.folders.length
      ? question.folders.map((folder, i) => <Button key={`folder:${i}`} plain dimColor label={folder.label} onPress={() => answer({ home: folder.home })} />)
      : [<Button key="look" plain dimColor label={LOOK_NAME} onPress={() => answer({ look: true })} />]
    : []
  return (
    <Box flexDirection="column" width="100%" {...(isFull ? { alignItems: 'center' as const, justifyContent: 'center' as const, height: place.rows } : {})}>
      <Box flexDirection="column" width={width}>
        <Box flexDirection="column" {...frame}>
          <Text bold>{title}</Text>
          <Text>{' '}</Text>
          {picks}
          {picks.length ? <Text>{' '}</Text> : null}
          {isRename
            ? <Input key="answer" label="Name: " value={question.name} autoFocus onSubmit={text => answer({ text })} />
            : <Input key="answer" label="Folder: " placeholder="from / or ~, such as ~/.codex-work" value="" autoFocus onSubmit={text => answer({ text })} />}
          <Button key="back" plain dimColor label="Back" onPress={() => handlers.back(question.id)} />
        </Box>
        <Box paddingX={isFramed ? 2 : 1} marginTop={isFramed ? 0 : 1}>
          <Text dimColor>{isRename ? QUESTION_FOOTERS.rename : QUESTION_FOOTERS.add}</Text>
        </Box>
      </Box>
    </Box>
  )
}

// ---- Keys ----

async function lookAgain($: EngineInterface, help: Batch): Promise<string> {
  await relook($, help.ground)
  const settings = derive(help.ground)
  if (settings.isOn && settings.usagePlace !== 'off') help.refreshUsage?.()
  const count = settings.found.length
  return `Looked again: ${count} Codex account${count === 1 ? '' : 's'} found in your home folder.`
}

async function ask($: EngineInterface, help: Batch, question: string, choices: string[]): Promise<string | null> {
  await publish($, help)
  help.asked = true
  return $.ui.ask(question, choices).catch(() => null)
}

/** The homes found and not yet listed, by the label they are offered under (four at most). */
function unlisted(help: Batch): Map<string, string> {
  const settings = derive(help.ground)
  const folders = new Map<string, string>()
  for (const account of settings.found) {
    if (!account.home || settings.accounts.some(saved => saved.home === account.home)) continue
    const path = tildeHome(account.home, help.ground.homes.home)
    const label = path.length <= 80 ? path : `${account.name} (${shorten(path, 50)})`
    folders.set(label, account.home)
    if (folders.size === 4) break
  }
  return folders
}

async function askFolder($: EngineInterface, help: Batch): Promise<void> {
  const folders = unlisted(help)
  const choices = [...folders.keys()]
  if (choices.length === 0) choices.push(LOOK_NAME)
  if (choices.length === 1) choices.push('Cancel')
  const answer = await ask($, help, 'Which Codex home should be added (use Other to type or paste a folder)?', choices)
  if (answer === LOOK_NAME) help.panel.note = await lookAgain($, help)
  else if (answer !== null && answer !== 'Cancel') await addFolder($, help, folders.get(answer) ?? answer)
}

/** Resolve the target again by id against confirmed settings. A stale row cannot name its replacement. */
async function apply($: EngineInterface, help: Batch, item: Item, action: Action): Promise<boolean> {
  const settings = derive(help.ground)
  if (action.kind === 'move') {
    help.panel.cursor = item.id
  } else if (item.kind === 'setting' && action.kind === 'set') {
    const choice = item.row.choices.find(c => c.value === action.value && c.value !== EARLIER)
    if (!choice) return false
    help.panel.cursor = item.id
    if (item.row.current !== action.value) await save($, help, item.id, stored(item.id, action.value), `${item.row.name} ${choice.label}`)
  } else if (item.kind === 'account' && action.kind === 'tick') {
    help.panel.cursor = item.id
    if (item.isTicked !== action.value) await setTick($, help, item.account, action.value)
  } else if (item.kind === 'account' && action.kind === 'rename') {
    if (!item.isTicked) return true
    help.panel.cursor = item.id
    const names = new Set(shownAccounts(settings, help.ground.homes.home).map(a => a.name))
    const choices = ['personal', 'work'].map(name => uniqueAccountName(name, names))
    const current = shownName(settings, item.account, true, help.ground.homes.home)
    if (help.inWindow) {
      help.panel.question = { kind: 'rename', id: crypto.randomUUID(), row: item.id, home: item.account.home, name: current }
      help.asked = true
      return true
    }
    const answer = await ask($, help, `What should “${current}” be called (use Other for a different name)?`, choices)
    if (answer !== null) await rename($, help, item.account, answer)
  } else if (item.kind === 'add' && action.kind === 'add') {
    help.panel.cursor = item.id
    if (help.inWindow) {
      help.panel.question = { kind: 'add', id: crypto.randomUUID(), folders: [...unlisted(help)].map(([label, home]) => ({ label, home })) }
      help.asked = true
    } else await askFolder($, help)
  } else if (item.kind === 'look' && action.kind === 'look') {
    help.panel.cursor = item.id
    help.panel.note = await lookAgain($, help)
  } else return false
  return true
}

// A delayed dispatch may still see a snapshot from before our last write. Never prefer it to a newer version from
// the host. Versions only grow, so our last write stays good across a reload in this scope until the host has a newer.
let latest: Revision | undefined
let queue = Promise.resolve()

function inTurn<T>(work: () => Promise<T>): Promise<T> {
  const turn = queue.then(work)
  queue = turn.then(() => undefined, () => undefined)
  return turn
}

async function revision($: EngineInterface): Promise<Revision> {
  const { value, version } = await $.state.get(panelRef)
  if (latest && latest.version >= version) {
    return { panel: { ...latest.panel }, version: latest.version }
  }
  return { panel: { ...(value ?? NO_PANEL) }, version }
}

const superseded = new Error('Another settings menu update took precedence')

function stopOnConflict(error: unknown): void {
  if (error !== superseded) throw error
}

async function publish($: EngineInterface, state: Revision): Promise<void> {
  if (state.panel.note) state.panel.note = shorten(state.panel.note, 512)
  // The batch replaces saved and receipts, so a shallow copy keeps each publication independent.
  const panel = { ...state.panel }
  const result = await $.state.set(panelRef, panel, { ifVersion: state.version })
  if (!result.isSet) {
    latest = undefined
    throw superseded
  }
  state.version = result.version
  latest = { panel, version: state.version }
}

export function menuFault($: EngineInterface): Promise<void> {
  return inTurn(async () => {
    const state = await revision($)
    state.panel.failed = true
    await publish($, state)
  }).catch(stopOnConflict)
}

/** Only an accepted write from outside the menu supersedes a confirmation from this opening. */
export function outsideSave($: EngineInterface, key: string, value: ConfigValue): Promise<void> {
  return inTurn(async () => {
    confirm(key, value)
    $.ui.invalidate('ui.render')
    const state = await revision($)
    if (!state.panel.saved || !(key in state.panel.saved)) return
    const saved = { ...state.panel.saved }
    delete saved[key]
    state.panel.saved = saved
    await publish($, state)
  }).catch(stopOnConflict)
}

type Post = { opened: string; instance: string; commands: Command[] }

/** An unusable entry cannot poison the rest of the outbox. Never accept a key or arbitrary config field. */
export function menuPost(data: unknown): Post | null {
  if (!data || typeof data !== 'object') return null
  const { opened, instance, commands } = data as Partial<Post>
  if (typeof opened !== 'string' || typeof instance !== 'string' || !/^[a-f0-9-]{36}$/i.test(instance)) return null
  if (!Array.isArray(commands) || commands.length > MAX_WAITING) return null
  const valid = commands.filter(c => {
    if (!c || !Number.isSafeInteger(c.seq) || c.seq < 1 || typeof c.row !== 'string' || c.row.length > 72) return false
    switch (c.kind) {
      case 'set': return typeof c.value === 'string' && c.value.length <= 64
      case 'tick': return typeof c.value === 'boolean'
      case 'move':
      case 'rename':
      case 'add':
      case 'look': return true
      default: return false
    }
  })
  return valid.length ? { opened, instance, commands: valid.sort((a, b) => a.seq - b.seq) } : null
}

/** Resolve inline keys locally. The Client already resolved its keys against its own preview. */
async function runMenu($: EngineInterface, batch: Batch, input: Post | ClientKeyEvent[]): Promise<void> {
  const panel = batch.panel
  let settings = derive(batch.ground)
  let items = await menuItems(settings)
  const execute = async (action: Action, receipt?: Receipt) => {
    const item = items.find(row => row.id === action.row)
    if (item) {
      if (!(await apply($, batch, item, action))) return false
    } else {
      // A prior save may have removed the target. Acknowledge it without editing a neighbour.
      if (!/^(account:|folder:)/.test(action.row) || !['move', 'tick', 'rename'].includes(action.kind)) return false
    }
    if (receipt) {
      panel.receipts = [...(panel.receipts ?? []).filter(r => r.instance !== receipt.instance), receipt]
    }
    await publish($, batch)
    if (action.kind !== 'move') $.ui.invalidate('ui.render')
    settings = derive(batch.ground)
    items = await menuItems(settings)
    return true
  }
  if (Array.isArray(input)) {
    for (const key of input) {
      if (!isMenuKey(key)) continue
      const rows = items.map(item => menuRow(item, settings, batch.ground.homes.home))
      const cursor = cursorId(items, panel.cursor)
      const action = actionFor(rows, cursor, key.key, null, null)
      if (!action || (panel.cursor && cursor !== panel.cursor && action.kind !== 'move')) continue
      await execute(action)
      if (batch.asked) break
    }
  } else {
    const { instance } = input
    const previous = panel.receipts?.find(r => r.instance === instance)?.seq ?? 0
    let seq = previous
    for (const command of input.commands) {
      if (command.seq <= seq || command.seq > previous + MAX_WAITING) continue
      if (await execute(command, { instance, seq: command.seq })) seq = command.seq
      if (batch.asked) break
    }
  }
  const cursor = cursorId(items, panel.cursor)
  if (panel.cursor && panel.cursor !== cursor) {
    panel.cursor = cursor
    await publish($, batch)
  }
}

/** Drain the inline queue when its turn starts. An ask consumes any trailing keys, even on dismissal. */
export function menuTurn($: EngineInterface, input: Post | ClientKeyEvent[], refreshUsage?: () => void): Promise<void> {
  return inTurn(async () => {
    const keys = Array.isArray(input) ? input.splice(0) : input
    if (Array.isArray(keys) && !keys.length) return
    const state = await revision($)
    // While a question is up the menu is not drawn: a late post or a key meant for the menu is dropped.
    if (state.panel.failed || state.panel.question || (!Array.isArray(keys) && keys.opened !== (state.panel.opened ?? ''))) return
    // Batches run one at a time: a save still marked in flight is one whose batch stopped before its answer.
    delete state.panel.saving
    // A confirmed value the options moved away from since was changed elsewhere: let the options win from here on.
    const saved = keptSaved(givenOptions(), state.panel)
    if (saved && Object.keys(saved).length !== Object.keys(state.panel.saved ?? {}).length) state.panel.saved = saved
    const batch = { ...state, ground: await groundOf($, state.panel), asked: false, inWindow: !Array.isArray(keys), refreshUsage }
    try {
      await runMenu($, batch, keys)
    } finally {
      if (batch.asked && Array.isArray(input)) input.length = 0
    }
    if (batch.panel.question) void $.ui.focus({ requestId: PANEL_ID, key: 'answer' }).catch(() => undefined)
  }).catch(stopOnConflict)
}

/** What the person gave a question in the window: typed text, a found folder picked, or Look again. */
export type Answer = { text: string } | { home: string } | { look: true }

/**
 * Answers the open question `id`: the same checks and saves as the dialog's answer, then back to the menu with its
 * note. An answer for a question that is no longer the open one does nothing.
 */
export function answerQuestion($: EngineInterface, id: string, answer: Answer, refreshUsage?: () => void): Promise<void> {
  return inTurn(async () => {
    const state = await revision($)
    const question = state.panel.question
    if (!question || question.id !== id || state.panel.failed) return
    delete state.panel.saving
    delete state.panel.question
    const batch: Batch = { ...state, ground: await groundOf($, state.panel), asked: false, inWindow: true, refreshUsage }
    if (question.kind === 'rename') {
      batch.panel.cursor = question.row
      const item = (await menuItems(derive(batch.ground))).find(row => row.id === question.row)
      const settings = derive(batch.ground)
      if (item?.kind !== 'account' || !item.isTicked) batch.panel.note = 'Not renamed: that account is no longer ticked.'
      // The name shown in the question must still be this folder's: else the answer would undo a rename made since.
      else if (item.account.home !== question.home || shownName(settings, item.account, true, batch.ground.homes.home) !== question.name) {
        batch.panel.note = 'Not renamed: the account changed meanwhile.'
      } else if ('text' in answer) await rename($, batch, item.account, answer.text)
    } else {
      batch.panel.cursor = ADD
      if ('look' in answer) batch.panel.note = await lookAgain($, batch)
      else await addFolder($, batch, 'home' in answer ? answer.home : answer.text)
    }
    await publish($, batch)
    $.ui.invalidate('ui.render')
  }).catch(stopOnConflict)
}

/**
 * Back from the open question `id` (its Back row, or the menu closing): to the menu on the row it came from, nothing
 * saved. A late press for a question that is no longer the open one does nothing.
 */
export function leaveQuestion($: EngineInterface, id: string): Promise<void> {
  return inTurn(async () => {
    const state = await revision($)
    const question = state.panel.question
    if (!question || question.id !== id) return
    delete state.panel.question
    state.panel.cursor = question.kind === 'rename' ? question.row : ADD
    await publish($, state)
    $.ui.invalidate('ui.render')
  }).catch(stopOnConflict)
}

/**
 * /aresx settings in words, where the menu can't open: each setting by its name with the value in use and the
 * /config line that changes it (the rows are hidden from the /config menu, but take `/config key=value`).
 */
export function settingsText(settings: Settings, notes: string[], plugin: string, home: string | null): string {
  const rows = settingRows(settings)
  const width = Math.max(...rows.map(r => r.name.length), 'Accounts'.length)
  const valueOf = (row: SettingRow) => row.choices.find(c => c.value === row.current)?.label ?? row.current
  // What /config takes: a toggle's true or false, a choice's words.
  const takes = (row: SettingRow) =>
    row.key === 'display' ? 'true, false' : row.choices.filter(c => c.value !== EARLIER).map(c => c.value).join(', ')
  const accounts = settings.accounts.length === 0
    ? 'none (the default Codex home is not read: below)'
    : settings.accounts.map(a => `${settings.isDefaultAccount && a.home !== null ? accountName(a.home, home) : a.name} (${a.home === null ? 'default' : tildeHome(a.home, home)})`).join(', ')
  const lines = [
    'aresx settings. Change one with /config <key>=<value>:',
    '',
    ...rows.map(row => `  ${row.name.padEnd(width)}  ${valueOf(row)}\n  ${' '.repeat(width)}  ${plugin}.${row.key}: ${takes(row)}`),
    `  ${'Accounts'.padEnd(width)}  ${accounts}`,
    `  ${' '.repeat(width)}  ${plugin}.codex_accounts: name=folder, name=folder (empty: the default Codex home)`,
    '',
    `Only in /config: the short name for /aresx (${settings.shortName ?? 'none'}; ${plugin}.short_name) and how often usage`,
    `is read (every ${settings.usageMinutes} minutes; ${plugin}.usage_minutes, at least 2).`,
  ]
  const problems = [...settings.problems, ...notes]
  if (problems.length > 0) lines.push('', 'Not used as given:', ...problems.map(p => `  ${p}`))
  return lines.join('\n')
}

/**
 * Opens the menu for the person's /aresx settings, in the whole window as Claude Code's own settings open. One the
 * surface can't place now (a surface that draws no panes) is closed again: the settings in words answer instead,
 * and no menu turns up later unasked.
 */
export async function openPanel($: EngineInterface, rows: number): Promise<{ isPlaced: boolean; reason?: string }> {
  // A new open starts on the first row, without the last one's note.
  await inTurn(async () => {
    const state = await revision($)
    state.panel = { note: null, opened: crypto.randomUUID() }
    await publish($, state)
  })
  // The tallest inline seat off the fullscreen layout: as tall as the menu.
  const opened = await $.ui.open({ id: PANEL_ID, title: PANEL_TITLE, placement: 'full', focus: true, closeOnEscape: true, holdToasts: true, rows })
  if (opened.isPlaced) return { isPlaced: true }
  await $.ui.close({ id: PANEL_ID }).catch(() => undefined)
  return { isPlaced: false, reason: opened.reason }
}
