import { api } from "./api"
import { downloadBlob } from "./file-links"

export async function downloadDebugTrace(sessionId: string): Promise<void> {
  const trajectory = await api<object>(`/sessions/${encodeURIComponent(sessionId)}/debug-trace`)
  const blob = new Blob([JSON.stringify(trajectory, null, 2)], { type: "application/json" })
  downloadBlob(blob, `taskonaut-trace-${sessionId}.json`)
}
