<script setup lang="ts">
import { computed, ref } from 'vue'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import type {
  StepConfig,
  StepType,
  WorkflowEventType,
  WorkflowStep,
  WorkflowTrigger,
} from '@/api/workflows'
import {
  WORKFLOW_ACTION_MAP,
  WORKFLOW_CRON_PRESETS,
  WORKFLOW_EVENTS,
  WORKFLOW_EVENT_MAP,
  WORKFLOW_GATE_OPERATORS,
  WORKFLOW_METRICS,
  WORKFLOW_NOTIFY_CATEGORIES,
  WORKFLOW_NOTIFY_TOKENS,
  WORKFLOW_SOURCE_FILTER_LABELS,
  WORKFLOW_STEP_NAMES,
  WORKFLOW_TRIGGER_NAMES,
  createDefaultStepConfig,
} from './workflowCatalogZh'

const props = defineProps<{
  trigger?: WorkflowTrigger
  step?: WorkflowStep
  initialType?: StepType
  stepId: string
}>()

const emit = defineEmits<{
  close: []
  trigger: [value: WorkflowTrigger]
  step: [value: WorkflowStep]
}>()

const cronPresets = WORKFLOW_CRON_PRESETS
const coldDayPresets = [7, 14, 30, 90]

const triggerType = ref(props.trigger?.trigger_type ?? 'manual')
const cron = ref(props.trigger?.trigger_config.cron ?? cronPresets['每天 03:00'])
const timezone = ref(props.trigger?.trigger_config.timezone ?? 'Asia/Shanghai')
const eventType = ref<WorkflowEventType>(props.trigger?.trigger_config.event_type ?? 'pt_download_done')
const cooldown = ref(props.trigger?.trigger_config.cooldown_sec ?? 60)

const type = ref<StepType>(props.step?.type ?? props.initialType ?? 'drama_run_task')
const name = ref(props.step?.name ?? '')
const enabled = ref(props.step?.enabled ?? true)
const onError = ref<'abort' | 'continue'>(props.step?.on_error ?? 'abort')
const cfg = ref<StepConfig>({
  ...createDefaultStepConfig(type.value),
  ...(props.step?.config ? { ...props.step.config } : {}),
})
const list = ref(
  cfg.value.account_ids?.join(', ') ??
    cfg.value.channels?.join(', ') ??
    cfg.value.paths?.join('\n') ??
    '',
)
const validationError = ref('')
const notifyContentRef = ref<HTMLTextAreaElement | null>(null)

const currentActionSpec = computed(() => WORKFLOW_ACTION_MAP[type.value])
const currentEventSpec = computed(() => WORKFLOW_EVENT_MAP[eventType.value])
const needsRootAccountGuard = computed(
  () => type.value === 'drive_cache_refresh' && String(cfg.value.target_path || '/').trim() === '/',
)

function resetConfig() {
  cfg.value = createDefaultStepConfig(type.value)
  list.value = ''
  name.value = ''
  validationError.value = ''
}

function parseIntOrNull(raw: unknown): number | null {
  if (raw === null || raw === undefined || raw === '') return null
  const num = Number(raw)
  return Number.isInteger(num) && num > 0 ? num : null
}

function parseIntList(raw: string): number[] | null {
  const nums = raw
    .split(/[,，\s]+/)
    .map((v) => v.trim())
    .filter(Boolean)
    .map((v) => Number(v))
    .filter((v) => Number.isInteger(v) && v > 0)
  return nums.length ? Array.from(new Set(nums)) : null
}

function parseStringList(raw: string, sep: RegExp): string[] | null {
  const values = raw
    .split(sep)
    .map((v) => v.trim())
    .filter(Boolean)
  return values.length ? values : null
}

function insertNotifyToken(token: string) {
  const current = String(cfg.value.content ?? '')
  const el = notifyContentRef.value
  if (el && typeof el.selectionStart === 'number' && typeof el.selectionEnd === 'number') {
    const start = el.selectionStart
    const end = el.selectionEnd
    cfg.value.content = current.slice(0, start) + token + current.slice(end)
  } else {
    cfg.value.content = current + token
  }
}

function buildStrictConfig(): StepConfig | null {
  const c = cfg.value
  switch (type.value) {
    case 'drama_run_task':
      return {
        task_id: parseIntOrNull(c.task_id),
        skip_post_process: Boolean(c.skip_post_process),
      }
    case 'pt_search_push':
      return {
        mode: c.mode === 'rss_poll' ? 'rss_poll' : 'missing_drama',
        keyword: String(c.keyword ?? '').trim(),
        max_push: Math.max(1, Math.min(20, Math.trunc(Number(c.max_push) || 5))),
      }
    case 'pt_safe_retire':
      return {
        preview_only: Boolean(c.preview_only),
        delete_files_if_hardlinked: Boolean(c.delete_files_if_hardlinked),
      }
    case 'organize_run_task': {
      const taskId = parseIntOrNull(c.task_id)
      const sourceId = parseIntOrNull(c.source_id)
      const filter = c.source_filter || null
      if (!taskId && !sourceId && !filter) {
        validationError.value = '请选择自动匹配范围，或在更多高级选项中指定整理任务或监控源编号。'
        return null
      }
      return {
        task_id: taskId,
        source_id: sourceId,
        source_filter: filter,
        skip_post_actions: Boolean(c.skip_post_actions),
      }
    }
    case 'strm_generate': {
      const mode = c.mode === 'rebuild_0api' ? 'rebuild_0api' : 'incremental'
      return {
        mode,
        account_ids: mode === 'incremental' ? parseIntList(list.value) : null,
        refresh_first: Boolean(c.refresh_first ?? true),
      }
    }
    case 'mediainfo_sync':
      return {
        root: String(c.root || '/').trim() || '/',
        probe_missing: Boolean(c.probe_missing),
        max_probe: Math.max(1, Math.min(30, Math.trunc(Number(c.max_probe) || 15))),
        rescan_health: Boolean(c.rescan_health),
      }
    case 'metadata_poster_complete':
      return {
        dir_prefix: String(c.dir_prefix ?? '').trim(),
        refresh_index_first: Boolean(c.refresh_index_first ?? true),
        download_posters: Boolean(c.download_posters ?? true),
        download_episode_thumbs: Boolean(c.download_episode_thumbs),
        notify_emby: Boolean(c.notify_emby),
      }
    case 'media_library_refresh':
      return {
        target_id: parseIntOrNull(c.target_id),
        paths: parseStringList(list.value, /\n/),
      }
    case 'cas_replica_slim':
      return {
        preview_only: Boolean(c.preview_only),
        cold_days: Math.max(7, Math.min(3650, Math.trunc(Number(c.cold_days) || 30))),
        max_space_gb: Math.max(0, Math.min(100000, Math.trunc(Number(c.max_space_gb) || 0))),
        account_ids: parseIntList(list.value),
      }
    case 'sub_cache_slim':
      return {}
    case 'replica_seed_batch':
      return {
        limit: Math.max(1, Math.min(50, Math.trunc(Number(c.limit) || 5))),
      }
    case 'cross_drive_sync_migrate':
      return {
        sync_task_id: parseIntOrNull(c.sync_task_id),
        force_refresh: Boolean(c.force_refresh),
      }
    case 'library_health_scan':
      return {
        root: String(c.root || '/').trim() || '/',
        send_notify: Boolean(c.send_notify),
      }
    case 'deadlink_review_clean':
      return {
        clean_mode: c.clean_mode === 'clean_owned' ? 'clean_owned' : 'review_only',
      }
    case 'drive_cache_refresh': {
      const targetPath = String(c.target_path || '/').trim() || '/'
      const accountIds = parseIntList(list.value)
      if (targetPath === '/' && !accountIds) {
        validationError.value = '刷新根目录时请在「更多高级选项」中指定至少一个网盘账号编号。'
        return null
      }
      return {
        account_ids: accountIds,
        target_path: targetPath,
        recursive: Boolean(c.recursive ?? true),
      }
    }
    case 'system_check_or_backup':
      return {
        operation:
          c.operation === 'selfcheck' || c.operation === 'both' ? c.operation : 'safe_backup',
      }
    case 'condition_gate':
      return {
        metric: c.metric ?? 'new_files',
        op: c.op ?? '>',
        threshold: Math.trunc(Number(c.threshold) || 0),
      }
    case 'notify_dispatch':
      return {
        title: String(c.title ?? '').trim() || '{工作流名称}',
        content: String(c.content ?? '').trim() || '本次新增 {新增文件数} 个文件',
        channels: parseStringList(list.value, /[,，\s]+/),
        event_category: c.event_category ?? 'system',
      }
  }
}

function save() {
  validationError.value = ''
  if (props.trigger) {
    const trigger_config =
      triggerType.value === 'cron'
        ? { cron: cron.value.trim(), timezone: timezone.value.trim() || 'Asia/Shanghai' }
        : triggerType.value === 'event'
          ? { event_type: eventType.value, cooldown_sec: Math.max(0, Math.trunc(Number(cooldown.value) || 0)) }
          : {}
    emit('trigger', { trigger_type: triggerType.value, trigger_config })
    return
  }
  const config = buildStrictConfig()
  if (!config) return
  emit('step', {
    id: props.stepId,
    type: type.value,
    name: name.value.trim() || WORKFLOW_STEP_NAMES[type.value],
    enabled: enabled.value,
    on_error: onError.value,
    config,
  })
}
</script>

<template>
  <BaseModal
    z-class="z-[90]"
    size="md"
    :open="true"
    :title="trigger ? '配置触发方式' : step ? '调整步骤参数' : '配置动作参数'"
    :subtitle="!trigger ? currentActionSpec?.description : undefined"
    @close="emit('close')"
  >
    <form id="workflow-editor" class="space-y-4 text-sm" @submit.prevent="save">
      <p
        v-if="validationError"
        role="alert"
        class="rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-600 dark:text-rose-400"
      >
        {{ validationError }}
      </p>

      <!-- 触发方式配置 -->
      <template v-if="trigger">
        <label>
          触发方式
          <select v-model="triggerType">
            <option v-for="(label, key) in WORKFLOW_TRIGGER_NAMES" :key="key" :value="key">
              {{ label }}
            </option>
          </select>
        </label>

        <template v-if="triggerType === 'cron'">
          <div class="space-y-2">
            <span class="block text-xs text-[hsl(var(--muted-foreground))]">常用定时快捷选项</span>
            <div class="flex flex-wrap gap-2">
              <button
                v-for="(expr, label) in cronPresets"
                :key="label"
                type="button"
                class="rounded-full border px-3 py-1.5 text-xs transition hover:border-[#E5B869] cursor-pointer"
                :class="{ 'border-[#E5B869] bg-[#E5B869]/15 font-medium': cron === expr }"
                @click="cron = expr"
              >
                {{ label }}
              </button>
            </div>
          </div>
          <label>
            定时规则表达式（最短间隔 5 分钟）
            <input
              v-model="cron"
              required
              pattern="\s*\S+(\s+\S+){4}\s*"
              title="请依次填写分、时、日、月、星期五段规则"
            />
          </label>
          <details class="advanced-box">
            <summary>更多高级选项</summary>
            <div class="mt-3 space-y-3">
              <label>
                执行时区
                <input v-model="timezone" required />
              </label>
            </div>
          </details>
        </template>

        <template v-else-if="triggerType === 'event'">
          <label>
            监听系统事件
            <select v-model="eventType">
              <option v-for="ev in WORKFLOW_EVENTS" :key="ev.type" :value="ev.type">
                {{ ev.label }}
              </option>
            </select>
          </label>
          <p v-if="currentEventSpec" class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            {{ currentEventSpec.description }}
          </p>
          <details class="advanced-box">
            <summary>更多高级选项</summary>
            <div class="mt-3 space-y-3">
              <label>
                触发冷却时间（秒）
                <input v-model.number="cooldown" type="number" min="0" required />
              </label>
            </div>
          </details>
        </template>
      </template>

      <!-- 步骤动作参数配置（主区只外露 2-3 个高频参数） -->
      <template v-else>
        <!-- 1. 执行追剧任务 -->
        <template v-if="type === 'drama_run_task'">
          <p class="rounded-xl bg-[hsl(var(--muted)/0.45)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]">
            默认依次执行全部已启用的追剧任务；如需限定单个任务可在下方高级选项中指定编号。
          </p>
          <label class="checkbox-row">
            <input v-model="cfg.skip_post_process" type="checkbox" />
            <span>跳过内置后处理（后续单独串联生成快捷文件或刷新媒体库时建议开启）</span>
          </label>
        </template>

        <!-- 2. PT 搜新集推送下载 -->
        <template v-else-if="type === 'pt_search_push'">
          <label>
            搜种方式
            <select v-model="cfg.mode">
              <option value="missing_drama">按在更追剧自动补位</option>
              <option value="rss_poll">轮询站点订阅自动推种</option>
            </select>
          </label>
          <label v-if="cfg.mode !== 'rss_poll'">
            指定搜索关键词（留空则自动读取在更追剧片名）
            <input v-model="cfg.keyword" maxlength="128" placeholder="例如：庆余年（可留空）" />
          </label>
          <label>
            单次最多推送下载数量（1 至 20）
            <input v-model.number="cfg.max_push" type="number" min="1" max="20" required />
          </label>
        </template>

        <!-- 3. PT 达标安全退种 -->
        <template v-else-if="type === 'pt_safe_retire'">
          <label class="checkbox-row">
            <input v-model="cfg.preview_only" type="checkbox" />
            <span>仅预演（只统计达标种子，不执行实际退种）</span>
          </label>
          <label class="checkbox-row">
            <input v-model="cfg.delete_files_if_hardlinked" type="checkbox" />
            <span>核验已建立硬链接后同步清理做种源文件（未硬链文件自动保留）</span>
          </label>
          <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            处于考核期保护内或尚未达到保种条件的种子会自动安全跳过。
          </p>
        </template>

        <!-- 4. 执行整理入库 -->
        <template v-else-if="type === 'organize_run_task'">
          <label>
            整理目标范围
            <select
              :value="cfg.source_filter ?? ''"
              @change="cfg.source_filter = (($event.target as HTMLSelectElement).value || null) as any"
            >
              <option v-for="(label, key) in WORKFLOW_SOURCE_FILTER_LABELS" :key="key" :value="key">
                {{ label }}
              </option>
              <option value="">按高级选项中的指定编号执行</option>
            </select>
          </label>
          <label class="checkbox-row">
            <input v-model="cfg.skip_post_actions" type="checkbox" />
            <span>跳过整理自带后置动作（由工作流后续步骤统一衔接）</span>
          </label>
        </template>

        <!-- 5. 生成影音快捷文件 -->
        <template v-else-if="type === 'strm_generate'">
          <label>
            同步方式
            <select v-model="cfg.mode">
              <option value="incremental">增量同步（推荐）</option>
              <option value="rebuild_0api">从本地缓存记录全量重建</option>
            </select>
          </label>
          <label v-if="cfg.mode !== 'rebuild_0api'" class="checkbox-row">
            <input v-model="cfg.refresh_first" type="checkbox" />
            <span>生成前先增量刷新网盘目录</span>
          </label>
        </template>

        <!-- 6. 补齐媒体编码信息 -->
        <template v-else-if="type === 'mediainfo_sync'">
          <label class="checkbox-row">
            <input v-model="cfg.probe_missing" type="checkbox" />
            <span>主动补测缺失的媒体编码信息</span>
          </label>
          <label v-if="cfg.probe_missing">
            单次最多探测片源数（1 至 30）
            <input v-model.number="cfg.max_probe" type="number" min="1" max="30" required />
          </label>
        </template>

        <!-- 7. 增量刮削资料与海报 -->
        <template v-else-if="type === 'metadata_poster_complete'">
          <label class="checkbox-row">
            <input v-model="cfg.download_posters" type="checkbox" />
            <span>同步下载缺失的影视海报与背景图</span>
          </label>
          <label class="checkbox-row">
            <input v-model="cfg.refresh_index_first" type="checkbox" />
            <span>刮削前先刷新本地影片索引</span>
          </label>
          <label class="checkbox-row">
            <input v-model="cfg.download_episode_thumbs" type="checkbox" />
            <span>同时补齐剧集单集缩略图</span>
          </label>
        </template>

        <!-- 8. 刷新外部媒体库 -->
        <template v-else-if="type === 'media_library_refresh'">
          <label>
            定向刷新路径（每行一条，留空刷新整个媒体库）
            <textarea v-model="list" rows="3" placeholder="例如：/电影/2026（留空则全库刷新）" />
          </label>
        </template>

        <!-- 9. 冷门秒传副本瘦身 -->
        <template v-else-if="type === 'cas_replica_slim'">
          <div class="space-y-2">
            <span class="block text-xs font-medium text-[hsl(var(--foreground))]">冷门未播天数</span>
            <div class="flex flex-wrap gap-2">
              <button
                v-for="days in coldDayPresets"
                :key="days"
                type="button"
                class="rounded-full border px-3 py-1 text-xs transition hover:border-[#E5B869] cursor-pointer"
                :class="{ 'border-[#E5B869] bg-[#E5B869]/15 font-medium': cfg.cold_days === days }"
                @click="cfg.cold_days = days"
              >
                {{ days }} 天
              </button>
            </div>
            <input
              v-model.number="cfg.cold_days"
              type="number"
              min="7"
              max="3650"
              required
              aria-label="自定义冷门未播天数"
            />
          </div>
          <label class="checkbox-row">
            <input v-model="cfg.preview_only" type="checkbox" />
            <span>仅预演（只看可释放空间，不删除任何副本文件）</span>
          </label>
        </template>

        <!-- 10. 子号播放缓存瘦身 -->
        <template v-else-if="type === 'sub_cache_slim'">
          <p class="rounded-xl bg-[hsl(var(--muted)/0.45)] px-3.5 py-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            自动按冷门优先策略清理播放子号网盘中的闲置缓存文件，在播影片与热门影片不受影响，无需额外参数配置。
          </p>
        </template>

        <!-- 11. 子号预铺补片 -->
        <template v-else-if="type === 'replica_seed_batch'">
          <label>
            每批预铺补片数量（1 至 50）
            <input v-model.number="cfg.limit" type="number" min="1" max="50" required />
          </label>
        </template>

        <!-- 12. 执行跨盘同步搬迁 -->
        <template v-else-if="type === 'cross_drive_sync_migrate'">
          <p class="rounded-xl bg-[hsl(var(--muted)/0.45)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]">
            默认按顺序运行全部已启用的跨盘同步任务；如需单独执行某条任务可在下方高级选项指定编号。
          </p>
          <label class="checkbox-row">
            <input v-model="cfg.force_refresh" type="checkbox" />
            <span>同步前强制刷新源目录索引</span>
          </label>
        </template>

        <!-- 13. 媒体库健康巡检 -->
        <template v-else-if="type === 'library_health_scan'">
          <label>
            巡检目录范围
            <input v-model="cfg.root" required placeholder="/" />
          </label>
          <label class="checkbox-row">
            <input v-model="cfg.send_notify" type="checkbox" />
            <span>巡检完成后独立发送巡检通知</span>
          </label>
        </template>

        <!-- 14. 疑似死链复核与清理 -->
        <template v-else-if="type === 'deadlink_review_clean'">
          <label>
            死链处理方式
            <select v-model="cfg.clean_mode">
              <option value="review_only">仅复核统计（不删除本地文件）</option>
              <option value="clean_owned">安全清理本系统生成的失效快捷文件</option>
            </select>
          </label>
          <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            仅针对已跨时间窗连续两次确认失效的非 115 影片处理本地快捷文件，绝不删除云盘原片。
          </p>
        </template>

        <!-- 15. 精准刷新网盘目录缓存 -->
        <template v-else-if="type === 'drive_cache_refresh'">
          <label>
            目标网盘目录路径
            <input v-model="cfg.target_path" required maxlength="512" placeholder="例如：/媒体库/剧集" />
          </label>
          <label class="checkbox-row">
            <input v-model="cfg.recursive" type="checkbox" />
            <span>同时递归刷新下级子目录</span>
          </label>
          <p v-if="needsRootAccountGuard" class="text-xs text-amber-700 dark:text-[#E5B869]">
            提示：刷新根目录时请在下方「更多高级选项」中填写至少一个网盘账号编号，防止全盘并发触发风控。
          </p>
        </template>

        <!-- 16. 系统体检或安全备份 -->
        <template v-else-if="type === 'system_check_or_backup'">
          <label>
            运维执行模式
            <select v-model="cfg.operation">
              <option value="safe_backup">仅生成脱敏系统安全备份包</option>
              <option value="selfcheck">仅运行核心系统体检</option>
              <option value="both">运行核心体检并生成脱敏备份包</option>
            </select>
          </label>
          <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            自动备份默认剔除敏感凭据与密钥，确保备份包脱敏安全。
          </p>
        </template>

        <!-- 17. 条件判断 -->
        <template v-else-if="type === 'condition_gate'">
          <div class="grid grid-cols-1 gap-2 sm:grid-cols-[2fr_1fr_1fr]">
            <label>
              判断指标
              <select v-model="cfg.metric">
                <option v-for="(label, key) in WORKFLOW_METRICS" :key="key" :value="key">
                  {{ label }}
                </option>
              </select>
            </label>
            <label>
              比较关系
              <select v-model="cfg.op">
                <option v-for="item in WORKFLOW_GATE_OPERATORS" :key="item.value" :value="item.value">
                  {{ item.label }}
                </option>
              </select>
            </label>
            <label>
              目标阈值
              <input v-model.number="cfg.threshold" type="number" required />
            </label>
          </div>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            满足条件时继续执行后续步骤，否则安静跳过后续步骤并正常结束。
          </p>
        </template>

        <!-- 18. 发送消息通知（纯中文动态标签胶囊点击插入，零英文变量名外露） -->
        <template v-else-if="type === 'notify_dispatch'">
          <label>
            通知标题
            <input v-model="cfg.title" required maxlength="200" placeholder="{工作流名称}" />
          </label>
          <label>
            通知正文
            <textarea
              ref="notifyContentRef"
              v-model="cfg.content"
              rows="3"
              required
              maxlength="2000"
              placeholder="点击下方中文标签即可插入统计数值"
            />
          </label>
          <div class="space-y-1.5">
            <span class="block text-xs text-[hsl(var(--muted-foreground))]">点击插入动态统计标签</span>
            <div class="flex flex-wrap gap-1.5">
              <button
                v-for="item in WORKFLOW_NOTIFY_TOKENS"
                :key="item.token"
                type="button"
                class="rounded-full border border-[#E5B869]/45 bg-[#E5B869]/10 px-2.5 py-1 text-xs text-amber-800 transition hover:bg-[#E5B869]/22 dark:text-[#E5B869] cursor-pointer"
                @click="insertNotifyToken(item.token)"
              >
                + {{ item.label }}
              </button>
            </div>
          </div>
        </template>

        <!-- 低频参数统一折叠进 <details> 更多高级选项 -->
        <details class="advanced-box" :open="needsRootAccountGuard">
          <summary>更多高级选项</summary>
          <div class="mt-3 space-y-3">
            <label>
              自定义步骤名称
              <input v-model="name" :placeholder="WORKFLOW_STEP_NAMES[type]" maxlength="128" />
            </label>

            <label v-if="type === 'drama_run_task'">
              限定追剧任务编号（留空运行全部）
              <input v-model.number="cfg.task_id" type="number" min="1" placeholder="填写任务编号，留空运行全部" />
            </label>

            <template v-else-if="type === 'organize_run_task'">
              <label>
                限定整理任务编号
                <input v-model.number="cfg.task_id" type="number" min="1" placeholder="留空按上方范围自动匹配" />
              </label>
              <label>
                限定监控源编号
                <input v-model.number="cfg.source_id" type="number" min="1" placeholder="已填整理任务编号时自动忽略" />
              </label>
            </template>

            <label v-else-if="type === 'strm_generate' && cfg.mode !== 'rebuild_0api'">
              限定网盘账号编号（多个用逗号隔开）
              <input
                v-model="list"
                pattern="\s*[1-9]\d*([,，\s]+[1-9]\d*)*\s*"
                title="填写正整数编号，多个用逗号隔开"
                placeholder="留空同步全部已启用网盘"
              />
            </label>

            <template v-else-if="type === 'mediainfo_sync'">
              <label>
                扫描根目录
                <input v-model="cfg.root" required />
              </label>
              <label class="checkbox-row">
                <input v-model="cfg.rescan_health" type="checkbox" />
                <span>补齐后自动重新执行健康巡检</span>
              </label>
            </template>

            <template v-else-if="type === 'metadata_poster_complete'">
              <label>
                限定影片目录前缀（留空处理全库）
                <input v-model="cfg.dir_prefix" maxlength="512" placeholder="例如：/剧集" />
              </label>
              <label class="checkbox-row">
                <input v-model="cfg.notify_emby" type="checkbox" />
                <span>刮削完成后主动通知媒体库刷新</span>
              </label>
            </template>

            <label v-else-if="type === 'media_library_refresh'">
              限定外部媒体库编号（留空刷新全部）
              <input v-model.number="cfg.target_id" type="number" min="1" placeholder="填写媒体库编号，留空刷新全部" />
            </label>

            <template v-else-if="type === 'cas_replica_slim'">
              <label>
                单盘保留空间上限（GB，填 0 表示仅按冷门天数判断）
                <input v-model.number="cfg.max_space_gb" type="number" min="0" max="100000" />
              </label>
              <label>
                限定网盘账号编号（多个用逗号隔开）
                <input
                  v-model="list"
                  pattern="\s*[1-9]\d*([,，\s]+[1-9]\d*)*\s*"
                  title="填写正整数编号，多个用逗号隔开"
                  placeholder="留空按系统默认策略范围执行"
                />
              </label>
            </template>

            <label v-else-if="type === 'cross_drive_sync_migrate'">
              限定跨盘同步任务编号（留空运行全部）
              <input v-model.number="cfg.sync_task_id" type="number" min="1" placeholder="填写跨盘同步任务编号" />
            </label>

            <label v-else-if="type === 'drive_cache_refresh'">
              限定网盘账号编号（多个用逗号隔开）
              <input
                v-model="list"
                pattern="\s*[1-9]\d*([,，\s]+[1-9]\d*)*\s*"
                title="填写正整数编号，多个用逗号隔开"
                placeholder="刷新根目录时必填，指定子目录可留空"
              />
            </label>

            <template v-else-if="type === 'notify_dispatch'">
              <label>
                通知分类
                <select v-model="cfg.event_category">
                  <option v-for="(label, key) in WORKFLOW_NOTIFY_CATEGORIES" :key="key" :value="key">
                    {{ label }}
                  </option>
                </select>
              </label>
              <label>
                限定推送渠道名称（多个用逗号隔开，留空按默认路由）
                <input v-model="list" placeholder="留空按系统通知设置自动分发" />
              </label>
            </template>

            <label>
              切换动作类型
              <select v-model="type" @change="resetConfig">
                <option v-for="(label, key) in WORKFLOW_STEP_NAMES" :key="key" :value="key">
                  {{ label }}
                </option>
              </select>
            </label>

            <div class="flex flex-wrap items-center justify-between gap-3 border-t border-[hsl(var(--border)/0.6)] pt-3">
              <label class="checkbox-row">
                <input v-model="enabled" type="checkbox" />
                <span>启用此步骤</span>
              </label>
              <select v-model="onError" aria-label="失败处理方式">
                <option value="abort">失败时停止后续步骤</option>
                <option value="continue">失败后继续下一步</option>
              </select>
            </div>
          </div>
        </details>
      </template>
    </form>

    <template #footer>
      <Button variant="outline" type="button" @click="emit('close')">取消</Button>
      <Button type="submit" form="workflow-editor">确认</Button>
    </template>
  </BaseModal>
</template>

<style scoped>
label {
  display: block;
  min-width: 0;
}
.checkbox-row {
  display: flex;
  align-items: flex-start;
  gap: 0.5rem;
  cursor: pointer;
}
.checkbox-row input[type='checkbox'] {
  margin-top: 0.2rem;
  margin-right: 0;
  flex-shrink: 0;
}
input:not([type='checkbox']),
select,
textarea {
  border: 1px solid hsl(var(--border));
  border-radius: 0.75rem;
  background: hsl(var(--background));
  font-size: 0.875rem;
  padding: 0.55rem 0.75rem;
  outline-color: #E5B869;
}
label input:not([type='checkbox']),
label select,
textarea {
  display: block;
  width: 100%;
  margin-top: 0.375rem;
}
input[type='checkbox'] {
  margin-right: 0.5rem;
  accent-color: #E5B869;
}
.advanced-box {
  border: 1px solid hsl(var(--border) / 0.75);
  border-radius: 0.875rem;
  background: hsl(var(--muted) / 0.25);
  padding: 0.75rem 0.9rem;
}
.advanced-box > summary {
  cursor: pointer;
  user-select: none;
  font-size: 0.75rem;
  font-weight: 500;
  color: hsl(var(--muted-foreground));
}
</style>
