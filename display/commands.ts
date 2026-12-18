// /aresx and its words: the strip, a job by name, usage in full, the settings, help.
import { atom, read } from 'claude-code'
import type { EngineInterface } from 'claude-code'
import type { Settings } from './settings'
import { HIDDEN_STRIP, NO_NOTICE } from './atoms'
import { findRow, stripRows } from './feed'
import { usageReport } from './usage'
import { hideStrip, isStripShown, showStrip } from './strip'
import type { Poller } from './poll'
import { scopeOf } from './poll'
import { jobsView } from './source'

const noticeAtom = atom({ plugin: 'aresx', key: 'notice' } as const, NO_NOTICE)
const stripAtom = atom({ plugin: 'aresx', key: 'strip' } as const, HIDDEN_STRIP)

/** The commands; the short name only while it runs /aresx (`shortName`, from `standingShortName`). */
export function helpText(shortName: string | null): string {
  const lines = [
    '/aresx                show or hide the jobs strip above the prompt',
    '/aresx jobs [name]    show the strip, with that job open',
    '/aresx usage          Codex usage of every account: 5 hours and week, reset times, how old the reading is',
    '/aresx settings       the settings menu: ↑↓ to move, ←→ to change (saved at once), Esc to close',
    '/aresx help           this list',
  ]
  if (shortName) lines.push(`/${shortName} ...`.padEnd(22) + 'the same as /aresx')
  return lines.join('\n')
}

/**
 * The short name while it runs /aresx: set, not refused, and no other command has taken it since (Claude Code then
 * runs that one instead). Answers it, or null, and why not when it was taken since.
 */
async function standingShortName($: EngineInterface, settings: Settings, notice: string | null): Promise<{ name: string | null; taken: string | null }> {
  const name = settings.shortName
  if (!name || notice !== null) return { name: null, taken: null }
  let commands: Awaited<ReturnType<EngineInterface['command']['list']>>
  try {
    commands = await $.command.list()
  } catch {
    return { name, taken: null }
  }
  const isOther = (c: (typeof commands)[number]) => c.name.toLowerCase() === name.toLowerCase() && !(c.source === 'plugin' && c.plugin === 'aresx')
  if (!commands.some(isOther)) return { name, taken: null }
  return { name: null, taken: `The short name /${name} is now another command's, which runs instead. /aresx works as before.` }
}

/** What /aresx answers when the display is off: everything but the settings and help. */
export const OFF_TEXT = 'The aresx display is off. /aresx settings turns it on (aresx display), and so does /config.'

/** What the settings word needs: opening the menu, and the words for where it can't open. */
export type SettingsHelp = { open: () => Promise<{ isPlaced: boolean; reason?: string }>; text: (notes: string[]) => string }

/**
 * Answers /aresx settings: opens the menu, or where it can't open (no surface that draws panes, a refusal), the
 * settings in words with the /config line for each.
 */
async function answerSettings(help: SettingsHelp, notes: string[]): Promise<string> {
  let reason: string
  try {
    const opened = await help.open()
    if (opened.isPlaced) return 'aresx settings are open: ↑↓ to move, ←→ to change (saved at once), Esc to close.'
    reason = opened.reason ?? 'not placed'
  } catch (error) {
    reason = error instanceof Error ? error.message : String(error)
  }
  return `${help.text(notes)}\n\n(The menu is not shown here: ${reason}.)`
}

/** Answers /aresx while the display is off: the settings and help still work. */
export async function runCommandOff($: EngineInterface, args: string, settings: Settings, help: SettingsHelp): Promise<string> {
  const [word = ''] = args.trim().split(/\s+/).filter(Boolean)
  if (word === 'settings') return answerSettings(help, [])
  if (word === 'help') return `${OFF_TEXT}\n${helpText(null)}`
  return OFF_TEXT
}

/** Answers one run of /aresx (or its short name) with what to print. */
export async function runCommand($: EngineInterface, args: string, settings: Settings, poller: Poller, help: SettingsHelp): Promise<string> {
  const [word = '', ...rest] = args.trim().split(/\s+/).filter(Boolean)
  const now = await $.clock.now()
  const view = await jobsView($, now)
  const rows = stripRows(view.feed, await scopeOf($, settings), view.clock.at)
  const problem = poller.problem()
  const trouble = problem ? `\nThe jobs could not be read: ${problem}` : ''
  const notice = await read($, noticeAtom)

  switch (word) {
    case '': {
      const strip = await read($, stripAtom)
      if (isStripShown(strip, rows, settings)) {
        await hideStrip($, rows)
        return 'Jobs strip hidden. /aresx shows it again.'
      }
      await showStrip($, null)
      poller.soon()
      return `Jobs strip shown above the prompt.${trouble}`
    }
    case 'jobs':
    case 'job': {
      const name = rest.join(' ')
      if (!name) {
        await showStrip($, null)
        poller.soon()
        return `Jobs strip shown above the prompt.${trouble}`
      }
      const row = findRow(rows, name)
      await showStrip($, row?.key ?? null)
      if (row) {
        await poller.lines()
        return `${row.name} is open in the strip above the prompt.`
      }
      if (!view.feed) return `The jobs have not been read yet; the strip shows them once they are.${trouble}`
      return `No job called ${name} ran in the last 30 minutes here; the strip shows the ones that did.${trouble}`
    }
    case 'usage':
      return usageReport(await poller.usage(), settings, await $.clock.now())
    case 'settings': {
      const short = await standingShortName($, settings, notice)
      const notes = [notice, short.taken, view.source?.problem ?? null].filter((n): n is string => !!n)
      return answerSettings(help, notes)
    }
    case 'help':
      return helpText((await standingShortName($, settings, notice)).name)
    default:
      return `/aresx does not know "${word}".\n${helpText((await standingShortName($, settings, notice)).name)}`
  }
}
