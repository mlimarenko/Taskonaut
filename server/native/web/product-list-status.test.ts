import assert from "node:assert/strict"
import test from "node:test"
import { automationConditionTone, automationRunTone, automationStatusValue, connectionStatus, credentialStatus, personalSlackStatus, settingsAutomationCondition, type ConnectionStatusInput } from "./product-list-status.ts"

const key = (value: string) => value

function connection(overrides: Partial<ConnectionStatusInput> = {}): ConnectionStatusInput {
  return { connected: true, enabled: true, reconnect_required: false, check_status: "healthy", ...overrides }
}

test("a verified healthy connection is the only success state", () => {
  assert.deepEqual(connectionStatus(connection(), key), { tone: "success", label: "connections.statusHealthy" })
})

test("a failed check overrides a connected account instead of claiming health", () => {
  const status = connectionStatus(connection({ check_status: "needs_attention" }), key)
  assert.equal(status.tone, "warning")
  assert.equal(status.label, "connections.needsAttention")
})

test("a connected account without a check result is not reported as healthy", () => {
  for (const check_status of [null, "unknown"]) {
    assert.deepEqual(connectionStatus(connection({ check_status }), key), { tone: "neutral", label: "connections.statusNotChecked" })
  }
})

test("reconnection and disabled states stay distinguishable", () => {
  assert.deepEqual(connectionStatus(connection({ reconnect_required: true }), key), { tone: "warning", label: "connections.statusReconnect" })
  assert.deepEqual(connectionStatus(connection({ connected: false }), key), { tone: "disabled", label: "connections.notConnected" })
  assert.deepEqual(connectionStatus(connection({ enabled: false }), key), { tone: "disabled", label: "connections.paused" })
})

test("a running check reports progress for the same row", () => {
  assert.deepEqual(connectionStatus(connection(), key, true), { tone: "progress", label: "connections.statusChecking" })
})

test("personal Slack uses the same contract", () => {
  assert.deepEqual(personalSlackStatus({ connected: true, health: "healthy" }, key), { tone: "success", label: "connections.statusHealthy" })
  assert.deepEqual(personalSlackStatus({ connected: true, health: "needs_attention" }, key), { tone: "warning", label: "connections.needsAttention" })
  assert.deepEqual(personalSlackStatus({ connected: false, health: "unknown" }, key), { tone: "disabled", label: "connections.notConnected" })
  assert.deepEqual(personalSlackStatus({ connected: true, health: "healthy" }, key, true), { tone: "progress", label: "connections.statusChecking" })
})

test("credential inventory keeps the same tones inside its table", () => {
  const labels = { active: "Active", expired: "Expired", invalid: "Needs updating", revoked: "Revoked" }
  assert.deepEqual(credentialStatus("active", labels), { tone: "success", label: "Active" })
  assert.deepEqual(credentialStatus("expired", labels), { tone: "warning", label: "Expired" })
  assert.deepEqual(credentialStatus("invalid", labels), { tone: "warning", label: "Needs updating" })
  assert.deepEqual(credentialStatus("revoked", labels), { tone: "disabled", label: "Revoked" })
  assert.deepEqual(credentialStatus("unknown", labels), { tone: "neutral", label: "unknown" })
})

test("only a ready automation is healthy", () => {
  assert.deepEqual(automationStatusValue("ready", "ready"), { tone: "success", label: "ready" })
  for (const condition of ["pending", "provisioning", "error", "warning", "disabled", "unknown"] as const) {
    assert.notEqual(automationConditionTone(condition), "success")
  }
})

test("run history keeps a passed run and a failed run distinguishable", () => {
  assert.equal(automationRunTone("completed"), "success")
  assert.equal(automationRunTone("failed"), "danger")
  assert.notEqual(automationRunTone("completed"), automationRunTone("failed"))
  assert.equal(automationRunTone("running"), "progress")
  assert.equal(automationRunTone("blocked"), "warning")
  assert.equal(automationRunTone("paused"), "disabled")
  assert.equal(automationRunTone("something-new"), "neutral")
})

test("settings scheduler states map to distinct conditions", () => {
  assert.equal(settingsAutomationCondition("ready"), "ready")
  assert.equal(settingsAutomationCondition("provisioning"), "provisioning")
  assert.equal(settingsAutomationCondition("pending"), "pending")
  assert.equal(settingsAutomationCondition("admitting"), "pending")
  assert.equal(settingsAutomationCondition("blocked"), "error")
  assert.equal(settingsAutomationCondition("failed"), "error")
  assert.equal(settingsAutomationCondition("denied"), "error")
  assert.equal(settingsAutomationCondition("paused"), "disabled")
  assert.equal(settingsAutomationCondition("deleted"), "disabled")
  assert.equal(settingsAutomationCondition("admitted"), "unknown")
  assert.equal(settingsAutomationCondition("something-new"), "unknown")
})
