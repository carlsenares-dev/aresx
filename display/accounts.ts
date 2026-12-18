// Codex accounts found in the home folder: each `.codex` or `.codex-<name>` folder that holds a Codex sign-in
// (auth.json), CODEX_HOME when it names another, and the default Codex home whenever it is there. Found accounts
// are offered in the settings menu, which ticks, renames and adds to them, and saves the list.
import type { EngineInterface } from 'claude-code'
import type { Account, Homes } from './settings'
import { NAME_LIMIT, defaultCodexHome } from './settings'

/** The name a Codex home is shown under: `.codex` is "main", `.codex-work` is "work", any other its folder's name. */
export function accountName(folder: string, home: string | null): string {
  const base = folder.replace(/\/+$/, '').split('/').pop() ?? folder
  if (home && folder === `${home}/.codex`) return 'main'
  const name = base.startsWith('.codex-') ? base.slice('.codex-'.length) : base.replace(/^\./, '')
  return (name || 'codex').slice(0, NAME_LIMIT)
}

/** The same name made unique among `taken`: "work", then "work-2". */
export function uniqueAccountName(name: string, taken: Set<string>): string {
  if (!taken.has(name)) return name
  for (let n = 2; ; n += 1) {
    const suffix = `-${n}`
    const candidate = `${name.slice(0, NAME_LIMIT - suffix.length)}${suffix}`
    if (!taken.has(candidate)) return candidate
  }
}

/** Whether a folder holds a Codex sign-in. */
function signedIn($: EngineInterface, folder: string): Promise<boolean> {
  return $.fs.exists(`${folder}/auth.json`).catch(() => false)
}

/**
 * Whether a folder counts as a Codex account: one that holds a sign-in, or the default Codex home whenever it is
 * there (it was always read, and Codex may keep its sign-in in the system keyring instead of auth.json).
 */
async function counts($: EngineInterface, folder: string, defaultHome: string | null): Promise<boolean> {
  if (await signedIn($, folder)) return true
  return folder === defaultHome && (await $.fs.exists(folder).catch(() => false))
}

/**
 * The Codex homes in the home folder, `.codex` first, then by name; then CODEX_HOME when it is a full path not
 * among them. Nothing (never an error) where the home folder can't be listed.
 */
export async function findAccounts($: EngineInterface, homes: Homes): Promise<Account[]> {
  const home = homes.home
  const defaultHome = defaultCodexHome(homes)
  const folders: string[] = []
  if (home) {
    const entries = await $.fs.list(home).catch(() => [])
    const names = entries
      .filter(e => (e.name === '.codex' || e.name.startsWith('.codex-')) && (e.kind === 'dir' || e.isLink))
      .map(e => e.name)
      .sort((a, b) => (a === '.codex' ? -1 : b === '.codex' ? 1 : a.localeCompare(b)))
    for (const name of names) {
      const folder = `${home}/${name}`
      if (await counts($, folder, defaultHome)) folders.push(folder)
    }
  }
  if (defaultHome?.startsWith('/') && !folders.includes(defaultHome) && (await counts($, defaultHome, defaultHome))) folders.push(defaultHome)
  const taken = new Set<string>()
  return folders.map(folder => {
    const name = uniqueAccountName(accountName(folder, home), taken)
    taken.add(name)
    return { name, home: folder }
  })
}

/**
 * What the menu lists: the accounts read now (ticked), then the ones found that are not among them (unticked), each
 * by its folder once.
 */
export function panelAccounts(shown: Account[], found: Account[]): { account: Account; isTicked: boolean }[] {
  const rows = shown.map(account => ({ account, isTicked: true }))
  for (const account of found) {
    if (!shown.some(a => a.home === account.home)) rows.push({ account, isTicked: false })
  }
  return rows
}
