// The starting values of the display's $.state values. Each file that reads or writes one declares its own
// `atom(...)` with the literal reference and these values: the plugin scan reads references only in the file
// that uses them.
import type { AccountUsage, Conversation, Feed, Lines, Panel, Source, Strip } from './state'

export const NO_FEED = null as Feed | null
export const NO_SOURCE = null as Source | null
export const NO_USAGE = [] as AccountUsage[]
export const NO_LINES = null as Lines | null
export const NO_CONVERSATION: Conversation = { sessionId: null, cwd: null }
export const NO_NOTICE = null as string | null
export const NO_TOLD = [] as string[]
export const HIDDEN_STRIP: Strip = {
  isShown: false,
  open: null,
  armed: null,
  armedAt: 0,
  dismissed: [],
  sent: 0,
  typing: null,
  refused: null,
  answered: null,
  whole: null,
}
export const NO_PANEL: Panel = { note: null }
