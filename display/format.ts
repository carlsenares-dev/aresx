// Numbers and times in the display's words.

/** 42s, 4m 10s, 2h 05m. */
export function clockText(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000))
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, '0')}m`
}

/** 950, 37k, 2.4M. */
export function tokensText(tokens: number): string {
  if (tokens < 1000) return String(tokens)
  if (tokens < 1_000_000) return `${Math.round(tokens / 1000)}k`
  return `${(tokens / 1_000_000).toFixed(1)}M`
}

/** "in 1 h 12 min", "in 2 days 4 h", "now". */
export function untilText(ms: number): string {
  const minutes = Math.round(ms / 60_000)
  if (minutes <= 0) return 'now'
  if (minutes < 60) return `in ${minutes} min`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `in ${hours} h ${minutes % 60} min`
  const days = Math.floor(hours / 24)
  return `in ${days} day${days === 1 ? '' : 's'} ${hours % 24} h`
}

/** "just now", "3 min ago", "2 h ago". */
export function agoText(ms: number): string {
  const minutes = Math.floor(ms / 60_000)
  if (minutes < 1) return 'just now'
  if (minutes < 120) return `${minutes} min ago`
  return `${Math.floor(minutes / 60)} h ago`
}

const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']

/** A reset time on this machine's clock: "21:40" within a day, else "Thu 09:00". */
export function clockAt(ms: number, now: number): string {
  const at = new Date(ms)
  const hhmm = `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`
  return ms - now < 20 * 3_600_000 ? hhmm : `${DAYS[at.getDay()]} ${hhmm}`
}

/** A word wrapped in single quotes for sh, zsh, bash and fish. */
export function shellQuote(word: string): string {
  return /^[A-Za-z0-9_./:=@%+-]+$/.test(word) ? word : `'${word.replace(/'/g, `'\\''`)}'`
}
