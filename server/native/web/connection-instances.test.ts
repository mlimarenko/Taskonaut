import assert from "node:assert/strict"
import test from "node:test"
import { connectionProviderLabel } from "./connection-instances.ts"

test("provider labels are presentation only and keep unknown values", () => {
  assert.equal(connectionProviderLabel("gitlab"), "GitLab")
  assert.equal(connectionProviderLabel("planfix"), "Planfix")
  assert.equal(connectionProviderLabel("piping"), "Piping")
  assert.equal(connectionProviderLabel("victoriametrics"), "VictoriaMetrics")
  assert.equal(connectionProviderLabel("custom"), "custom")
})
