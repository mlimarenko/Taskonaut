import { exportAgentGraph, getAgentGraphPublication, type GraphReference } from "./generated/api"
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
