// Where the jobs are read from, worked out again for every read, and what of them may be shown: one source for the
// shared read's key, every script's job store and the feed drawn.
import { atom, read } from 'claude-code'
import type { EngineInterface } from 'claude-code'
import type { Feed, Source } from './state'
import { NO_FEED, NO_SOURCE } from './atoms'
import { isAhead, jobsClock } from './feed'
import type { JobsClock } from './feed'
import { expandHome } from './settings'

const feedAtom = atom({ plugin: 'aresx', key: 'feed' } as const, NO_FEED)
const nowAtom = atom({ plugin: 'aresx', key: 'now' } as const, 0)
const sourceAtom = atom({ plugin: 'aresx', key: 'source' } as const, NO_SOURCE)

/**
 * The time a drawing is drawn at: the clock's, as it draws. Reading the drawing clock (`now`, moved by a timer every
 * second or every 15 seconds) only subscribes the drawing to those moves, so the time shown moves on its own. The
 * held time is never drawn at: a read that landed since it last moved is stamped later than it, and drawn at it that
 * read would count as one from before a clock set back (docs/freshness.md, rule 5): the row flashed "jobs not read
 * yet" in the warning color for the moment until the timer moved it.
 */
export async function drawingTime($: EngineInterface): Promise<number> {
  await read($, nowAtom)
  return $.clock.now()
}

/**
 * The shape of a feed, in its source and so in the shared read's key: a session of another version of the plugin
 * (an installed one beside a development copy) keeps its reads apart. Raise it whenever Feed or Row changes.
 */
export const FEED_SHAPE = 3

/** What the environment and the session say about where the job store is. */
export type StoreEnv = { home: string | null; jobsDir: string | null; stateHome: string | null }

/**
 * The job store's folder as the scripts' `store.root()` picks it (ARESX_JOBS_DIR, else
 * `<XDG_STATE_HOME or ~/.local/state>/aresx-jobs`, `~` expanded), or why the display does not use it: a relative
 * folder, which each command would take from the folder it runs in, so a read and an action could reach different
 * stores. `store` is null with no `problem` when it can't be told (no home folder): the scripts then pick it.
 */
export type StoreFolder = { store: string | null; problem: string | null }

export function jobsFolder(env: StoreEnv): StoreFolder {
  const base = env.stateHome || (env.home ? `${env.home}/.local/state` : null)
  const given = env.jobsDir || (base ? `${base}/aresx-jobs` : null)
  if (!given) return { store: null, problem: null }
  const path = expandHome(given, env.home)
  // `~user/...` is left to the scripts, which expand it as the shell does.
  if (!path.startsWith('/') && !path.startsWith('~')) {
    const [name, value] = env.jobsDir ? ['ARESX_JOBS_DIR', env.jobsDir] : env.stateHome ? ['XDG_STATE_HOME', env.stateHome] : ['HOME', env.home]
    return {
      store: null,
      problem:
        `${name} is a relative folder ("${value}"), which each command takes from the folder it runs in, so the jobs ` +
        `display reads no jobs from it. Set it to a full path (starting with / or ~) and start Claude Code again.`,
    }
  }
  return { store: path.replace(/\/+/g, '/').replace(/(.)\/$/, '$1'), problem: null }
}

/** The job store the scripts would use now, from the environment as it is now. */
export async function storeFolder($: EngineInterface): Promise<StoreFolder> {
  const [home, jobsDir, stateHome] = await Promise.all([$.env.get('HOME'), $.env.get('ARESX_JOBS_DIR'), $.env.get('XDG_STATE_HOME')])
  return jobsFolder({ home: home ?? null, jobsDir: jobsDir ?? null, stateHome: stateHome ?? null })
}

export const sourceId = (folder: StoreFolder) => `${FEED_SHAPE}:${folder.problem ? '(not used)' : (folder.store ?? '(unknown)')}`

/**
 * What the drawings show of the jobs: the feed only while it is of the source read now, that source (whose store
 * every action on a shown row uses), and the time they are shown at. A source the display does not use (its
 * `problem`) has no feed and no age: nothing of it shows but the problem, in the strip.
 */
export type JobsView = { feed: Feed | null; source: Source | null; clock: JobsClock }

export async function jobsView($: EngineInterface, now: number): Promise<JobsView> {
  const held = await read($, feedAtom)
  const source = await read($, sourceAtom)
  if (source?.problem) return { feed: null, source, clock: { at: now, staleFor: null, isRead: false } }
  // A read launched at a time ahead of now is of unknown age, never current: it is not drawn, and the next read
  // replaces it.
  const feed = held && source && held.source === source.id && !isAhead(held.readAt, now) ? held : null
  return { feed, source, clock: jobsClock(feed, now, source?.since ?? null) }
}
