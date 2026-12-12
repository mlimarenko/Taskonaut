import assert from "node:assert/strict"
import test from "node:test"
import { appendActionWindow } from "./action-window"
import type { WorkActionDetail } from "./generated/api"
import { InterfaceError } from "./i18n"

const start: WorkActionDetail = {
  id: "read", name: "read_file", status: "completed", created_at: "2026-01-01T00:00:00Z", finished_at: null,
  source_step_ordinal: null, source_turn_id: null,
  restricted: false, revision: "a", content_scope: "retained_tool_payload", source_completeness: "unknown", source_capture: null,
  input: '{"x":', input_window: { state: "partial", offset: 0, next_offset: 5, total_chars: 10 }, input_truncated: true,
  output: "A", output_window: { state: "partial", offset: 0, next_offset: 1, total_chars: 3 }, output_truncated: true,
}

test("alternating reads keep exact JSON, count code points and finish only the requested side", () => {
  const second = appendActionWindow(start, {
    ...start, input: ' "🍏', input_window: { ...start.input_window, offset: 5, next_offset: 8 },
  }, "input")
  assert.equal(second.input_window.next_offset, 8)
  const output = appendActionWindow(second, {
    ...start, output: "🌍Б", output_window: { ...start.output_window, offset: 1, next_offset: null },
  }, "output")
  assert.equal(output.input, '{"x": "🍏')
  assert.equal(output.input_truncated, true)
  assert.equal(output.output, "A🌍Б")
  assert.equal(output.output_truncated, false)
  const done = appendActionWindow(output, {
    ...start, input: '"}', input_window: { ...start.input_window, offset: 8, next_offset: null },
  }, "input")
  assert.equal(done.input, '{"x": "🍏"}')
  assert.deepEqual(done.input_window, { offset: 0, state: "complete", next_offset: null, total_chars: 10 })
  assert.equal(done.output, output.output)
  assert.equal(done.source_completeness, "unknown")
})

test("a continuation must belong to this action and start exactly where the last read ended", () => {
  const last = { ...start, output: "BC", output_window: { ...start.output_window, offset: 1, next_offset: null } }
  for (const mismatch of [
    { id: "another" }, { revision: "b" }, { restricted: true }, { output: "B" }, { output: null },
    { output_window: { ...last.output_window, offset: 0 } },
    { output_window: { ...last.output_window, total_chars: 4 } },
  ]) {
    assert.throws(() => appendActionWindow(start, { ...last, ...mismatch }, "output"), InterfaceError)
  }
  const done = appendActionWindow(start, last, "output")
  assert.throws(() => appendActionWindow(done, last, "output"), InterfaceError)
})
