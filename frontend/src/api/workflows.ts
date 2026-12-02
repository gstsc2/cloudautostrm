import { http } from '@/api/http'

const SILENT = { headers: { 'X-Silent-Toast': '1' } }

export type WorkflowTriggerType = 'cron' | 'drama_hook' | 'webhook' | 'manual'
export type WorkflowOnFailure = 'stop' | 'continue'

export type WorkflowStepConfig = {
  module: string
  name?: string | null
  enabled: boolean
  config: Record<string, unknown>
}

export type WorkflowModuleMeta = {
  key: string
  label: string
  description: string
  category: string
  config_hints: { key: string; label: string }[]
}

export type WorkflowConflict = {
  code: 'monitor_poll_overlap' | 'post_actions_duplicate' | 'mode_override_plan'
  severity: 'warning' | 'info'
  title: string
  message: string
  suggestion: string
  step_index?: number | null
  affected_tasks: string[]
  overlapping_actions: string[]
}

export type WorkflowItem = {
  id: number
  uid: string
  name: string
  description: string | null
  enabled: boolean
  trigger_type: WorkflowTriggerType
  crontab: string | null
  timezone: string
  hook_task_uids: string[]
  hook_require_new_files: boolean
  on_failure: WorkflowOnFailure
  steps: WorkflowStepConfig[]
  conflicts?: WorkflowConflict[]
  webhook_token: string | null
  running: boolean
  last_run_at: string | null
  last_status: string | null
  created_at: string
  updated_at: string
}

export type WorkflowSavePayload = {
  name: string
  description?: string | null
  enabled: boolean
  trigger_type: WorkflowTriggerType
  crontab?: string | null
  timezone?: string
  hook_task_uids?: string[]
  hook_require_new_files?: boolean
  on_failure: WorkflowOnFailure
  steps: WorkflowStepConfig[]
}

export type WorkflowRunStep = {
  id: number
  seq: number
  module: string
  step_name: string
  status: string
  message: string | null
  detail: unknown
  started_at: string
  finished_at: string | null
  duration_ms: number
}

export type WorkflowRun = {
  id: number
  run_uid: string
  workflow_id: number
  trigger_source: string
  status: string
  summary: string | null
  started_at: string
  finished_at: string | null
  duration_ms: number
}

export type WorkflowRunDetail = WorkflowRun & {
  steps: WorkflowRunStep[]
}

export async function fetchWorkflowModules() {
  const { data } = await http.get<WorkflowModuleMeta[]>('/workflows/modules')
  return data
}

export async function checkWorkflowConflicts(payload: {
  enabled?: boolean
  trigger_type: WorkflowTriggerType
  crontab?: string | null
  steps: WorkflowStepConfig[]
}) {
  const { data } = await http.post<WorkflowConflict[]>('/workflows/check-conflicts', payload, SILENT)
  return data
}

export async function fetchWorkflows() {
  const { data } = await http.get<WorkflowItem[]>('/workflows')
  return data
}

export async function createWorkflow(payload: WorkflowSavePayload) {
  const { data } = await http.post<WorkflowItem>('/workflows', payload, SILENT)
  return data
}

export async function updateWorkflow(id: number, payload: Partial<WorkflowSavePayload>) {
  const { data } = await http.put<WorkflowItem>(`/workflows/${id}`, payload, SILENT)
  return data
}

export async function deleteWorkflow(id: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/workflows/${id}`, SILENT)
  return data
}

export async function cloneWorkflow(id: number) {
  const { data } = await http.post<WorkflowItem>(`/workflows/${id}/clone`, {}, SILENT)
  return data
}

export async function runWorkflowNow(id: number) {
  const { data } = await http.post<WorkflowRunDetail>(`/workflows/${id}/run`, {}, { ...SILENT, timeout: 300000 })
  return data
}

export async function stopWorkflowNow(id: number) {
  const { data } = await http.post<{ ok: boolean; stopped: boolean }>(`/workflows/${id}/stop`, {}, SILENT)
  return data
}

export async function rotateWorkflowWebhookToken(id: number) {
  const { data } = await http.post<{ ok: boolean; uid: string; webhook_token: string; webhook_path: string }>(
    `/workflows/${id}/rotate-token`,
    {},
    SILENT,
  )
  return data
}

export async function fetchWorkflowRuns(workflowId: number, limit = 30) {
  const { data } = await http.get<WorkflowRun[]>(`/workflows/${workflowId}/runs`, { params: { limit } })
  return data
}

export async function fetchWorkflowRunDetail(runId: number) {
  const { data } = await http.get<WorkflowRunDetail>(`/workflows/runs/${runId}`)
  return data
}
