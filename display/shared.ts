// Reads several sessions share through $.store: one session reads, the others use what it stored.
import type { EngineInterface } from 'claude-code'

/**
 * What the store keeps for one read: when it was last tried (for how long it is reused), the last value and when the
 * read that made it was launched (`valueAt`: the value is no older), a claim while a session makes the next.
 */
export type Held<T> = { readAt: number; value: T | null; valueAt: number; error: string | null; claimedAt: number }

/** How long a claim stands before another session may read in its place (a read that hung or a session that quit). */
const CLAIM_MS = 45_000

function isHeld<T>(value: unknown): value is Held<T> {
  if (typeof value !== 'object' || value === null) return false
  const held = value as Record<string, unknown>
  return typeof held.readAt === 'number' && typeof held.valueAt === 'number' && typeof held.claimedAt === 'number' && 'value' in held
}

/**
 * The newest read under `key`: the stored one while it is younger than `maxAgeMs` (of the value stored, so the
 * lifetime can follow what it holds) or another session is reading, else a new one, which this session claims,
 * makes and stores. `read` is handed the time it is launched at, taken just before it starts: a value is stamped with
 * that time, so a slow read never makes it look younger than it is. A failed read keeps the last value and its error,
 * so sessions do not all retry at once. Where the store cannot be used, this session reads on its own.
 *
 * The store is a transport only: what it answers can be older than what a session already holds (a write that
 * failed leaves the claimed older value), so the caller decides by `valueAt` whether to take it.
 *
 * The store is shared by every session of the same Claude configuration, whatever else differs between them: the
 * key must name everything that changes what a read gives (the job store, the account).
 */
export async function sharedRead<T>(
  $: EngineInterface,
  key: string,
  maxAgeMs: number | ((last: T | null) => number),
  read: (launchedAt: number) => Promise<{ value: T | null; error: string | null }>,
): Promise<Held<T>> {
  const now = await $.clock.now()
  let stored: { value: unknown; version: number }
  try {
    stored = await $.store.get(key, { isVersioned: true })
  } catch {
    const launchedAt = await $.clock.now()
    const made = await read(launchedAt)
    return { readAt: await $.clock.now(), value: made.value, valueAt: launchedAt, error: made.error, claimedAt: 0 }
  }
  const held = isHeld<T>(stored.value) ? stored.value : null
  const lifetime = typeof maxAgeMs === 'number' ? maxAgeMs : maxAgeMs(held?.value ?? null)
  if (held && now - held.readAt < lifetime && held.readAt <= now) return held
  if (held && held.claimedAt > 0 && now - held.claimedAt < CLAIM_MS && held.claimedAt <= now) return held
  const last: Held<T> = held ?? { readAt: 0, value: null, valueAt: 0, error: null, claimedAt: 0 }
  try {
    const claim = await $.store.set(key, { ...last, claimedAt: now }, { ifVersion: stored.version })
    if (!claim.isSet) {
      const other = await $.store.get(key)
      return isHeld<T>(other) ? other : last
    }
  } catch {
    // The store refused the claim: read anyway, as a session alone would.
  }
  const launchedAt = await $.clock.now()
  const made = await read(launchedAt)
  const result: Held<T> = {
    readAt: await $.clock.now(),
    value: made.value ?? last.value,
    valueAt: made.value !== null ? launchedAt : last.valueAt,
    error: made.error,
    claimedAt: 0,
  }
  try {
    await $.store.set(key, result)
  } catch {
    // Not shared this time; this session still has it.
  }
  return result
}
