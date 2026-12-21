import { http } from '@/api/http'
import type {
  AIConfigItem,
  AIConfigTestPayload,
  AIConfigTestResult,
  AIConfigUpdatePayload,
  AIModelsFetchPayload,
  AIModelsFetchResult,
  BatchOverridePayload,
  CategoryRules,
  CategoryRulesPayload,
  EpisodeModeUpdatePayload,
  GlobalIdentifyWordRule,
  GlobalIdentifyWordsOut,
  IdentifyCachePurgeResult,
  IdentifyCacheStats,
  IdentifyOverridePayload,
  IdentifyTestPayload,
  IdentifyTestResult,
  LearnedAliasesSnapshot,
  MediaHeaderProbeResult,
  MonitorOverrideItem,
  MonitorSourceCreatePayload,
  MonitorSourceItem,
  MonitorSourceUpdatePayload,
  NamingCenterAdvancedConfig,
  NamingCenterAdvancedPayload,
  OrganizePlanItem,
  OrganizeRunDetail,
  OrganizeRunItem,
  OrganizeTaskCreatePayload,
  OrganizeTaskItem,
  OrganizeTaskUpdatePayload,
  PlanItemOverridePayload,
  RenumberJobStatus,
  RenumberPayload,
  RenumberResult,
  RenumberState,
  RunBoardResult,
  ScanPreviewResult,
  StopTaskResult,
  TmdbEpisodeGroupsOut,
  VarietyEpisodeMode,
  VarietyEpisodeModeOut,
  VisionIdentifyResult,
} from '@/types/monitorOrganize'

/** 写操作交给页面自己提示，避免 http 拦截器重复弹错 */
const SILENT = { headers: { 'X-Silent-Toast': '1' } }

/** 立即扫描会真的遍历网盘目录，给足超时 */
const SCAN_TIMEOUT_MS = 300000

/** 生成计划/执行会先落 run 记录再后台跑，接口本身很快，但留一点余量 */
const RUN_TIMEOUT_MS = 120000

// ---------------------------------------------------------------- 监控源

export async function fetchMonitorSources() {
  const { data } = await http.get<MonitorSourceItem[]>('/monitor-organize/sources')
  return data
}

export async function createMonitorSource(payload: MonitorSourceCreatePayload) {
  const { data } = await http.post<MonitorSourceItem>('/monitor-organize/sources', payload, SILENT)
  return data
}

export async function updateMonitorSource(sourceId: number, payload: MonitorSourceUpdatePayload) {
  const { data } = await http.patch<MonitorSourceItem>(`/monitor-organize/sources/${sourceId}`, payload, SILENT)
  return data
}

export async function deleteMonitorSource(sourceId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/monitor-organize/sources/${sourceId}`, SILENT)
  return data
}

export async function scanMonitorSource(sourceId: number) {
  const { data } = await http.post<ScanPreviewResult>(
    `/monitor-organize/sources/${sourceId}/scan`,
    {},
    { ...SILENT, timeout: SCAN_TIMEOUT_MS },
  )
  return data
}

// ---------------------------------------------------------------- 整理任务

export async function fetchOrganizeTasks() {
  const { data } = await http.get<OrganizeTaskItem[]>('/monitor-organize/tasks')
  return data
}

export async function createOrganizeTask(payload: OrganizeTaskCreatePayload) {
  const { data } = await http.post<OrganizeTaskItem>('/monitor-organize/tasks', payload, SILENT)
  return data
}

export async function updateOrganizeTask(taskId: number, payload: OrganizeTaskUpdatePayload) {
  const { data } = await http.patch<OrganizeTaskItem>(`/monitor-organize/tasks/${taskId}`, payload, SILENT)
  return data
}

export async function deleteOrganizeTask(taskId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/monitor-organize/tasks/${taskId}`, SILENT)
  return data
}

export async function cloneOrganizeTask(taskId: number) {
  const { data } = await http.post<OrganizeTaskItem>(`/monitor-organize/tasks/${taskId}/clone`, {}, SILENT)
  return data
}

/** 只生成计划（dry_run），返回刚创建的运行记录（后台线程会继续跑） */
export async function planOrganizeTask(taskId: number) {
  const { data } = await http.post<OrganizeRunDetail>(
    `/monitor-organize/tasks/${taskId}/plan`,
    {},
    { ...SILENT, timeout: RUN_TIMEOUT_MS },
  )
  return data
}

/** 按计划真执行（需要任务 mode=apply 且已有成功的 dry-run） */
export async function applyOrganizeTask(taskId: number) {
  const { data } = await http.post<OrganizeRunDetail>(
    `/monitor-organize/tasks/${taskId}/apply`,
    {},
    { ...SILENT, timeout: RUN_TIMEOUT_MS },
  )
  return data
}

export async function fetchOrganizeTaskRuns(taskId: number, limit = 20, signal?: AbortSignal) {
  const { data } = await http.get<OrganizeRunItem[]>(`/monitor-organize/tasks/${taskId}/runs`, {
    params: { limit },
    signal,
  })
  return data
}

export async function fetchOrganizeRunDetail(
  taskId: number,
  runId: number,
  paramsOrSignal?: { include_items?: boolean; log_tail?: number } | AbortSignal,
  signalArg?: AbortSignal,
) {
  const isSignal = typeof AbortSignal !== 'undefined' && paramsOrSignal instanceof AbortSignal
  const params = isSignal ? undefined : paramsOrSignal
  const signal = isSignal ? paramsOrSignal : signalArg
  const { data } = await http.get<OrganizeRunDetail>(`/monitor-organize/tasks/${taskId}/runs/${runId}`, {
    params,
    signal,
  })
  return data
}

export async function stopOrganizeTask(taskId: number) {
  const { data } = await http.post<StopTaskResult>(`/monitor-organize/tasks/${taskId}/stop`, {}, SILENT)
  return data
}

export async function fetchOrganizeRunBoard(taskId: number, runId: number, signal?: AbortSignal) {
  const { data } = await http.get<RunBoardResult>(`/monitor-organize/tasks/${taskId}/runs/${runId}/board`, { signal })
  return data
}

export async function overridePlanItem(
  taskId: number,
  runId: number,
  itemId: number,
  payload: PlanItemOverridePayload,
) {
  const { data } = await http.patch<OrganizePlanItem>(
    `/monitor-organize/tasks/${taskId}/runs/${runId}/items/${itemId}`,
    payload,
    SILENT,
  )
  return data
}

export async function batchOverridePlanItems(taskId: number, runId: number, payload: BatchOverridePayload) {
  const { data } = await http.post<{ updated: number; items: OrganizePlanItem[] }>(
    `/monitor-organize/tasks/${taskId}/runs/${runId}/items/batch-override`,
    payload,
    SILENT,
  )
  return data
}

export async function fetchTaskOverrides(taskId: number) {
  const { data } = await http.get<MonitorOverrideItem[]>(`/monitor-organize/tasks/${taskId}/overrides`)
  return data
}

export async function deleteTaskOverride(taskId: number, overrideId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/monitor-organize/tasks/${taskId}/overrides/${overrideId}`, SILENT)
  return data
}

// ---------------------------------------------------------------- 综艺集号策略 & 存量重编

export async function fetchEpisodeMode() {
  const { data } = await http.get<VarietyEpisodeModeOut>('/monitor-organize/episode-mode')
  return data
}

export async function updateEpisodeMode(payloadOrMode: VarietyEpisodeMode | EpisodeModeUpdatePayload) {
  const body = typeof payloadOrMode === 'string' ? { mode: payloadOrMode } : payloadOrMode
  const { data } = await http.put<VarietyEpisodeModeOut>('/monitor-organize/episode-mode', body, SILENT)
  return data
}

export async function renumberVarietyLibrary(payload: RenumberPayload) {
  const { data } = await http.post<RenumberResult>('/monitor-organize/renumber', payload, {
    ...SILENT,
    timeout: SCAN_TIMEOUT_MS,
  })
  return data
}

export async function submitRenumberVarietyJob(payload: RenumberPayload) {
  const { data } = await http.post<RenumberJobStatus>(
    '/monitor-organize/renumber',
    { ...payload, async_mode: true },
    { ...SILENT, timeout: 30000 },
  )
  return data
}

export async function fetchRenumberState(signal?: AbortSignal) {
  const { data } = await http.get<RenumberState>('/monitor-organize/renumber/state', { ...SILENT, signal })
  return data
}

export async function fetchRenumberJob(jobId: string) {
  const { data } = await http.get<RenumberJobStatus>(`/monitor-organize/renumber/jobs/${encodeURIComponent(jobId)}`, SILENT)
  return data
}

export async function cancelRenumberJob(jobId: string) {
  const { data } = await http.post<RenumberJobStatus>(
    `/monitor-organize/renumber/jobs/${encodeURIComponent(jobId)}/cancel`,
    {},
    SILENT,
  )
  return data
}

// ---------------------------------------------------------------- 分类规则

export async function fetchCategoryRules() {
  const { data } = await http.get<CategoryRules>('/monitor-organize/category-rules')
  return data
}

/** 整体覆盖式保存（movie / tv 可只传其中一组） */
export async function saveCategoryRules(payload: CategoryRulesPayload) {
  const { data } = await http.put<CategoryRules>('/monitor-organize/category-rules', payload, SILENT)
  return data
}

// ---------------------------------------------------------------- 识别测试

export async function testIdentify(payload: IdentifyTestPayload) {
  const { data } = await http.post<IdentifyTestResult>('/monitor-organize/identify/test', payload, SILENT)
  return data
}

/** F-046: 待确认项人工识别纠正（写 identify_stage='manual'、重算目标路径并清 needs_confirm） */
export async function identifyOverridePlanItem(itemId: number, payload: IdentifyOverridePayload) {
  const { data } = await http.post<OrganizePlanItem>(
    `/monitor-organize/items/${itemId}/identify-override`,
    payload,
    SILENT,
  )
  return data
}

export async function fetchIdentifyCacheStats() {
  const { data } = await http.get<IdentifyCacheStats>('/monitor-organize/identify/cache/stats')
  return data
}

export async function purgeIdentifyCache(olderThanDays = 90) {
  const { data } = await http.post<IdentifyCachePurgeResult>(
    '/monitor-organize/identify/cache/purge',
    { older_than_days: olderThanDays },
    SILENT,
  )
  return data
}

// ---------------------------------------------------------------- 全局自定义识别词（v2.39.10）

export async function fetchGlobalIdentifyWords() {
  const { data } = await http.get<GlobalIdentifyWordsOut>('/monitor-organize/identify-words')
  return data
}

export async function updateGlobalIdentifyWords(rules: GlobalIdentifyWordRule[]) {
  const { data } = await http.put<GlobalIdentifyWordsOut>(
    '/monitor-organize/identify-words',
    { rules },
    SILENT,
  )
  return data
}

export interface GlobalIdentifyWordsExportOut {
  text: string
  items: GlobalIdentifyWordRule[]
  count: number
}

export interface GlobalIdentifyWordsImportOut {
  added: number
  skipped: number
  total: number
  items: GlobalIdentifyWordRule[]
}

export async function exportGlobalIdentifyWords() {
  const { data } = await http.get<GlobalIdentifyWordsExportOut>(
    '/monitor-organize/identify-words/export',
    SILENT,
  )
  return data
}

export async function importGlobalIdentifyWords(payload: {
  text: string
  mode: 'merge' | 'replace'
}) {
  const { data } = await http.post<GlobalIdentifyWordsImportOut>(
    '/monitor-organize/identify-words/import',
    payload,
    SILENT,
  )
  return data
}

// ---------------------------------------------------------------- 识别与命名中心扩展策略 & 嗅探/看图（v2.39.11）

export async function fetchNamingCenterAdvanced() {
  const { data } = await http.get<NamingCenterAdvancedConfig>('/monitor-organize/naming-center/advanced')
  return data
}

export async function updateNamingCenterAdvanced(payload: NamingCenterAdvancedPayload) {
  const { data } = await http.put<NamingCenterAdvancedConfig>(
    '/monitor-organize/naming-center/advanced',
    payload,
    SILENT,
  )
  return data
}

export async function probePlanItemHeader(itemId: number) {
  const { data } = await http.post<MediaHeaderProbeResult>(
    `/monitor-organize/items/${itemId}/probe-header`,
    {},
    { ...SILENT, timeout: 30000 },
  )
  return data
}

export async function visionIdentifyPlanItem(itemId: number) {
  const { data } = await http.post<VisionIdentifyResult>(
    `/monitor-organize/items/${itemId}/vision-identify`,
    {},
    { ...SILENT, timeout: 90000 },
  )
  return data
}

// ---------------------------------------------------------------- AI 兜底识别配置

export async function fetchAIConfig() {
  const { data } = await http.get<AIConfigItem>('/monitor-organize/ai-config')
  return data
}

export async function updateAIConfig(payload: AIConfigUpdatePayload) {
  const { data } = await http.put<AIConfigItem>('/monitor-organize/ai-config', payload, SILENT)
  return data
}

export async function testAIConfig(payload: AIConfigTestPayload) {
  const { data } = await http.post<AIConfigTestResult>(
    '/monitor-organize/ai-config/test',
    payload,
    { ...SILENT, timeout: 90000 },
  )
  return data
}

export async function fetchAIModels(payload: AIModelsFetchPayload = {}) {
  // 若未传表单临时 api_key，优先走规范的 GET /ai-models；传了临时密钥时走 POST 避免密钥进 URL
  if (!payload.api_key) {
    const { data } = await http.get<AIModelsFetchResult>('/monitor-organize/ai-models', {
      ...SILENT,
      params: payload.base_url ? { base_url: payload.base_url } : undefined,
      timeout: 30000,
    })
    return data
  }
  const { data } = await http.post<AIModelsFetchResult>(
    '/monitor-organize/ai-config/models',
    payload,
    { ...SILENT, timeout: 30000 },
  )
  return data
}

export async function fetchTmdbTvEpisodeGroups(tmdbId: number) {
  const { data } = await http.get<TmdbEpisodeGroupsOut>(
    `/media-organize/tmdb/tv/${encodeURIComponent(String(tmdbId))}/episode-groups`,
    { ...SILENT, timeout: 30000 },
  )
  return data
}

// ---------------------------------------------------------------- AI 自动沉淀本地别名词典（v3.1.0）

export async function fetchLearnedAliases() {
  const { data } = await http.get<LearnedAliasesSnapshot>('/monitor-organize/learned-aliases')
  return data
}

export async function updateLearnedAliasesSettings(auto_learn_enabled: boolean) {
  const { data } = await http.patch<LearnedAliasesSnapshot>(
    '/monitor-organize/learned-aliases/settings',
    { auto_learn_enabled },
    SILENT,
  )
  return data
}

export async function promoteLearnedAlias(aliasId: string) {
  const { data } = await http.post<{ promoted: unknown; pattern: string; snapshot: LearnedAliasesSnapshot }>(
    `/monitor-organize/learned-aliases/${encodeURIComponent(aliasId)}/promote`,
    {},
    SILENT,
  )
  return data
}

export async function deleteLearnedAlias(aliasId: string, block = true) {
  const { data } = await http.delete<{ deleted: unknown; blocked: boolean; snapshot: LearnedAliasesSnapshot }>(
    `/monitor-organize/learned-aliases/${encodeURIComponent(aliasId)}`,
    { ...SILENT, params: { block } },
  )
  return data
}

export async function unblockLearnedAliasKey(alias_key: string) {
  const { data } = await http.post<LearnedAliasesSnapshot>(
    '/monitor-organize/learned-aliases/unblock',
    { alias_key },
    SILENT,
  )
  return data
}

export async function clearLearnedAliases(clear_blocked = false) {
  const { data } = await http.post<LearnedAliasesSnapshot>(
    '/monitor-organize/learned-aliases/clear',
    { clear_blocked },
    SILENT,
  )
  return data
}
