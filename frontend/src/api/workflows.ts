import { http } from '@/api/http'

export type TriggerType = 'manual' | 'cron' | 'event'

export type WorkflowEventType =
  | 'tg_capture'
  | 'ingest_done'
  | 'risk_freeze'
  | 'pt_download_done'
  | 'replica_space_high'
  | 'deadlink_confirmed'
  | 'offline_done'
  | 'playback_error_spike'

export interface WorkflowTrigger {
  trigger_type: TriggerType
  trigger_config: {
    cron?: string
    timezone?: string
    event_type?: WorkflowEventType
    cooldown_sec?: number
  }
}

export type StepType =
  | 'drama_run_task'
  | 'pt_search_push'
  | 'pt_safe_retire'
  | 'organize_run_task'
  | 'strm_generate'
  | 'mediainfo_sync'
  | 'metadata_poster_complete'
  | 'media_library_refresh'
  | 'cas_replica_slim'
  | 'sub_cache_slim'
  | 'replica_seed_batch'
  | 'cross_drive_sync_migrate'
  | 'library_health_scan'
  | 'deadlink_review_clean'
  | 'drive_cache_refresh'
  | 'system_check_or_backup'
  | 'condition_gate'
  | 'notify_dispatch'

export type GateMetric =
  | 'new_files'
  | 'issues_count'
  | 'missing_mediainfo'
  | 'strm_written'
  | 'seeded_replicas'
  | 'freed_space_mb'
  | 'deadlinks_found'
  | 'pt_pushed_count'
  | 'pt_retired_count'

export type GateOperator = '>' | '>=' | '==' | '!=' | '<' | '<='

export type NotifyEventCategory =
  | 'subscription'
  | 'transfer'
  | 'organize'
  | 'strm_sync'
  | 'health'
  | 'risk_alert'
  | 'system'

export interface StepConfig {
  task_id?: number | null
  source_id?: number | null
  source_filter?: 'local' | 'offline' | 'all_enabled' | null
  skip_post_process?: boolean
  skip_post_actions?: boolean
  mode?: 'incremental' | 'rebuild_0api' | 'missing_drama' | 'rss_poll'
  keyword?: string
  max_push?: number
  preview_only?: boolean
  delete_files_if_hardlinked?: boolean
  account_ids?: number[] | null
  refresh_first?: boolean
  root?: string
  probe_missing?: boolean
  max_probe?: number
  rescan_health?: boolean
  dir_prefix?: string
  refresh_index_first?: boolean
  download_posters?: boolean
  download_episode_thumbs?: boolean
  notify_emby?: boolean
  send_notify?: boolean
  target_id?: number | null
  paths?: string[] | null
  limit?: number
  cold_days?: number
  max_space_gb?: number
  sync_task_id?: number | null
  force_refresh?: boolean
  clean_mode?: 'review_only' | 'clean_owned'
  target_path?: string
  recursive?: boolean
  operation?: 'safe_backup' | 'selfcheck' | 'both'
  title?: string
  content?: string
  channels?: string[] | null
  event_category?: NotifyEventCategory
  metric?: GateMetric
  op?: GateOperator
  threshold?: number
}

export interface WorkflowStep {
  id: string
  type: StepType
  name: string
  enabled: boolean
  on_error: 'abort' | 'continue'
  config: StepConfig
}

export interface WorkflowInput extends WorkflowTrigger {
  name: string
  description?: string | null
  enabled: boolean
  steps: WorkflowStep[]
}

export type RunStatus = 'running' | 'success' | 'partial' | 'failed' | 'cancelled'
export type StepStatus = RunStatus | 'skipped'

export interface WorkflowDefinition extends WorkflowInput {
  id: number
  preset_key?: string | null
  last_run_status?: RunStatus | null
  last_run_at?: string | null
  created_at?: string
  updated_at?: string
}

export interface WorkflowPreset extends Partial<WorkflowInput> {
  key?: string
  preset_key?: string
  name: string
  description?: string
}

export interface WorkflowStepResult {
  step_id?: string
  id?: string
  name?: string
  step_name?: string
  status: StepStatus
  duration_ms?: number
  summary?: string | Record<string, unknown>
  error_message?: string | null
  message?: string
}

export interface WorkflowRun {
  id: number
  workflow_id: number
  trigger_source: string
  started_at: string
  finished_at?: string | null
  status: RunStatus
  duration_ms: number
  step_results: WorkflowStepResult[]
  error_message?: string | null
}

export interface WorkflowStepTrialStart {
  ok: boolean
  job_id: string
  status: 'running'
}

export interface WorkflowStepTrialResult {
  job_id: string
  status: StepStatus
  duration_ms: number
  summary: string
  error_message: string | null
  metrics: Record<string, number | boolean>
}

const base = '/workflows'

export async function fetchWorkflows(signal?: AbortSignal) {
  return (await http.get<{ items: WorkflowDefinition[]; presets: WorkflowPreset[] }>(base, { signal })).data
}

export async function createWorkflow(input: WorkflowInput) {
  return (await http.post<WorkflowDefinition>(base, input)).data
}

export async function createWorkflowFromPreset(preset_key: string, enabled = true) {
  return (await http.post<WorkflowDefinition>(base + '/from-preset', { preset_key, enabled })).data
}

export async function updateWorkflow(id: number, input: Partial<WorkflowInput>) {
  return (await http.put<WorkflowDefinition>(base + '/' + id, input)).data
}

export async function toggleWorkflow(id: number, enabled: boolean) {
  return (await http.patch<WorkflowDefinition>(base + '/' + id + '/toggle', { enabled })).data
}

export async function deleteWorkflow(id: number) {
  await http.delete(base + '/' + id)
}

export async function runWorkflow(id: number) {
  return (await http.post<{ ok: boolean; run_id: number; job_id: string; status: 'running' }>(
    base + '/' + id + '/run',
  )).data
}

export async function cancelWorkflowRun(runId: number) {
  await http.post(base + '/runs/' + runId + '/cancel')
}

export async function fetchWorkflowRuns(workflow_id?: number, limit = 30, signal?: AbortSignal) {
  const { data } = await http.get<WorkflowRun[] | { items: WorkflowRun[] }>(base + '/runs', {
    params: { workflow_id, limit },
    signal,
  })
  return Array.isArray(data) ? data : data.items
}

export async function fetchWorkflowRun(runId: number, signal?: AbortSignal) {
  return (await http.get<WorkflowRun>(base + '/runs/' + runId, { signal })).data
}

export async function startWorkflowStepTrial(
  step: WorkflowStep,
  mock_metrics?: Partial<Record<GateMetric, number>> | null,
) {
  return (
    await http.post<WorkflowStepTrialStart>(base + '/trial-step', {
      step,
      ...(mock_metrics ? { mock_metrics } : {}),
    })
  ).data
}

export async function fetchWorkflowStepTrial(jobId: string, signal?: AbortSignal) {
  return (
    await http.get<WorkflowStepTrialResult>(base + '/trial-step/' + encodeURIComponent(jobId), {
      signal,
      headers: { 'X-Silent-Toast': '1' },
    })
  ).data
}

export async function cancelWorkflowStepTrial(jobId: string) {
  return (
    await http.post<{ ok: boolean; job_id: string }>(
      base + '/trial-step/' + encodeURIComponent(jobId) + '/cancel',
    )
  ).data
}
