// The Client resolves keys locally. The hook sees only absolute commands, including the row to restore on remount.
import type { BoxProps, ClientKeyEvent, ClientSurface, ElementConstructor, TextProps } from 'claude-code'

/** One line of the menu: a section's header, a quiet label, or a row the cursor can stand on. */
export type MenuLine =
  | { kind: 'section'; text: string }
  | { kind: 'label'; text: string }
  | MenuRow

export type MenuRow = {
  kind: 'row'
  id: string
  name: string
  value: string
  isDim: boolean
  choices?: { value: string; label: string }[]
  current?: string
  ticked?: boolean
}

/** Everything the menu draws, as plain data (no undefined anywhere: it crosses to the surface as JSON). */
export type MenuView = {
  title: string
  lines: MenuLine[]
  /** The row the cursor is on, by its id. */
  cursor: string
  note: { text: string; isRefusal: boolean } | null
  /** The keys, in Claude Code's manner: "↑↓ to move · ←→ to change · Esc to close". */
  footer: string
  /** Whether the menu draws its own frame (the whole window); a docked or inline pane is framed already. */
  isFramed: boolean
  /** The menu's width and the name column's, in cells. */
  width: number
  nameWidth: number
  above: boolean
  below: boolean
  // Just outside the window, so even a one-row pane can scroll.
  before: string | null
  after: string | null
  opened: string
  receipts: Receipt[]
}

export type Receipt = { instance: string; seq: number }
export type Action =
  | { kind: 'move' | 'rename' | 'add' | 'look'; row: string }
  | { kind: 'set'; row: string; value: string }
  | { kind: 'tick'; row: string; value: boolean }

export type Command = Action & { seq: number }

type Tables = { Box: ElementConstructor<BoxProps>; Text: ElementConstructor<TextProps> }

/** The color Claude Code's own menus draw the cursor row in. */
const CURSOR_COLOR = 'suggestion'

/** The rows lines take: a section header after another line has a blank line above it. */
const heightOf = (lines: MenuLine[]) => lines.reduce((rows, line, i) => rows + (line.kind === 'section' && i > 0 ? 2 : 1), 0)

/** The lines that fit in `room` rows, around the cursor: "↑ more" and "↓ more" stand for the ones left out. */
export function visibleLines(lines: MenuLine[], cursor: string, room: number): { lines: MenuLine[]; above: boolean; below: boolean } {
  if (heightOf(lines) <= room) return { lines, above: false, below: false }
  const fits = Math.max(1, room - 2)
  let start = Math.max(0, lines.findIndex(line => line.kind === 'row' && line.id === cursor))
  let end = start + 1
  // Grow the window from the cursor's row, below and above in turn, while it fits.
  for (let grew = true; grew; ) {
    grew = false
    if (end < lines.length && heightOf(lines.slice(start, end + 1)) <= fits) {
      end += 1
      grew = true
    }
    if (start > 0 && heightOf(lines.slice(start - 1, end)) <= fits) {
      start -= 1
      grew = true
    }
  }
  return { lines: lines.slice(start, end), above: start > 0, below: end < lines.length }
}

/** The menu: a title, the sections and rows (the cursor's highlighted), the note, and the keys under it. */
export function drawMenu({ Box, Text }: Tables, view: MenuView) {
  const more = (text: string) => (
    <Box paddingLeft={2}>
      <Text dimColor>{text}</Text>
    </Box>
  )
  const line = (item: MenuLine, i: number) => {
    if (item.kind === 'section') {
      return (
        <Box marginTop={i === 0 ? 0 : 1}>
          <Text bold dimColor>{item.text}</Text>
        </Box>
      )
    }
    if (item.kind === 'label') {
      return (
        <Box paddingLeft={2}>
          <Text dimColor>{item.text}</Text>
        </Box>
      )
    }
    const isCursor = item.id === view.cursor
    // The cursor row in Claude Code's selection color; no prop is ever undefined (the tree crosses as plain data).
    const color = isCursor ? { color: CURSOR_COLOR } : {}
    return (
      <Box flexDirection="row">
        <Box width={2} flexShrink={0}>
          <Text {...color}>{isCursor ? '❯' : ' '}</Text>
        </Box>
        <Box width={view.nameWidth} flexShrink={0}>
          <Text {...color} wrap="truncate">{item.name}</Text>
        </Box>
        <Box width={2} flexShrink={0} />
        <Box flexGrow={1} flexShrink={1}>
          <Text {...color} dimColor={item.isDim && !isCursor}>{item.value}</Text>
        </Box>
      </Box>
    )
  }
  const frame = view.isFramed ? { borderStyle: 'round', borderColor: 'permission', paddingX: 1 } : { paddingX: 1 }
  return (
    <Box flexDirection="column" width={view.width}>
      <Box flexDirection="column" {...frame}>
        <Text bold>{view.title}</Text>
        <Text>{' '}</Text>
        {view.above ? more('↑ more') : null}
        {view.lines.map(line)}
        {view.below ? more('↓ more') : null}
        {view.note ? <Text>{' '}</Text> : null}
        {view.note ? <Text {...(view.note.isRefusal ? { color: 'warning' } : { dimColor: true })}>{view.note.text}</Text> : null}
      </Box>
      <Box paddingX={view.isFramed ? 2 : 1} marginTop={view.isFramed ? 0 : 1}>
        <Text dimColor>{view.footer}</Text>
      </Box>
    </Box>
  )
}

const isEnter = (key: string) => key === 'return' || key === 'enter'
const isSpace = (key: string) => key === 'space' || key === ' '

/** The host owns all text input, including paste. */
export function isMenuKey(key: ClientKeyEvent): boolean {
  if (key.ctrl || key.meta) return false
  return ['up', 'down', 'left', 'right', 'home', 'end', 'pageup', 'pagedown'].includes(key.key) || isEnter(key.key) || isSpace(key.key)
}

export const FOOTERS = {
  setting: '↑↓ to move · ←→ to change · Esc to close',
  ticked: '↑↓ to move · Space to untick · Enter to rename · Esc to close',
  unticked: '↑↓ to move · Space to tick · Esc to close',
  add: '↑↓ to move · Enter to add a folder · Esc to close',
  look: '↑↓ to move · Enter to look again · Esc to close',
  readOnly: 'Shown only here: /aresx settings in the terminal changes them',
}

export function footerFor(row: MenuRow): string {
  if (row.ticked !== undefined) return row.ticked ? FOOTERS.ticked : FOOTERS.unticked
  return row.id === 'add-folder' ? FOOTERS.add : row.id === 'look-again' ? FOOTERS.look : FOOTERS.setting
}

/** Resolve one key against what the person sees, including steps still awaiting confirmation. */
export function actionFor(rows: MenuRow[], cursor: string, key: string, before: string | null, after: string | null): Action | null {
  const at = rows.findIndex(row => row.id === cursor)
  const row = rows[at]
  if (!row) return null
  switch (key) {
    case 'home':
    case 'pageup':
      return { kind: 'move', row: 'display' }
    case 'end':
    case 'pagedown':
      return { kind: 'move', row: 'terminal' }
    case 'up':
      return { kind: 'move', row: rows[at - 1]?.id ?? before ?? cursor }
    case 'down':
      return { kind: 'move', row: rows[at + 1]?.id ?? after ?? cursor }
  }
  if (row.choices) {
    const choices = row.choices
    const index = choices.findIndex(c => c.value === row.current)
    const step = key === 'left' ? -1 : 1
    // An earlier value isn't in choices. Step to the last or the first directly.
    const next = index < 0 ? (step < 0 ? choices.length - 1 : 0) : (index + step + choices.length) % choices.length
    const choice = choices[next]
    return choice && choice.value !== row.current ? { kind: 'set', row: cursor, value: choice.value } : null
  }
  if (row.ticked !== undefined) {
    if (row.ticked && isEnter(key)) return { kind: 'rename', row: cursor }
    return { kind: 'tick', row: cursor, value: !row.ticked }
  }
  if (key === 'left') return null
  return { kind: row.id === 'add-folder' ? 'add' : 'look', row: cursor }
}

export const MAX_WAITING = 200

type Local = {
  note: string | null
  opened: string
  cursor: string
  instance: string
  seq: number
  waiting: Command[]
  deferred: string[]
}

/** Replay unacknowledged values over fresh props. A refusal or rewrite takes effect with its receipt. */
function preview(rows: MenuRow[], command: Command): void {
  const row = rows.find(r => r.id === command.row)
  if (!row) return
  if (command.kind === 'set') {
    row.current = command.value
    row.value = row.choices?.find(c => c.value === command.value)?.label ?? row.value
  } else if (command.kind === 'tick') {
    row.ticked = command.value
    row.name = (command.value ? '[x]' : '[ ]') + row.name.slice(3)
  }
}

export default function Menu(view: MenuView, surface: ClientSurface<Local>) {
  const note = view.note?.text ?? null
  const previous = surface.state
  const local: Local = previous?.opened === view.opened ? previous : {
    note, opened: view.opened, cursor: view.cursor, instance: crypto.randomUUID(), seq: 0, waiting: [], deferred: [],
  }
  const ack = view.receipts.find(r => r.instance === local.instance)?.seq ?? 0
  const waiting = local.waiting.filter(c => c.seq > ack)
  // A destination can disappear while its window loads. Never redirect a buffered edit to another row.
  const destination = local.waiting.at(-1)?.row
  const deferred = !waiting.length && destination && destination !== view.cursor ? [] : [...local.deferred]
  const lines = view.lines.map(line => ({ ...line }))
  const rows = lines.filter((line): line is MenuRow => line.kind === 'row')
  for (const command of waiting) preview(rows, command)
  // Only the active full-seat Client owns its cursor. A late post from the old mount can still
  // deliver a save. Inline key hooks, in contrast, move the cursor through props.
  const keepCursor = view.isFramed && local.seq > 0 && rows.some(row => row.id === local.cursor)
  let cursor = waiting.length || keepCursor ? local.cursor : view.cursor
  let seq = local.seq

  // If a move crosses the window edge, wait for the rows at its destination. Never interpret a
  // following change against the row we just left. One post supersedes earlier posts in a frame.
  const post = () => surface.post({ opened: view.opened, instance: local.instance, commands: [...waiting] })
  function flush(retry = false) {
    const start = seq
    while (deferred.length && rows.some(r => r.id === cursor)) {
      const action = actionFor(rows, cursor, deferred.shift()!, view.before, view.after)
      if (!action) continue
      const command = { ...action, seq: ++seq }
      cursor = command.row
      preview(rows, command)
      waiting.push(command)
      if (command.kind === 'rename' || command.kind === 'add') deferred.length = 0
    }
    surface.setState({ note, opened: view.opened, cursor, instance: local.instance, seq, waiting: [...waiting], deferred: [...deferred] })
    if (seq !== start || retry) post()
  }

  const received = waiting.length !== local.waiting.length
  // A competing save may have stopped this batch. Remember the changed note before retrying,
  // so the redraw caused by setState or post cannot trigger another retry.
  const retry = !received && waiting.length > 0 && note !== local.note
  if (local !== previous || received || retry || (deferred.length && rows.some(r => r.id === cursor))) flush(retry)
  surface.onKey(event => {
    if (!isMenuKey(event)) return
    if (waiting.some(c => c.kind === 'rename' || c.kind === 'add')) return post()
    if (waiting.length + deferred.length >= MAX_WAITING) return
    deferred.push(event.key)
    flush()
  })
  const row = rows.find(r => r.id === cursor)
  return drawMenu(surface.elements, row ? { ...view, lines, cursor, footer: footerFor(row) } : view)
}
