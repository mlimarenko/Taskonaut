import { exportAgentGraph, type GraphReference } from "./generated/api"

/** Keep authored numeric values intact; JavaScript cannot represent every native JSON integer. */
export async function exportGraphDocument(graph: GraphReference): Promise<Blob> {
  const { response } = await exportAgentGraph({ path: { graph_id: graph.id, revision: graph.revision }, parseAs: "stream" })
  return response.blob()
}
