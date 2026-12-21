import type {
  GateMetric,
  GateOperator,
  NotifyEventCategory,
  StepConfig,
  StepStatus,
  StepType,
  TriggerType,
  WorkflowEventType,
  WorkflowStep,
  WorkflowTrigger,
} from '@/api/workflows'

export type WorkflowCategoryId =
  | 'drama_download'
  | 'organize_library'
  | 'space_resilience'
  | 'patrol_ops'
  | 'logic_notify'

export interface WorkflowCategorySpec {
  id: WorkflowCategoryId
  order: number
  label: string
  shortDesc: string
  accentClass: string
}

export interface WorkflowActionSpec {
  type: StepType
  category: WorkflowCategoryId
  name: string
  description: string
  keywords: string[]
  requiresPtPlugin?: boolean
}

export interface WorkflowEventSpec {
  type: WorkflowEventType
  label: string
  description: string
}

export interface WorkflowNotifyTokenSpec {
  label: string
  token: string
}

export const WORKFLOW_TRIGGER_NAMES: Record<TriggerType, string> = {
  manual: '手动执行',
  cron: '定时执行',
  event: '事件触发',
}

export const WORKFLOW_STATUS_LABELS: Record<StepStatus, string> = {
  running: '执行中',
  success: '成功',
  partial: '部分成功',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
}

export const WORKFLOW_STATUS_COLORS: Record<StepStatus, string> = {
  running: 'bg-sky-500/12 text-sky-700 dark:text-sky-300',
  success: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300',
  partial: 'bg-amber-500/14 text-amber-700 dark:text-amber-300',
  failed: 'bg-rose-500/12 text-rose-700 dark:text-rose-300',
  cancelled: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]',
  skipped: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]',
}

export const WORKFLOW_CATEGORIES: readonly WorkflowCategorySpec[] = [
  {
    id: 'drama_download',
    order: 1,
    label: '追剧与下载',
    shortDesc: '自动追更、搜新集与达标退种',
    accentClass: 'bg-amber-500/14 text-amber-700 dark:text-[#E5B869]',
  },
  {
    id: 'organize_library',
    order: 2,
    label: '整理与媒体库',
    shortDesc: '入库整理、快捷文件、资料海报与刷新',
    accentClass: 'bg-sky-500/12 text-sky-700 dark:text-sky-300',
  },
  {
    id: 'space_resilience',
    order: 3,
    label: '空间与容灾',
    shortDesc: '副本瘦身、播放缓存清理与跨盘搬迁',
    accentClass: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300',
  },
  {
    id: 'patrol_ops',
    order: 4,
    label: '巡检与运维',
    shortDesc: '健康体检、死链清理、目录刷新与备份',
    accentClass: 'bg-indigo-500/12 text-indigo-700 dark:text-indigo-300',
  },
  {
    id: 'logic_notify',
    order: 5,
    label: '条件与通知',
    shortDesc: '按结果拦截放行与多渠道消息提醒',
    accentClass: 'bg-violet-500/12 text-violet-700 dark:text-violet-300',
  },
] as const

export const WORKFLOW_CATEGORY_MAP: Record<WorkflowCategoryId, WorkflowCategorySpec> =
  WORKFLOW_CATEGORIES.reduce(
    (acc, item) => {
      acc[item.id] = item
      return acc
    },
    {} as Record<WorkflowCategoryId, WorkflowCategorySpec>,
  )

export const WORKFLOW_ACTIONS: readonly WorkflowActionSpec[] = [
  // 1. 追剧与下载（3）
  {
    type: 'drama_run_task',
    category: 'drama_download',
    name: '执行追剧任务',
    description: '按追剧订阅规则检查新集并自动转存至目标网盘目录。',
    keywords: ['追剧', '转存', '订阅', '更新', '分享'],
  },
  {
    type: 'pt_search_push',
    category: 'drama_download',
    name: 'PT 搜新集推送下载',
    description: '按在更剧集或站点订阅优选种子，自动推送至下载器队列。',
    keywords: ['搜种', '推种', '下载器', '追剧补位', '订阅'],
    requiresPtPlugin: true,
  },
  {
    type: 'pt_safe_retire',
    category: 'drama_download',
    name: 'PT 达标安全退种',
    description: '跳过考核期保护种子，安全移除达标任务并可选核验硬链后删源。',
    keywords: ['退种', '保种', '硬链接', '考核期保护', '释放空间'],
    requiresPtPlugin: true,
  },
  // 2. 整理与媒体库（5）
  {
    type: 'organize_run_task',
    category: 'organize_library',
    name: '执行整理入库',
    description: '识别影片季集并规范重命名，将新下载影片整理入库。',
    keywords: ['整理', '入库', '监控', '重命名', '刮削'],
  },
  {
    type: 'strm_generate',
    category: 'organize_library',
    name: '生成影音快捷文件',
    description: '将网盘中的新片快速同步为本地影音快捷文件供媒体库扫描。',
    keywords: ['快捷文件', '同步', '增量', '重建', '影视'],
  },
  {
    type: 'mediainfo_sync',
    category: 'organize_library',
    name: '补齐媒体编码信息',
    description: '从媒体库同步分辨率与音轨参数，并可按需补测缺失片源。',
    keywords: ['编码信息', '分辨率', '音轨', '探测', '画质'],
  },
  {
    type: 'metadata_poster_complete',
    category: 'organize_library',
    name: '增量刮削资料与海报',
    description: '仅针对缺失简介与封面的影片补全影视资料、海报和剧集缩略图。',
    keywords: ['刮削', '海报', '封面', '资料', '简介', '图片'],
  },
  {
    type: 'media_library_refresh',
    category: 'organize_library',
    name: '刷新外部媒体库',
    description: '通知已绑定的外部媒体服务器刷新指定目录或全部资料库。',
    keywords: ['刷新', '媒体库', '扫描', '入库通知', '影视库'],
  },
  // 3. 空间与容灾（4）
  {
    type: 'cas_replica_slim',
    category: 'space_resilience',
    name: '冷门秒传副本瘦身',
    description: '按冷门未播天数清理冗余秒传副本，保留指纹供点播时即时恢复。',
    keywords: ['瘦身', '秒传副本', '冷门', '回收空间', '清理'],
  },
  {
    type: 'sub_cache_slim',
    category: 'space_resilience',
    name: '子号播放缓存瘦身',
    description: '按冷门优先清理播放子号缓存文件，为新片腾出空间。',
    keywords: ['瘦身', '子号', '播放缓存', '冷热分层瘦身', '腾出空间'],
  },
  {
    type: 'replica_seed_batch',
    category: 'space_resilience',
    name: '子号预铺补片',
    description: '提前向健康播放子号预铺热门影片，提升高峰时段直连命中率。',
    keywords: ['子号', '预铺', '补片', '播种', '容灾'],
  },
  {
    type: 'cross_drive_sync_migrate',
    category: 'space_resilience',
    name: '执行跨盘同步搬迁',
    description: '按跨盘同步任务配置将指定目录安全备份或搬迁到目标网盘。',
    keywords: ['跨盘', '同步', '搬迁', '网盘备份', '迁移'],
  },
  // 4. 巡检与运维（4）
  {
    type: 'library_health_scan',
    category: 'patrol_ops',
    name: '媒体库健康巡检',
    description: '只读检查重复影片、低码率、无字幕、无封面与命名规范问题。',
    keywords: ['巡检', '体检', '重复', '命名', '健康'],
  },
  {
    type: 'deadlink_review_clean',
    category: 'patrol_ops',
    name: '疑似死链复核与清理',
    description: '复核已确认失效的非 115 影片死链，并可安全清理自有本地快捷文件。',
    keywords: ['死链', '失效', '复核', '清理', '快捷文件'],
  },
  {
    type: 'drive_cache_refresh',
    category: 'patrol_ops',
    name: '精准刷新网盘目录缓存',
    description: '按指定路径定向刷新网盘目录索引缓存，不触发全盘风暴。',
    keywords: ['刷新', '网盘目录', '缓存', '索引', '扫描'],
  },
  {
    type: 'system_check_or_backup',
    category: 'patrol_ops',
    name: '系统体检或安全备份',
    description: '运行核心自检诊断数据状态，或一键生成不含明文凭据的脱敏备份包。',
    keywords: ['体检', '备份', '自检', '脱敏', '运维', '安全'],
  },
  // 5. 条件与通知（2）
  {
    type: 'condition_gate',
    category: 'logic_notify',
    name: '条件判断',
    description: '按前置步骤产出的数量指标决定继续执行或安静跳过后续步骤。',
    keywords: ['条件', '判断', '拦截', '阈值', '过滤'],
  },
  {
    type: 'notify_dispatch',
    category: 'logic_notify',
    name: '发送消息通知',
    description: '把本次执行的关键中文统计结果推送至指定或默认通知渠道。',
    keywords: ['通知', '推送', '提醒', '告警', '消息'],
  },
] as const

export const WORKFLOW_ACTION_MAP: Record<StepType, WorkflowActionSpec> = WORKFLOW_ACTIONS.reduce(
  (acc, item) => {
    acc[item.type] = item
    return acc
  },
  {} as Record<StepType, WorkflowActionSpec>,
)

export const WORKFLOW_STEP_NAMES: Record<StepType, string> = WORKFLOW_ACTIONS.reduce(
  (acc, item) => {
    acc[item.type] = item.name
    return acc
  },
  {} as Record<StepType, string>,
)

export const WORKFLOW_EVENTS: readonly WorkflowEventSpec[] = [
  {
    type: 'tg_capture',
    label: '电报频道捕获新资源',
    description: '监控的电报群组或频道抓到新分享链接并入队后触发',
  },
  {
    type: 'ingest_done',
    label: '新片整理入库完成',
    description: '追剧或监控整理完成入库并生成快捷文件后触发',
  },
  {
    type: 'risk_freeze',
    label: '账号触发风控冷却保护',
    description: '播放账号因高频或跨网访问进入上游风控保护期时触发',
  },
  {
    type: 'pt_download_done',
    label: 'PT 种子下载完成',
    description: '受管 PT 种子在下载器内首次达到完成状态时触发',
  },
  {
    type: 'replica_space_high',
    label: '副本或缓存空间达水位',
    description: '目标网盘秒传副本超配额或播放子号空间达警戒水位时触发',
  },
  {
    type: 'deadlink_confirmed',
    label: '发现确认失效死链',
    description: '非 115 网盘影片跨时间窗连续两次播放实证原片不存在时触发',
  },
  {
    type: 'offline_done',
    label: '网盘离线下载完成',
    description: '网盘云端磁力或离线下载任务完成落盘后触发',
  },
  {
    type: 'playback_error_spike',
    label: '播放报错短时激增',
    description: '五分钟内出现多起非客户端取消的真实播放失败时触发',
  },
] as const

export const WORKFLOW_EVENT_NAMES: Record<WorkflowEventType, string> = WORKFLOW_EVENTS.reduce(
  (acc, item) => {
    acc[item.type] = item.label
    return acc
  },
  {} as Record<WorkflowEventType, string>,
)

export const WORKFLOW_EVENT_MAP: Record<WorkflowEventType, WorkflowEventSpec> = WORKFLOW_EVENTS.reduce(
  (acc, item) => {
    acc[item.type] = item
    return acc
  },
  {} as Record<WorkflowEventType, WorkflowEventSpec>,
)

export const WORKFLOW_METRICS: Record<GateMetric, string> = {
  new_files: '新增文件数',
  issues_count: '问题条数',
  missing_mediainfo: '待补媒体信息数',
  strm_written: '新生成快捷文件数',
  seeded_replicas: '子号播种数',
  freed_space_mb: '释放空间（MB）',
  deadlinks_found: '发现死链数',
  pt_pushed_count: '新推下载数',
  pt_retired_count: '安全退种数',
}

export const WORKFLOW_GATE_OPERATORS: Array<{ value: GateOperator; label: string }> = [
  { value: '>', label: '大于' },
  { value: '>=', label: '大于等于' },
  { value: '==', label: '等于' },
  { value: '!=', label: '不等于' },
  { value: '<', label: '小于' },
  { value: '<=', label: '小于等于' },
]

export const WORKFLOW_GATE_OP_LABELS: Record<GateOperator, string> = WORKFLOW_GATE_OPERATORS.reduce(
  (acc, item) => {
    acc[item.value] = item.label
    return acc
  },
  {} as Record<GateOperator, string>,
)

export const WORKFLOW_NOTIFY_CATEGORIES: Record<NotifyEventCategory, string> = {
  subscription: '订阅追剧',
  transfer: '资源转存',
  organize: '整理入库',
  strm_sync: '快捷文件同步',
  health: '媒体库巡检',
  risk_alert: '风控告警',
  system: '系统与扩展',
}

export const WORKFLOW_NOTIFY_TOKENS: readonly WorkflowNotifyTokenSpec[] = [
  { label: '工作流名称', token: '{工作流名称}' },
  { label: '触发来源', token: '{触发来源}' },
  { label: '新增文件数', token: '{新增文件数}' },
  { label: '问题条数', token: '{问题条数}' },
  { label: '待补媒体信息数', token: '{待补媒体信息数}' },
  { label: '已补媒体信息数', token: '{已补媒体信息数}' },
  { label: '新生成快捷文件数', token: '{新生成快捷文件数}' },
  { label: '子号播种数', token: '{子号播种数}' },
  { label: '释放空间', token: '{释放空间MB}' },
  { label: '发现死链数', token: '{发现死链数}' },
  { label: '新推下载数', token: '{新推下载数}' },
  { label: '安全退种数', token: '{安全退种数}' },
] as const

export const WORKFLOW_CRON_PRESETS: Record<string, string> = {
  '每天 03:00': '0 3 * * *',
  '每 6 小时': '0 */6 * * *',
  '每周一 08:15': '15 8 * * 1',
  '每周日 04:00': '0 4 * * 0',
}

export const WORKFLOW_SOURCE_FILTER_LABELS: Record<'local' | 'offline' | 'all_enabled', string> = {
  local: '自动匹配本地监控源',
  offline: '自动匹配离线下载源',
  all_enabled: '全部已启用整理任务',
}

export function createDefaultStepConfig(type: StepType): StepConfig {
  switch (type) {
    case 'drama_run_task':
      return { task_id: null, skip_post_process: false }
    case 'pt_search_push':
      return { mode: 'missing_drama', keyword: '', max_push: 5 }
    case 'pt_safe_retire':
      return { preview_only: false, delete_files_if_hardlinked: false }
    case 'organize_run_task':
      return { task_id: null, source_id: null, source_filter: 'all_enabled', skip_post_actions: false }
    case 'strm_generate':
      return { mode: 'incremental', account_ids: null, refresh_first: true }
    case 'mediainfo_sync':
      return { root: '/', probe_missing: false, max_probe: 15, rescan_health: false }
    case 'metadata_poster_complete':
      return {
        dir_prefix: '',
        refresh_index_first: true,
        download_posters: true,
        download_episode_thumbs: false,
        notify_emby: false,
      }
    case 'media_library_refresh':
      return { target_id: null, paths: null }
    case 'cas_replica_slim':
      return { preview_only: false, cold_days: 30, max_space_gb: 0, account_ids: null }
    case 'sub_cache_slim':
      return {}
    case 'replica_seed_batch':
      return { limit: 5 }
    case 'cross_drive_sync_migrate':
      return { sync_task_id: null, force_refresh: false }
    case 'library_health_scan':
      return { root: '/', send_notify: false }
    case 'deadlink_review_clean':
      return { clean_mode: 'review_only' }
    case 'drive_cache_refresh':
      return { account_ids: null, target_path: '/媒体库', recursive: true }
    case 'system_check_or_backup':
      return { operation: 'safe_backup' }
    case 'condition_gate':
      return { metric: 'new_files', op: '>', threshold: 0 }
    case 'notify_dispatch':
      return {
        title: '{工作流名称}',
        content: '本次新增 {新增文件数} 个文件',
        channels: null,
        event_category: 'system',
      }
  }
}

export function formatCronHumanZh(expr?: string): string {
  const raw = String(expr || '').trim()
  if (!raw) return '未设置定时规则'
  const known: Record<string, string> = {
    '0 4 * * 0': '每周日 04:00',
    '20 3 * * *': '每天 03:20',
    '0 3 * * *': '每天 03:00',
    '15 8 * * 1': '每周一 08:15',
    '0 */6 * * *': '每 6 小时整点',
    '35 */6 * * *': '每 6 小时（第 35 分）',
  }
  if (known[raw]) return known[raw]
  const parts = raw.split(/\s+/)
  if (parts.length !== 5) return `定时规则 ${raw}`
  const [min, hour, dom, mon, dow] = parts
  const pad2 = (s: string) => s.padStart(2, '0')
  const weekNames: Record<string, string> = {
    '0': '周日',
    '1': '周一',
    '2': '周二',
    '3': '周三',
    '4': '周四',
    '5': '周五',
    '6': '周六',
    '7': '周日',
  }
  if (/^\d+$/.test(min) && /^\d+$/.test(hour) && dom === '*' && mon === '*') {
    if (dow === '*') return `每天 ${pad2(hour)}:${pad2(min)}`
    if (weekNames[dow]) return `每${weekNames[dow]} ${pad2(hour)}:${pad2(min)}`
  }
  if (/^\d+$/.test(min) && /^\*\/(\d+)$/.test(hour) && dom === '*' && mon === '*' && dow === '*') {
    const step = hour.slice(2)
    return min === '0' ? `每 ${step} 小时` : `每 ${step} 小时（第 ${min} 分）`
  }
  return `定时规则 ${raw}`
}

export function formatTriggerSummaryZh(trigger: WorkflowTrigger): string {
  if (trigger.trigger_type === 'event') {
    const ev = trigger.trigger_config.event_type
    return ev && WORKFLOW_EVENT_NAMES[ev] ? WORKFLOW_EVENT_NAMES[ev] : '选择系统事件'
  }
  if (trigger.trigger_type === 'cron') {
    return formatCronHumanZh(trigger.trigger_config.cron)
  }
  return '由用户手动启动'
}

export function formatTriggerBadgeZh(trigger: WorkflowTrigger): string {
  return `${WORKFLOW_TRIGGER_NAMES[trigger.trigger_type]} · ${formatTriggerSummaryZh(trigger)}`
}

export function summarizeStepConfigZh(step: WorkflowStep): string[] {
  const c = step.config || {}
  switch (step.type) {
    case 'drama_run_task':
      return [
        c.task_id ? `追剧任务 #${c.task_id}` : '全部已启用追剧',
        c.skip_post_process ? '跳过内置后处理' : '含默认后处理',
      ]
    case 'pt_search_push': {
      const pills = [
        c.mode === 'rss_poll'
          ? '轮询站点订阅'
          : c.keyword
            ? `关键词：${c.keyword}`
            : '按在更追剧补位',
      ]
      pills.push(`最多推送 ${c.max_push ?? 5} 项`)
      return pills
    }
    case 'pt_safe_retire':
      return [
        c.preview_only ? '仅预演不退种' : '正式达标退种',
        c.delete_files_if_hardlinked ? '核验硬链后删源' : '仅移任务保文件',
      ]
    case 'organize_run_task': {
      const pills: string[] = []
      if (c.task_id) pills.push(`整理任务 #${c.task_id}`)
      else if (c.source_id) pills.push(`监控源 #${c.source_id}`)
      else if (c.source_filter && WORKFLOW_SOURCE_FILTER_LABELS[c.source_filter]) {
        pills.push(WORKFLOW_SOURCE_FILTER_LABELS[c.source_filter])
      } else pills.push('未指定整理范围')
      if (c.skip_post_actions) pills.push('跳过整理后操作')
      return pills
    }
    case 'strm_generate': {
      if (c.mode === 'rebuild_0api') return ['从本地记录重建']
      const pills = ['增量同步']
      pills.push(c.refresh_first !== false ? '先刷新目录' : '直接增量写入')
      if (c.account_ids?.length) pills.push(`限定 ${c.account_ids.length} 个网盘号`)
      return pills
    }
    case 'mediainfo_sync': {
      const pills = [c.probe_missing ? `补测缺失（上限 ${c.max_probe ?? 15}）` : '仅同步媒体库记录']
      if (c.root && c.root !== '/') pills.push(`目录 ${c.root}`)
      if (c.rescan_health) pills.push('完成后重巡检')
      return pills
    }
    case 'metadata_poster_complete': {
      const pills = [c.download_posters !== false ? '仅补缺失资料与海报' : '仅补缺失文字资料']
      if (c.dir_prefix) pills.push(`范围 ${c.dir_prefix}`)
      if (c.download_episode_thumbs) pills.push('含剧集缩略图')
      return pills
    }
    case 'media_library_refresh': {
      const pills = [c.target_id ? `媒体库 #${c.target_id}` : '全部已启用媒体库']
      if (c.paths?.length) pills.push(`定向 ${c.paths.length} 条路径`)
      return pills
    }
    case 'cas_replica_slim': {
      const pills = [
        `超过 ${c.cold_days ?? 30} 天未播`,
        c.preview_only ? '仅预演不删盘' : '正式清理',
      ]
      if (c.max_space_gb && c.max_space_gb > 0) pills.push(`上限 ${c.max_space_gb} GB`)
      return pills
    }
    case 'sub_cache_slim':
      return ['按冷门优先清理子号缓存']
    case 'replica_seed_batch':
      return [`每批补片 ${c.limit ?? 5} 项`]
    case 'cross_drive_sync_migrate':
      return [
        c.sync_task_id ? `同步任务 #${c.sync_task_id}` : '全部已启用同步任务',
        c.force_refresh ? '强制刷新目录' : '按常规增量策略',
      ]
    case 'library_health_scan':
      return [
        c.root && c.root !== '/' ? `目录 ${c.root}` : '全库只读体检',
        c.send_notify ? '独立发巡检通知' : '结果汇入工作流',
      ]
    case 'deadlink_review_clean':
      return [c.clean_mode === 'clean_owned' ? '清理自有失效快捷文件' : '仅复核不删盘']
    case 'drive_cache_refresh': {
      const pills = [`路径 ${c.target_path || '/'}`]
      pills.push(c.recursive !== false ? '含子目录' : '仅当前目录')
      if (c.account_ids?.length) pills.push(`限定 ${c.account_ids.length} 个网盘号`)
      return pills
    }
    case 'system_check_or_backup': {
      const map: Record<'safe_backup' | 'selfcheck' | 'both', string> = {
        safe_backup: '生成脱敏安全备份',
        selfcheck: '运行核心系统体检',
        both: '体检并生成脱敏备份',
      }
      return [map[c.operation || 'safe_backup']]
    }
    case 'condition_gate': {
      const metric = WORKFLOW_METRICS[c.metric || 'new_files']
      const op = WORKFLOW_GATE_OP_LABELS[c.op || '>']
      return [`${metric} ${op} ${c.threshold ?? 0}`]
    }
    case 'notify_dispatch': {
      const cat = WORKFLOW_NOTIFY_CATEGORIES[c.event_category || 'system']
      const ch = c.channels?.length ? `指定 ${c.channels.length} 个渠道` : '默认通知渠道'
      return [cat, ch]
    }
  }
}

export function getActionsByCategory(category: WorkflowCategoryId): WorkflowActionSpec[] {
  return WORKFLOW_ACTIONS.filter((item) => item.category === category)
}

export function searchWorkflowActions(query: string): WorkflowActionSpec[] {
  const q = query.trim().toLowerCase()
  if (!q) return [...WORKFLOW_ACTIONS]
  return WORKFLOW_ACTIONS.filter((item) => {
    const catLabel = WORKFLOW_CATEGORY_MAP[item.category].label
    const hay = [item.name, item.description, catLabel, ...item.keywords].join(' ').toLowerCase()
    return hay.includes(q)
  })
}
