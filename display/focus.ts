// Keeps a field of the strip usable while the strip changes around it.
//
// Claude Code 2.1.354 finds the field that takes the typed characters by its place among the drawn buttons and fields.
// When that place changes while someone types (a row above came or went, a question ended), the field still shows as
// focused and Enter still submits it, but typing does nothing until the focus moves. So it is moved away and back.
import type { EngineInterface, RenderElement, RenderNode } from 'claude-code'

/** After a drawing that moved the field, time for it to be on the screen. */
const SETTLE_MS = 50

type Stop = { key: string; isField: boolean }
/** Per drawn strip (its `requestId`): the stops of its focus ring as last drawn, and the one that has the focus. */
const strips = new Map<string, { focused: string | null; stops: Stop[] }>()

function stopsOf(node: RenderNode): Stop[] {
  if (typeof node === 'string') return []
  if (node.type === 'Button' || node.type === 'Input') return [{ key: node.props.key, isField: node.type === 'Input' }]
  return 'children' in node ? (node.children ?? []).flatMap(stopsOf) : []
}

/** The person moved the focus of the strip `id` to the element `key`, or off its elements. */
export function noteFocused(id: string, key: string | undefined): void {
  strips.set(id, { stops: strips.get(id)?.stops ?? [], focused: key ?? null })
}

/** Notes what the strip `id` draws now (null: nothing), and gives the field being typed in its keys back if it moved. */
export function keepField($: EngineInterface, id: string, tree: RenderElement | null): void {
  const was = strips.get(id)
  const stops = tree ? stopsOf(tree) : []
  if (!was || stops.length === 0) {
    strips.set(id, { stops, focused: null })
    return
  }
  const before = was.stops.findIndex(s => s.key === was.focused)
  const place = stops.findIndex(s => s.key === was.focused)
  // The focus of an element that went goes to the one in its place.
  const focused = place >= 0 ? was.focused : before >= 0 ? stops[before]?.key ?? null : null
  strips.set(id, { stops, focused })
  if (focused === null || before < 0 || place < 0 || place === before || !stops[place]!.isField) return
  const via = stops.slice(0, place).reverse().find(s => !s.isField)
  if (!via) return
  $.clock.after(SETTLE_MS, () => {
    if (strips.get(id)?.focused === focused) void refocus($, id, via.key, focused).catch(() => undefined)
  })
}

async function refocus($: EngineInterface, id: string, via: string, field: string): Promise<void> {
  // Refused where the strip does not have the keys: then nothing was being typed.
  const moved = await $.ui.focus({ requestId: id, key: via })
  // The person may have moved on meanwhile: their move stands.
  if (moved.deny === undefined && strips.get(id)?.focused === field) await $.ui.focus({ requestId: id, key: field })
}
