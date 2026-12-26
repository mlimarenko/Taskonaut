import { exportAgentGraph, exportAgentGraphBundle, getAgentGraphPublication, type GraphBundleExportRequest, type GraphBundleOutput, type GraphReference } from "./generated/api"
import { downloadBlob } from "./file-links"

export async function readGraphPublication(graph: GraphReference, signal?: AbortSignal) {
  const { data } = await getAgentGraphPublication({ path: { graph_id: graph.id, revision: graph.revision }, signal })
  return data
}

/** Keep authored numeric values intact; JavaScript cannot represent every native JSON integer. */
export async function exportGraphDocument(graph: GraphReference): Promise<Blob> {
  const { response } = await exportAgentGraph({ path: { graph_id: graph.id, revision: graph.revision }, parseAs: "stream" })
  return response.blob()
}

export async function downloadGraphDocument(graph: GraphReference): Promise<void> {
  downloadBlob(await exportGraphDocument(graph), `${graph.id}-${graph.revision}.json`)
}

export async function exportGraphBundleBlob(request: GraphBundleExportRequest, signal?: AbortSignal): Promise<{ blob: Blob; summary: Pick<GraphBundleOutput, "processes" | "skipped"> }> {
  const { response } = await exportAgentGraphBundle({ body: request, parseAs: "stream", signal })
  const blob = await response.blob()
  const parsed = JSON.parse(await blob.text()) as Pick<GraphBundleOutput, "processes" | "skipped">
  return { blob, summary: { processes: parsed.processes ?? [], skipped: parsed.skipped ?? [] } }
}

export function bundleExportFilename(processes: readonly { graph_id: string; revision?: number | null }[]): string {
  if (processes.length === 1) {
    const only = processes[0]
    return `${only.graph_id}-${only.revision != null ? only.revision : "draft"}.json`
  }
  return `taskonaut-processes-${new Date().toISOString().slice(0, 10)}.json`
}

export async function downloadGraphBundle(request: GraphBundleExportRequest, signal?: AbortSignal): Promise<{ exported: number; skipped: number }> {
  const { blob, summary } = await exportGraphBundleBlob(request, signal)
  downloadBlob(blob, bundleExportFilename(summary.processes))
  return { exported: summary.processes.length, skipped: summary.skipped.length }
}
