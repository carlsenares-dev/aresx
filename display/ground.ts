// Inputs to readSettings. A batch gets its own copy, and a reload replaces the module's inputs.
import type { ConfigValue, EngineInterface, PluginOptions } from 'claude-code'
import type { Account, Homes } from './settings'
import type { Panel } from './state'
import { findAccounts } from './accounts'
import { readSettings } from './settings'

export type Ground = { options: PluginOptions; homes: Homes; found: Account[] }

export let generation = 0
let current: { options: PluginOptions; homes?: Homes; found?: Account[] } = { options: {} }

export function load(options: PluginOptions): void {
  generation++
  current = { options }
}

export function confirm(key: string, value: ConfigValue): void {
  current.options = { ...current.options, [key]: value }
}

export async function homesOf($: EngineInterface): Promise<Homes> {
  while (!current.homes) {
    const start = current
    const [home, codexHome, termProgram] = await Promise.all([$.env.get('HOME'), $.env.get('CODEX_HOME'), $.env.get('TERM_PROGRAM')])
    if (start === current && !start.homes) start.homes = { home: home ?? null, codexHome: codexHome ?? null, termProgram: termProgram ?? null }
  }
  return current.homes
}

const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null)

/**
 * The menu's confirmed values that still apply: one whose key the options hold at the saved value or a value it
 * replaced in this opening (a reload that lags). Options holding another value were changed elsewhere and win. An
 * entry an older version wrote, with no values it replaced, is kept.
 */
export function keptSaved(options: PluginOptions, panel?: Panel): Panel['saved'] {
  if (!panel?.saved) return undefined
  const kept: NonNullable<Panel['saved']> = {}
  for (const [key, value] of Object.entries(panel.saved)) {
    const was = panel.was?.[key]
    if (!was || same(options[key], value) || was.some(earlier => same(options[key], earlier))) kept[key] = value
  }
  return kept
}

/** Discard discovery from a previous load. A concurrent Look again takes precedence over initial discovery. */
export async function groundOf($: EngineInterface, panel?: Panel): Promise<Ground> {
  while (!current.homes || !current.found) {
    const start = current
    const homes = await homesOf($)
    if (start !== current || start.found) continue
    const found = await findAccounts($, homes)
    if (start === current && !start.found) start.found = found
  }
  const saving = panel?.saving ? { [panel.saving.key]: panel.saving.value } : {}
  return { homes: current.homes, found: current.found, options: { ...current.options, ...keptSaved(current.options, panel), ...saving } }
}

export function derive({ options, homes, found }: Ground) {
  return readSettings(options, homes, found)
}

/** The options as the reloaded module has them, without the menu's overlay. */
export const givenOptions = (): PluginOptions => current.options

export async function settingsOf($: EngineInterface) {
  return derive(await groundOf($))
}

export async function relook($: EngineInterface, ground: Ground): Promise<void> {
  ground.found = await findAccounts($, ground.homes)
  if (current.homes === ground.homes) current.found = ground.found
}
