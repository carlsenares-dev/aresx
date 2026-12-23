// The aresx jobs display in Claude Code: a status line row, a strip above the prompt, /aresx, and toasts.
// The parts live beside this file; this one wires them to the engine's events.
import { atom, read, update } from 'claude-code'
import type { ClientKeyEvent, Color, EngineInterface, Register } from 'claude-code'
import type { LineColor, Settings } from './settings'
import { configRefusal, parseShortName } from './settings'
import { HIDDEN_STRIP, NO_LINES, NO_NOTICE, NO_PANEL, NO_USAGE } from './atoms'
import { lineRows, stripRows } from './feed'
import { askingSegments, fitLine, jobsCell, width } from './statusline'
import type { Segment } from './statusline'
import { usageCell, usageSegments } from './usage'
import { noteConversation, startPolling, scopeOf, tellOnce } from './poll'
import type { Poller } from './poll'
import { keepField, noteFocused } from './focus'
import { ASK_COLOR, drawStrip, isStripShown, noteFocus } from './strip'
import { runCommand, runCommandOff } from './commands'
import type { SettingsHelp } from './commands'
import { drawingTime, jobsView } from './source'
import { derive, groundOf, homesOf, load, settingsOf } from './ground'
import { PANEL_ID, answerQuestion, drawPanel, leaveQuestion, menuFault, menuHeight, menuPost, menuTurn, openPanel, outsideSave, settingsText } from './panel'
import { isMenuKey } from './menu'

const linesAtom = atom({ plugin: 'aresx', key: 'lines' } as const, NO_LINES)
const noticeAtom = atom({ plugin: 'aresx', key: 'notice' } as const, NO_NOTICE)
const nowAtom = atom({ plugin: 'aresx', key: 'now' } as const, 0)
const stripAtom = atom({ plugin: 'aresx', key: 'strip' } as const, HIDDEN_STRIP)
const usageAtom = atom({ plugin: 'aresx', key: 'usage' } as const, NO_USAGE)

/**
 * The line's colors by their plain names: the terminal's own named colors, which look like their names in its
 * theme (Claude Code's theme keys did not: "blue" was the suggestion color), and Claude's orange.
 */
const LINE_COLORS: Record<LineColor, { color?: Color; dimColor?: true }> = {
  normal: {},
  grey: { dimColor: true },
  blue: { color: 'blue' },
  green: { color: 'green' },
  cyan: { color: 'cyan' },
  purple: { color: 'magenta' },
  orange: { color: '#D77757' },
}

/**
 * How a run of the line is drawn: the warning color, the color a question waits in, dim, or the line's own color from
 * the settings.
 */
export function toneProps(tone: Segment['tone'], color: LineColor): { color?: Color; dimColor?: true } {
  if (tone === 'warn') return { color: 'warning' }
  if (tone === 'ask') return { color: ASK_COLOR }
  if (tone === 'dim') return { dimColor: true }
  return LINE_COLORS[color]
}

const ARGUMENTS = '[jobs [name] | usage | settings | help]'

let poller: Poller | null = null

function refreshUsage(): void {
  void poller?.usage().catch(() => undefined)
}

/** The field of one of this plugin's own /config rows (`aresx.warn_at` is warn_at), or null for another's row. */
function ownField($: EngineInterface, e: { key: string; provider?: { plugin: string } }): string | null {
  // A row with no provider named is none of ours (the test kit hands the plugin's own writes to its hooks so).
  if (e.provider?.plugin !== $.plugin.name) return null
  return e.key.slice(e.key.lastIndexOf('.') + 1)
}

const said = (error: unknown) => (error instanceof Error ? error.message : String(error))

const DESCRIPTION = 'aresx jobs display: show or hide the jobs strip; usage, settings, help'

/**
 * Registers /aresx, with the short name as its alias when one is given. Claude Code refuses the whole registration
 * when another command holds the alias, so checking that the name is free and taking it are one step, and a command
 * that takes the name later runs instead of ours: /aresx never displaces another command, and nothing of ours ever
 * answers a name that is another's.
 */
function registerAresx($: EngineInterface, shortName: string | null) {
  const aliases = shortName ? [shortName] : undefined
  return $.command.register({ name: 'aresx', description: DESCRIPTION, argumentHint: ARGUMENTS, immediate: true, aliases })
}

/**
 * Adds the short name to /aresx, or, when Claude Code refuses it, registers /aresx alone again and says once (per
 * name) why the short name is left out. Answers the notice, or null when the short name is set up.
 */
async function claimShortName($: EngineInterface, name: string): Promise<string | null> {
  let notice: string | null = null
  try {
    await registerAresx($, name)
  } catch (error) {
    notice =
      `The short name /${name} is not set up: Claude Code refused it (${said(error)}); another command may have that ` +
      `name. /aresx works as before. Choose another short_name in /config.`
    // The refusal took the whole registration: /aresx alone again, so it surely stands.
    await registerAresx($, null).catch(() => undefined)
  }
  await update($, noticeAtom, () => notice)
  if (notice === null) return null
  const told = `told-short-name:${name}`
  try {
    if (!(await $.store.get(told))) {
      await $.store.set(told, true)
      $.ui.toast(notice)
    }
  } catch {
    $.ui.toast(notice)
  }
  return notice
}

async function answer($: EngineInterface, args: string): Promise<string> {
  const current = await settingsOf($)
  const home = (await homesOf($)).home
  const help: SettingsHelp = { open: () => openPanel($, menuHeight(current)), text: notes => settingsText(current, notes, $.plugin.name, home) }
  if (!current.isOn) return runCommandOff($, args, current, help)
  if (!poller) return 'The jobs display has not started yet in this session.'
  return runCommand($, args, current, poller, help)
}

const failed = (error: unknown) => `/aresx failed: ${said(error)}`

async function reply($: EngineInterface, args: string) {
  return { text: await answer($, args).catch(failed), isTextDisplayOnly: true as const }
}

export const register: Register = (on, given) => {
  load(given)
  poller = null
  const shortName = parseShortName(given.short_name).name

  on('session.start', async ($, e, next) => {
    const current = await settingsOf($)
    const now = await $.clock.now()
    await update($, nowAtom, () => now)
    await noteConversation($)
    // The reads first: the status line and the strip work even if a command cannot be registered. With the display
    // off nothing is read.
    if (current.isOn) poller ??= startPolling($)
    // /aresx alone first, so it stands whatever happens after.
    try {
      await registerAresx($, null)
    } catch (error) {
      $.ui.toast(`aresx: /aresx could not be registered (${said(error)}).`)
    }
    // Give settings its own entry in slash-command suggestions.
    try {
      await $.command.register({ name: 'aresx-settings', description: 'Open the aresx settings menu', immediate: true })
    } catch (error) {
      $.ui.toast(`aresx: /aresx-settings could not be registered (${said(error)}). Use /aresx settings.`)
    }
    if (current.isOn) for (const problem of current.unusedEnv) await tellOnce($, `aresx: ${problem}`).catch(() => undefined)
    // The short name after the plugins beneath have started: a command they register at start keeps its name.
    const started = await next(e)
    if (shortName) await claimShortName($, shortName).catch(() => null)
    // No short name (any more): a refusal of an earlier one, kept through the reload, no longer applies.
    else await update($, noticeAtom, () => null).catch(() => null)
    return started
  })

  // "This session" is the conversation the session holds: a /clear or /resume binds another, so read again for it.
  // Observing only: should this hook fail, the swap goes on as it would without it.
  on('session.load', async ($, e, next) => {
    const loaded = await next(e)
    if (loaded.id !== undefined) {
      await noteConversation($).catch(() => false)
      poller?.soon()
    }
    return loaded
  }).catch(($, e, next) => next(e))

  // The folder of "this folder" moved.
  on('classic.CwdChanged', async ($, e, next) => {
    const result = await next(e)
    if (await noteConversation($).catch(() => false)) poller?.soon()
    return result
  }).catch(($, e, next) => next(e))

  // A turn that starts or ends may have started or stopped a job: read again soon, and often while the session works.
  on('session.state', ($, e, next) => {
    poller?.sessionState(e.status)
    return next(e)
  })

  // /config keeps one aresx row, whether aresx shows anything; /aresx settings has the rest. A hidden row still
  // takes /config key=value. Should this hook fail, the menu shows the row, which is harmless.
  on('config.describe', ($, e, next) => {
    const field = ownField($, e)
    return field === null || field === 'display' ? next(e) : next({ ...e, isHidden: true })
  })

  // A value the person types in /config is refused with the reason, rather than read in some other way later. The
  // menu also calls the validator because the engine skips this plugin's own hook on its writes.
  on('config.set', async ($, e, next) => {
    const field = ownField($, e)
    const why = field === null ? null : configRefusal(field, e.value, (await homesOf($)).home)
    if (why !== null) return { deny: `aresx: ${why}` }
    const result = await next(e)
    // Not awaited: the panel update waits for any menu turn, and the write must not.
    if (field !== null && result.deny === undefined) void outsideSave($, field, result.value).catch(() => undefined)
    return result
  })

  // Claude Code resolves the optional short name to "aresx" before dispatch.
  on('command.run', { command: 'aresx' }, ($, e) => reply($, e.args))
  on('command.run', { command: 'aresx-settings' }, $ => reply($, 'settings'))

  // Under the person's own status line: jobs, then Codex usage, in one row of the line's color. What is set to show
  // beside the prompt shows here outside the fullscreen layout, which has no such spot.
  on('ui.render', { component: 'StatusLine' }, async ($, e, next) => {
    const current = await settingsOf($)
    if (!current.isOn) return next(e)
    const isHere = (place: Settings['jobsPlace']) => place === 'status line' || (place === 'beside the prompt' && e.viewport?.isFullscreen === false)
    const wantsJobs = isHere(current.jobsPlace)
    const wantsUsage = isHere(current.usagePlace)
    if (e.props.maxRows < 1 || (!wantsJobs && !wantsUsage)) return next(e)
    const now = await drawingTime($)
    const { feed, clock } = await jobsView($, now)
    const rows = wantsJobs ? lineRows(feed, await scopeOf($, current), clock.at) : []
    const usage = wantsUsage ? usageSegments(await read($, usageAtom), current, now) : []
    const health = { ...clock, unreadable: feed?.errors.length ?? 0 }
    const segments = fitLine(rows, usage, e.props.columns - 1, current, clock.at, wantsJobs ? health : undefined)
    const ownRows = e.props.text === null ? 0 : e.props.text.split('\n').length
    if (segments.length === 0 || ownRows >= e.props.maxRows) return next(e)
    const { Box, Text } = $.ui.resolve(e)
    const line = (
      <Text wrap="truncate">
        {segments.map(segment => (
          <Text {...toneProps(segment.tone, current.color)}>{segment.text}</Text>
        ))}
      </Text>
    )
    if (ownRows === 0) return <Box flexDirection="column">{line}</Box>
    return (
      <Box flexDirection="column">
        {await next(e)}
        {line}
      </Box>
    )
  })

  // The small spot beside the typing line, in the fullscreen layout: "2 jobs, 1 asks", "Codex 39% 86%".
  on('ui.render', { component: 'BesidePrompt' }, async ($, e, next) => {
    const current = await settingsOf($)
    if (!current.isOn) return next(e)
    const wantsJobs = current.jobsPlace === 'beside the prompt'
    const wantsUsage = current.usagePlace === 'beside the prompt'
    if (!wantsJobs && !wantsUsage) return next(e)
    const now = await drawingTime($)
    const { feed, clock } = await jobsView($, now)
    const health = { ...clock, unreadable: feed?.errors.length ?? 0 }
    const rows = wantsJobs ? lineRows(feed, await scopeOf($, current), clock.at) : []
    const jobs = wantsJobs ? jobsCell(rows, health) : []
    const usage = wantsUsage ? usageCell(await read($, usageAtom), current, now) : []
    const all: Segment[] = jobs.length && usage.length ? [...jobs, { text: ' · ', tone: 'dim' }, ...usage] : [...jobs, ...usage]
    // Where not all of it fits, the jobs stay; where those don't, a question waiting does.
    const asking = clock.staleFor === null ? askingSegments(rows) : []
    const segments = [all, jobs, asking].find(cell => cell.length > 0 && width(cell) <= e.props.maxColumns)
    if (!segments) return next(e)
    const { Text } = $.ui.resolve(e)
    return (
      <Text wrap="truncate">
        {segments.map(segment => (
          <Text {...toneProps(segment.tone, current.color)}>{segment.text}</Text>
        ))}
      </Text>
    )
  })

  // The strip above the prompt: hidden until /aresx, or (a setting) while jobs run.
  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey) return next(e)
    const current = await settingsOf($)
    if (!current.isOn) return next(e)
    const now = await drawingTime($)
    const { feed, source, clock } = await jobsView($, now)
    const rows = stripRows(feed, await scopeOf($, current), clock.at)
    const strip = await read($, stripAtom)
    if (!isStripShown(strip, rows, current)) {
      keepField($, e.requestId, null)
      return next(e)
    }
    const lines = await read($, linesAtom)
    const unreadable = feed?.errors ?? []
    const { at, staleFor, isRead } = clock
    const view = { rows, strip, lines, source, now, at, staleFor, isRead, unreadable, columns: e.props.bodyColumns, isFocused: e.props.isFocused !== false }
    const tree = drawStrip($.ui.resolve(e), $, view, {
      settings: current,
      readLines: () => poller?.lines() ?? Promise.resolve(),
      readSoon: () => poller?.soon(),
      problem: () => poller?.problem() ?? null,
    })
    keepField($, e.requestId, tree)
    return tree
  })

  // Which of the strip's elements the person moved to: an answer field stays while it has the keys. Observing only;
  // the plugin's own moves only give a field its keys back.
  on('ui.focus', { component: 'AbovePrompt' }, async ($, e, next) => {
    const moved = await next(e)
    if (moved.deny === undefined && e.origin.kind === 'person') {
      noteFocused(e.requestId, e.element)
      await noteFocus($, e.element)
    }
    return moved
  }).catch(($, e, next) => next(e))

  // The settings menu /aresx settings opens. A saved setting reloads the plugin; the pane stays open and this hook,
  // loaded again, draws the menu with the new settings, its cursor and note kept in $.state.
  on('ui.render', { component: 'Pane' }, async ($, e, next) => {
    if (e.requestId !== PANEL_ID) return next(e)
    const panel = (await $.state.get({ plugin: 'aresx', key: 'panel' })).value ?? NO_PANEL
    const ground = await groundOf($, panel)
    const home = ground.homes.home
    const now = await drawingTime($)
    const view = { settings: derive(ground), usage: await read($, usageAtom), panel, isFullscreen: e.viewport?.isFullscreen, now }
    const place = { surface: e.surface, placement: e.props.placement, columns: e.props.bodyColumns, rows: e.props.scroll.bodyRows }
    return drawPanel($.ui.resolve(e), view, place, home, {
      answer: (id, answer) => void answerQuestion($, id, answer, refreshUsage).catch(() => undefined),
      back: id => void leaveQuestion($, id).catch(() => undefined),
    })
  })

  // Escape in a rename or folder question closes the whole menu, as in the menu: no hook can keep the whole window
  // once Escape left it. The question goes with the menu, never to come back (an open also starts without one; an
  // unload runs no hooks). Observing only: the close is never refused or waited on.
  on('ui.close', async ($, e, next) => {
    if (e.id !== PANEL_ID) return next(e)
    const question = (await $.state.get({ plugin: 'aresx', key: 'panel' })).value?.question
    if (question) void leaveQuestion($, question.id).catch(() => undefined)
    return next(e)
  }).catch(($, e, next) => next(e))

  // The engine redraws the pane after a Client fault. Leave it out until the next explicit open.
  on('ui.fault', { component: 'Pane', requestId: PANEL_ID }, async ($, e, next) => {
    if (e.element === 'menu') await menuFault($)
    return next(e)
  })

  on('ui.message', { component: 'Pane', requestId: PANEL_ID }, async ($, e, next) => {
    const post = e.element === 'menu' ? menuPost(e.data) : null
    if (post) await menuTurn($, post, refreshUsage)
    return next(e)
  })

  // Answer within the key deadline. Collect arrivals while a previous save waits.
  const pending: ClientKeyEvent[] = []
  on('ui.key', { component: 'Pane', requestId: PANEL_ID }, async ($, e, next) => {
    if (!isMenuKey(e)) return next(e)
    // A question in the window has the keys: its field and picks take them.
    if ((await $.state.get({ plugin: 'aresx', key: 'panel' })).value?.question) return next(e)
    pending.push(e)
    if (pending.length === 1) void menuTurn($, pending, refreshUsage).catch(() => undefined)
    return {}
  })
}
