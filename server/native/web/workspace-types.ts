export type ActionSelection = {
  sessionId: string
  turnId: string
  toolId: string
  agentId?: string
  name: string
}

/** Recorded origin context for a file opened in OutputPanel (TSK-946). */
export type OutputOrigin =
  | { kind: "step-created"; turnId: string; ordinal: number; stepLabel: string }
  | { kind: "step-opened"; turnId: string; ordinal: number; stepLabel: string }
  | { kind: "user-attachment" }
  | { kind: "unknown" }

/** A file reference is authorized by its session preview endpoint. Arbitrary URLs are never fetched by the server. */
export type OutputResource = {
  kind: "artifact" | "upload" | "link"
  id?: string
  name: string
  url: string
  media_type?: string
  size?: number
  origin?: OutputOrigin
}

export type WorkspaceTab = {
  id: string
  title: string
} & (
  | { kind: "action"; action: ActionSelection }
  | { kind: "pull-request"; url: string }
  | { kind: "subagent"; sessionId: string; runId: string; name: string; status: string; avatar: number }
  | { kind: "output"; resource: OutputResource; sessionId?: string }
  | { kind: "computer" | "activity" | "plan" | "files" | "goal" }
  | { kind: "side-chat"; sessionId?: string }
)
