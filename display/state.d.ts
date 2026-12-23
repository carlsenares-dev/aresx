// The jobs display's values in $.state and the shapes they hold. Self-contained: the hooks import from here.

/** How a job or review stands, as the display tells it. */
export type Outcome = 'running' | 'done' | 'failed' | 'stopped'

/** What runs: a Codex or Claude job, or a review (several agents of both families). */
export type Family = 'codex' | 'claude' | 'review'

/** How to open a finished job's own conversation: the command, its folder and its environment. */
export type Resume = { argv: string[]; cwd: string; env: Record<string, string> }

/**
 * The question a job waits for an answer to: the oldest open one of its current run. `text` is the agent's own, made
 * safe to draw (`questionText`); `count` says how many are open, this one included.
 */
export type Question = { number: number; text: string; askedMs: number; expiresMs: number; count: number }

/** One job or review, as `overview` reported it, in the display's terms. */
export type Row = {
  /** `job:<label>` or `review:<id>`: unique, and what the strip opens by. */
  key: string
  kind: 'job' | 'review'
  family: Family
  /** The job's label, or the reviewed repository's name. */
  name: string
  outcome: Outcome
  /** The word for the row's state: running, finishing; done, failed, stopped, partial. */
  word: string
  /**
   * Whether Send and Stop are offered: only while the run can still take them (a job starting or running, a review
   * running). A job "finishing" has sealed its outcome and only closes its agent: it runs, but takes neither.
   */
  canAct: boolean
  /** The question a running job waits with; null when it waits for no answer, and for a review. */
  asks: Question | null
  model: string | null
  /** The run the row shows (a job's run key, a review's id): what Send and Stop act on, and only while it runs. */
  run: string | null
  /** When the current run started: a continued job's earlier runs are not what runs now. */
  startedMs: number
  endedMs: number | null
  /** Input and output tokens of a job's current run; null for a review. */
  tokens: number | null
  /** A review's stage in short ("checking 3/6") and in full ("finders 2/2 · checking 3/6"). */
  stage: string | null
  stageLong: string | null
  error: string | null
  report: string | null
  resume: Resume | null
  /** A review's last log lines (a job's come from its log when opened). */
  recent: string[]
  /** Who started it, for the "this session" filter, and where it works, for "this folder". */
  session: string | null
  folder: string | null
}

/** The last read of every job and review, shared by the sessions that show them. */
export type Feed = {
  /** The source it was read from (`Source.id`): a feed of another source is never shown or acted on. */
  source: string
  /** When the read was launched: what it shows can't be older, however long the read took. */
  readAt: number
  rows: Row[]
  /** True when something runs anywhere (not only what this session shows): read more often then. */
  isActive: boolean
  errors: string[]
}

/** One limit window of a Codex account. */
export type Window = { usedPercent: number; resetsAt: number | null }

/** One reading of a Codex account's limits. */
export type Limits = {
  fiveHour: Window | null
  week: Window | null
  /** `app-server` (read now), `session` (the newest session file's), `unavailable`. */
  source: string
  /** How old the figures were when read, in seconds (a session file's can be hours). */
  ageSeconds: number
  error: string | null
}

/** A Codex account's latest reading, as the display holds it. */
export type AccountUsage = {
  name: string
  /** The account's Codex home: a reading is the account's only while name and home are the ones set now. */
  home: string | null
  limits: Limits | null
  /** When the read that gave `limits` was launched (ms); null before the first read with figures. */
  readAt: number | null
  /** Why the last read failed, when it did. */
  error: string | null
}

/** The strip above the prompt: shown or not, the open row, a Stop waiting for its second press. */
export type Strip = {
  isShown: boolean
  open: string | null
  /** The run a first press of Stop armed (`armedKey`): a second press stops only that run. */
  armed: string | null
  armedAt: number
  /** Running rows that were up when the person pressed Hide ("while jobs run" shows again for a new one). */
  dismissed: string[]
  /** Counts sends, so the message field starts empty again after each. */
  sent: number
  /**
   * The question (`questionKey`) whose answer field has the keys. The field stays while it has them, also once its
   * question no longer waits: the engine would hand them to the next field, and half an answer would go to the job as
   * a message.
   */
  typing: string | null
  /** The last answer that could not be sent: Enter empties a field, so the next one starts with its text. */
  refused: { question: string; text: string; tries: number } | null
  /** The question (`questionKey`) this session answered last: it is shown as answered until a read says so too. */
  answered: string | null
  /** The question (`questionKey`) shown in full; any other is shortened. */
  whole: string | null
}

/**
 * The open job's last output lines, and the source, row and run they were read for; `readAt` is when the read was
 * launched, so only a read launched after the run ended counts as its last.
 */
export type Lines = { source: string; key: string; run: string | null; lines: string[]; readAt: number }

/**
 * Where the jobs are read from now: `id` is "<feed shape>:<job store>", the one value the shared read's key, every
 * script's job store and the feed shown all come from. `since`: when this session first read from it, so that jobs
 * never read have an age too. `problem`: why the environment's job store is not used (a relative folder); nothing
 * is then read or acted on.
 */
export type Source = { id: string; store: string | null; since: number; problem: string | null }

/** Restore the cursor and per-instance acknowledgements after a reload. Old sessions can have just a note. */
export type Panel = {
  note: string | null
  /** ConfigValue, spelled out because the state contract cannot import types. */
  saved?: Record<string, boolean | string | number | readonly string[]>
  /**
   * The value a save in flight asks for, drawn as the row's value until the writer answers: the Client may remount
   * with the props it last had while the save reloads the plugin, and those props must already hold it.
   */
  /**
   * For each key in `saved`, the values the options held for it in this opening before its latest save (null:
   * unset). Options holding anything else were changed elsewhere, and the overlay gives way to them.
   */
  was?: Record<string, (boolean | string | number | readonly string[] | null)[]>
  saving?: { key: string; value: boolean | string | number | readonly string[] }
  /**
   * A rename or "Add a folder…" question asked inside the menu's window: it is drawn instead of the menu until
   * it is answered, Back goes back to the menu, or the menu closes. `id`: this question's, carried by its answer
   * and its Back press; `row`, `home`, `name`: the account's row, folder and name as asked; `folders`: the
   * unlisted homes found, to pick.
   */
  question?:
    | { kind: 'rename'; id: string; row: string; home: string | null; name: string }
    | { kind: 'add'; id: string; folders: { label: string; home: string }[] }
  cursor?: string
  opened?: string
  receipts?: { instance: string; seq: number }[]
  failed?: boolean
}

/** The conversation the session holds now, for the job filters: its id (a /clear or /resume changes it) and its folder. */
export type Conversation = { sessionId: string | null; cwd: string | null }

declare module 'claude-code' {
  interface PluginState {
    aresx: {
      feed: Feed | null
      source: Source | null
      now: number
      usage: AccountUsage[]
      strip: Strip
      lines: Lines | null
      conversation: Conversation
      notice: string | null
      /** The notes already shown as a toast in this session, so each is shown once. */
      told: string[]
      panel: Panel
    }
  }
}
