import assert from "node:assert/strict"
import test from "node:test"
import { canvasLocalPoint } from "./agent-graph-connection.ts"

test("link preview maps client points through the overview scale", () => {
  // Normal 1:1 canvas: the client offset equals the local drawing offset.
  const plain = { left: 100, top: 50, width: 800 }
  assert.deepEqual(canvasLocalPoint({ x: 300, y: 150 }, plain, 800), { x: 200, y: 100 })
  // Overview at half scale: the rendered rect is half the layout width, so the
  // same local point lands at half the client offset from the canvas origin.
  assert.deepEqual(canvasLocalPoint({ x: 200, y: 125 }, { left: 100, top: 50, width: 400 }, 800), { x: 200, y: 150 })
  // A degenerate layout width falls back to unscaled coordinates.
  assert.deepEqual(canvasLocalPoint({ x: 300, y: 150 }, plain, 0), { x: 200, y: 100 })
})