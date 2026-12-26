/** Semantic status contract shared by every product list. No React, no styles. */
export type ProductStatusTone = "success" | "warning" | "danger" | "disabled" | "neutral" | "progress"

export interface ProductStatusValue {
  tone: ProductStatusTone
  label: string
}

export type ConnectionStatusKey =
  | "connections.statusChecking"
  | "connections.statusReconnect"
  | "connections.notConnected"
  | "connections.paused"
  | "connections.needsAttention"
  | "connections.statusHealthy"
  | "connections.statusNotChecked"

export interface ConnectionStatusInput {
  connected: boolean
  enabled: boolean
  reconnect_required: boolean
  check_status: string | null
}

/**
 * One derived status for a connection. Connectivity, access and the last check
 * never render as separate claims: an unchecked connection is not healthy, and a
 * failed check overrides "connected".
 */
export function connectionStatus(connection: ConnectionStatusInput, translate: (key: ConnectionStatusKey) => string, checking = false): ProductStatusValue {
  if (checking) return { tone: "progress", label: translate("connections.statusChecking") }
  if (connection.reconnect_required) return { tone: "warning", label: translate("connections.statusReconnect") }
  if (!connection.connected) return { tone: "disabled", label: translate("connections.notConnected") }
  if (!connection.enabled) return { tone: "disabled", label: translate("connections.paused") }
  if (connection.check_status === "needs_attention") return { tone: "warning", label: translate("connections.needsAttention") }
  if (connection.check_status === "healthy") return { tone: "success", label: translate("connections.statusHealthy") }
  return { tone: "neutral", label: translate("connections.statusNotChecked") }
}

export interface ConnectionAccountInput {
  connected: boolean
  label?: string | null
  identity?: string | null
}

/**
 * Cleanly deduplicated account metadata segments for a connection subtitle.
 * Avoids leaking raw English placeholders (such as "Not connected") when disconnected
 * and collapses repeated " · " segments across provider, label, and identity.
 */
export function connectionAccountSegments(
  connection: ConnectionAccountInput,
  labels: { provider: string; noAccount: string; noIdentity: string },
): string[] {
  if (!connection.connected) return [labels.noAccount]
  const seen = new Set<string>([labels.provider.trim().toLowerCase()])
  const segments: string[] = []
  const pushText = (raw?: string | null) => {
    for (const part of (raw ?? "").split("·")) {
      const trimmed = part.trim()
      if (!trimmed) continue
      const key = trimmed.toLowerCase()
      if (seen.has(key)) continue
      seen.add(key)
      segments.push(trimmed)
    }
  }
  pushText(connection.label || labels.noAccount)
  pushText(connection.identity || labels.noIdentity)
  return segments
}

/** Credential inventory status, same tone vocabulary as the list contract. */
export function credentialStatus(status: string, labels: Record<string, string>): ProductStatusValue {
  const tone = status === "active" ? "success" : status === "revoked" ? "disabled" : status === "expired" || status === "invalid" ? "warning" : "neutral"
  return { tone, label: labels[status] ?? status }
}

/** Conditions shared by product and settings automations; only ready is healthy. */
export type AutomationCondition = "ready" | "pending" | "provisioning" | "error" | "warning" | "disabled" | "unknown"

export function automationConditionTone(condition: AutomationCondition): ProductStatusTone {
  switch (condition) {
    case "ready": return "success"
    case "pending":
    case "provisioning": return "progress"
    case "error": return "danger"
    case "warning": return "warning"
    case "disabled": return "disabled"
    default: return "neutral"
  }
}

export function automationStatusValue(condition: AutomationCondition, label: string): ProductStatusValue {
  return { tone: automationConditionTone(condition), label }
}

/** Run-outcome tone for the shared run history; unknown states stay neutral. */
export function automationRunTone(status: string): ProductStatusTone {
  switch (status) {
    case "completed":
    case "idle":
    case "included": return "success"
    case "pending":
    case "queued":
    case "running":
    case "starting":
    case "saving":
    case "resumed":
    case "started":
    case "admitted":
    case "accepted":
    case "ready": return "progress"
    case "failed": return "danger"
    case "blocked":
    case "denied":
    case "interrupted":
    case "waiting":
    case "unbound": return "warning"
    case "skipped":
    case "stopped":
    case "cancelled":
    case "paused": return "disabled"
    default: return "neutral"
  }
}

/** Canonical mapping of the settings scheduler state; unknown states stay neutral. */
export function settingsAutomationCondition(state: string): AutomationCondition {
  switch (state) {
    case "ready": return "ready"
    case "provisioning": return "provisioning"
    case "pending":
    case "admitting": return "pending"
    case "blocked":
    case "error":
    case "failed":
    case "denied": return "error"
    case "paused":
    case "deleted":
    case "retired":
    case "disabled": return "disabled"
    default: return "unknown"
  }
}
