// docs/freshness.md on the Claude side, case "clock set back": a held time ahead of now gives way and is never fresh.
import { expect, test } from 'claude-code/testing'
import type { AccountUsage, Feed } from '../../display/state'
import { jobsClock, takes } from '../../display/feed'
import { readSettings } from '../../display/settings'
import { usageReport, usageSegments } from '../../display/usage'

const NOW = Date.parse('2026-12-16T12:00:00Z')
const TEN_MINUTES = 10 * 60_000
const feed = (readAt: number, source = 'store'): Feed => ({ source, readAt, rows: [], isActive: false, errors: [] })

test('clock set back: a jobs read from before it gives way to any new read', async () => {
  const before = feed(NOW + TEN_MINUTES)
  expect(takes(before, feed(NOW), 'store', NOW)).toBe(true)
  expect(takes(feed(NOW), feed(NOW - 1_000), 'store', NOW)).toBe(false) // an older read never replaces a newer one
  expect(takes(feed(NOW + 2_000), feed(NOW), 'store', NOW)).toBe(false) // a few seconds ahead: clocks differ a little
  expect(takes(before, feed(NOW, 'other'), 'store', NOW)).toBe(false)
  expect(jobsClock(feed(NOW - 60_000), NOW, NOW - 120_000).staleFor).toBe(60_000)
})

test('clock set back: a usage reading from before it shows ? and an unknown age', async () => {
  const settings = readSettings({}, { home: '/home/test', codexHome: null })
  const reading = (readAt: number): AccountUsage[] => [
    {
      name: settings.accounts[0]!.name,
      home: settings.accounts[0]!.home,
      limits: { week: { usedPercent: 39, resetsAt: null }, fiveHour: null, source: 'app-server', ageSeconds: 0, error: null },
      readAt,
      error: null,
    },
  ]
  const text = (held: AccountUsage[]) => usageSegments(held, settings, NOW).map(s => s.text).join('')
  expect(text(reading(NOW - 60_000))).toBe('Codex week: 39%')
  expect(text(reading(NOW + TEN_MINUTES))).toBe('Codex week: ?')
  expect(usageReport(reading(NOW + TEN_MINUTES), settings, NOW)).toContain('read at an unknown time')
})
