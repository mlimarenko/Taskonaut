import { sessionDebugTraceApiSessionsSessionIdDebugTraceGet } from "./generated/api"
import { downloadBlob } from "./file-links"

export async function downloadDebugTrace(sessionId: string): Promise<void> {
  const { data } = await sessionDebugTraceApiSessionsSessionIdDebugTraceGet({
    path: { session_id: sessionId },
  })
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" })
  downloadBlob(blob, `taskonaut-trace-${sessionId}.json`)
}
