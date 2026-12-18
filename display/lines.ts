// A job's last output lines, from `codex-job logs LABEL --tail N --json` (one event per line).

const LONGEST = 200

const cut = (line: string) => (line.length > LONGEST ? `${line.slice(0, LONGEST - 1)}…` : line)
const base = (path: string) => path.split('/').filter(Boolean).pop() ?? path

/** The lines one event adds: what the agent wrote, the commands it ran, the files it changed, errors, turn ends. */
function eventLines(event: Record<string, unknown>): string[] {
  switch (event.type) {
    case 'agent':
    case 'own_turn':
      return typeof event.text === 'string'
        ? event.text.split('\n').map(l => l.trim()).filter(Boolean)
        : []
    case 'command': {
      if (typeof event.command !== 'string') return []
      const failed = event.failed === true || (typeof event.exit_code === 'number' && event.exit_code !== 0)
      return [`$ ${event.command.replace(/\s+/g, ' ')}${failed ? ' (failed)' : ''}`]
    }
    case 'files':
      return Array.isArray(event.paths)
        ? [`changed ${event.paths.filter((p): p is string => typeof p === 'string').map(base).join(', ')}`]
        : []
    case 'error':
      return typeof event.error === 'string' ? [`error: ${event.error}`] : []
    case 'turn_ended':
      return typeof event.outcome === 'string' ? [`turn ${String(event.turn ?? '')} ${event.outcome}`.replace('  ', ' ')] : []
    default:
      return []
  }
}

/** The last `count` lines the log's events add up to. */
export function outputLines(stdout: string, count: number): string[] {
  const lines: string[] = []
  for (const raw of stdout.split('\n')) {
    if (!raw.trim()) continue
    try {
      const event: unknown = JSON.parse(raw)
      if (typeof event === 'object' && event !== null) lines.push(...eventLines(event as Record<string, unknown>))
    } catch {
      continue
    }
  }
  return lines.slice(-count).map(cut)
}
