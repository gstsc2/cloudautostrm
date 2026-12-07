import { http } from '@/api/http'
import type {
  EdgeBatchToggleResult,
  EdgeGatewayNode,
  EdgeInvalidateAllPayload,
  EdgeInvalidateAllResult,
  EdgeNodeCreatePayload,
  EdgeNodeCreateResult,
  EdgeNodeDeleteResult,
  EdgeNodeRotateSecretResult,
  EdgeNodeUpdatePayload,
  EdgePairPayload,
  EdgePairResult,
  EdgeWebhookTestResult,
} from '@/types/edgeGateway'

const SILENT = { headers: { 'X-Silent-Toast': '1' } }

function extractNodeList(
  data: EdgeGatewayNode[] | { items?: EdgeGatewayNode[]; nodes?: EdgeGatewayNode[] } | null | undefined,
): EdgeGatewayNode[] {
  if (Array.isArray(data)) return data
  if (data && Array.isArray(data.items)) return data.items
  if (data && Array.isArray(data.nodes)) return data.nodes
  return []
}

export async function fetchEdgeNodes(): Promise<EdgeGatewayNode[]> {
  const { data } = await http.get<EdgeGatewayNode[] | { items?: EdgeGatewayNode[]; nodes?: EdgeGatewayNode[] }>(
    '/dl2/edge/nodes',
    SILENT,
  )
  return extractNodeList(data)
}

export async function fetchEdgeNode(nodeId: string): Promise<EdgeGatewayNode> {
  const { data } = await http.get<EdgeGatewayNode>(`/dl2/edge/nodes/${encodeURIComponent(nodeId)}`, SILENT)
  return data
}

export async function createEdgePairing(payload: EdgePairPayload): Promise<EdgePairResult> {
  const { data } = await http.post<EdgePairResult>('/dl2/edge/pair', payload, SILENT)
  return data
}

export async function createEdgeNode(payload: EdgeNodeCreatePayload): Promise<EdgeNodeCreateResult> {
  const { data } = await http.post<EdgeNodeCreateResult | { node: EdgeGatewayNode; node_secret: string }>(
    '/dl2/edge/nodes',
    payload,
    SILENT,
  )
  if ('node' in data && data.node) {
    return {
      ...data.node,
      node_secret: data.node_secret,
    }
  }
  return data as EdgeNodeCreateResult
}

export async function updateEdgeNode(nodeId: string, payload: EdgeNodeUpdatePayload): Promise<EdgeGatewayNode> {
  const { data } = await http.patch<EdgeGatewayNode>(
    `/dl2/edge/nodes/${encodeURIComponent(nodeId)}`,
    payload,
    SILENT,
  )
  return data
}

export async function rotateEdgeNodeSecret(
  nodeId: string,
  graceSeconds = 0,
): Promise<EdgeNodeRotateSecretResult> {
  const { data } = await http.post<EdgeNodeRotateSecretResult>(
    `/dl2/edge/nodes/${encodeURIComponent(nodeId)}/rotate-secret`,
    { grace_seconds: Math.max(0, Math.min(3600, Math.floor(graceSeconds || 0))) },
    SILENT,
  )
  return data
}

export async function batchToggleEdgeNodes(
  nodeIds: string[],
  enabled: boolean,
): Promise<EdgeBatchToggleResult> {
  const { data } = await http.post<EdgeBatchToggleResult>(
    '/dl2/edge/nodes/batch-toggle',
    { node_ids: nodeIds, enabled },
    SILENT,
  )
  return data
}

export async function deleteEdgeNode(nodeId: string): Promise<EdgeNodeDeleteResult> {
  const { data } = await http.delete<EdgeNodeDeleteResult>(
    `/dl2/edge/nodes/${encodeURIComponent(nodeId)}`,
    SILENT,
  )
  return data
}

export async function testEdgeNodeWebhook(nodeId: string): Promise<EdgeWebhookTestResult> {
  const { data } = await http.post<EdgeWebhookTestResult>(
    `/dl2/edge/nodes/${encodeURIComponent(nodeId)}/test-webhook`,
    {},
    SILENT,
  )
  return data
}

export async function invalidateAllEdgeNodes(
  payload: EdgeInvalidateAllPayload = { clear_all: true },
): Promise<EdgeInvalidateAllResult> {
  const { data } = await http.post<EdgeInvalidateAllResult>(
    '/dl2/edge/invalidate-all',
    payload,
    SILENT,
  )
  return data
}
