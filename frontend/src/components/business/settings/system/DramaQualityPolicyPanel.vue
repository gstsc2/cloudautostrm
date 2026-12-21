<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  AlertTriangle,
  ChevronDown,
  Loader2,
  RotateCcw,
  Save,
  ShieldCheck,
  Sparkles,
} from 'lucide-vue-next'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { fetchOrganizeTasks, updateOrganizeTask } from '@/api/monitorOrganize'
import { fetchDramaQualityPolicy, updateDramaQualityPolicy } from '@/api/systemSettings'
import { useToast } from '@/composables/useToast'
import { TASK_READ, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import {
  buildUpgradeAlignPayload,
  findMismatchedWashOrganizeTasks,
  findUpgradeTasksWithQualityTokens,
  isDramaWashActive,
} from '@/lib/washLinkage'
import { useAuthStore } from '@/stores/auth'
import type { OrganizeTaskItem } from '@/types/monitorOrganize'
import type {
  DramaQualityHdrPreference,
  DramaQualityLevel,
  DramaQualityOldFileAction,
  DramaQualityPolicyConfig,
  DramaQualityPolicyMode,
  DramaQualityPolicyScope,
  DramaQualityProfileConfig,
  DramaQualityProfileKey,
} from '@/types/systemSettings'

const auth = useAuthStore()
const canRead = computed(() => auth.permissions.includes(TASK_READ))
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const loading = ref(false)
const saving = ref(false)
const loadError = ref('')
const showGuardrails = ref(false)
const serverSnapshot = ref<DramaQualityPolicyConfig | null>(null)
const organizeTasks = ref<OrganizeTaskItem[]>([])
const aligningTasks = ref(false)

const CUTOFF_TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/

const SCOPE_OPTIONS: Array<{ value: DramaQualityPolicyScope; label: string; desc: string }> = [
  { value: 'all', label: '全站默认（剧集 + 电影）', desc: '剧集与电影默认生效，动漫/综艺按各自分档开关控制' },
  { value: 'tv_only', label: '仅剧集生效', desc: '仅电视剧生效（电影跳过策略），动漫/综艺按各自分档开关控制' },
  { value: 'movie_only', label: '仅电影生效', desc: '仅电影生效，追剧/动漫/综艺保持极速直存' },
  { value: 'custom', label: '按 4 档精细开关', desc: '完全由下方剧集 / 电影 / 动漫 / 综艺四档开关分别决定' },
]

const MODE_OPTIONS: Array<{ value: DramaQualityPolicyMode; label: string }> = [
  { value: 'fast', label: '极速直存（不等待不洗版）' },
  { value: 'wait_quality', label: '先等高画质，超时兜底' },
  { value: 'upgrade', label: '先存后自动洗版升级' },
  { value: 'wait_then_upgrade', label: '先等高画质 + 后续自动洗版（推荐）' },
]

const QUALITY_OPTIONS: Array<{ value: DramaQualityLevel; label: string }> = [
  { value: '4k', label: '4K / 2160p' },
  { value: '1080p', label: '1080p' },
  { value: '720p', label: '720p' },
]

const HDR_OPTIONS: Array<{ value: DramaQualityHdrPreference; label: string }> = [
  { value: 'any', label: '不限（HDR / DV / SDR 均可）' },
  { value: 'prefer_hdr_dv', label: '同分辨率优先 HDR / DV' },
  { value: 'exclude_dv_only', label: '排除纯杜比视界（防老电视偏色，保留双层 HDR+DV）' },
]

const OLD_ACTION_OPTIONS: Array<{ value: DramaQualityOldFileAction; label: string }> = [
  { value: 'recycle', label: '移入网盘回收站 / 软删（迅雷与光鸭自动保留旧版，绝不物理强删）' },
  { value: 'keep', label: '始终保留旧版文件（仅新增高画质版本）' },
]

const PROFILE_META: Array<{ key: DramaQualityProfileKey; label: string; hint: string }> = [
  { key: 'tv', label: '电视剧', hint: '连载追更主力，推荐先等高画质（19:30 兜底）+ 后续洗版' },
  { key: 'movie', label: '电影', hint: '单片更新周期长，推荐直接入库后有 4K 自动洗版' },
  { key: 'anime', label: '动漫', hint: '多为 1080p 字幕组源，默认极速直存，可按需单独开启' },
  { key: 'variety', label: '综艺', hint: '更看重时效，默认极速直存，可按需开启短窗口等待' },
]

function makeDefaultConfig(): DramaQualityPolicyConfig {
  return {
    enabled: false,
    scope: 'all',
    defaults: {
      mode: 'wait_then_upgrade',
      target_quality: '4k',
      wait_max_hours: 10,
      wait_cutoff_time: '19:30',
      cutoff_quality: '4k',
      hdr_preference: 'any',
      block_cam_ts: true,
      upgrade_recent_days: 7,
      upgrade_min_size_ratio: 1.25,
      upgrade_min_bytes_mb: {
        '4k_tv': 800,
        '4k_movie': 4096,
        '1080p_tv': 250,
        '1080p_movie': 1200,
      },
      max_file_size_gb: {
        tv: 0,
        movie: 0,
      },
      upgrade_cooldown_hours: 24,
      old_file_action: 'recycle',
    },
    profiles: {
      tv: {
        enabled: true,
        mode: 'wait_then_upgrade',
        target_quality: '4k',
        wait_max_hours: 10,
        wait_cutoff_time: '19:30',
        cutoff_quality: '4k',
      },
      movie: {
        enabled: true,
        mode: 'upgrade',
        target_quality: '4k',
        wait_max_hours: 0,
        wait_cutoff_time: '',
        cutoff_quality: '4k',
      },
      anime: {
        enabled: false,
        mode: 'fast',
        target_quality: '1080p',
        wait_max_hours: 0,
        wait_cutoff_time: '',
        cutoff_quality: '1080p',
      },
      variety: {
        enabled: false,
        mode: 'fast',
        target_quality: '1080p',
        wait_max_hours: 6,
        wait_cutoff_time: '19:30',
        cutoff_quality: '1080p',
      },
    },
  }
}

function deepClone<T>(val: T): T {
  return JSON.parse(JSON.stringify(val)) as T
}

const form = reactive<DramaQualityPolicyConfig>(makeDefaultConfig())

function applyConfigToForm(cfg: DramaQualityPolicyConfig) {
  const base = makeDefaultConfig()
  form.enabled = Boolean(cfg.enabled)
  form.scope = cfg.scope || base.scope
  const d = cfg.defaults || base.defaults
  form.defaults.mode = d.mode || base.defaults.mode
  form.defaults.target_quality = d.target_quality || base.defaults.target_quality
  form.defaults.wait_max_hours = Number.isFinite(Number(d.wait_max_hours)) ? Math.round(Number(d.wait_max_hours)) : base.defaults.wait_max_hours
  form.defaults.wait_cutoff_time = typeof d.wait_cutoff_time === 'string' ? d.wait_cutoff_time : base.defaults.wait_cutoff_time
  form.defaults.cutoff_quality = d.cutoff_quality || base.defaults.cutoff_quality
  form.defaults.hdr_preference = d.hdr_preference || base.defaults.hdr_preference
  form.defaults.block_cam_ts = Boolean(d.block_cam_ts)
  form.defaults.upgrade_recent_days = Number.isFinite(Number(d.upgrade_recent_days)) ? Math.round(Number(d.upgrade_recent_days)) : base.defaults.upgrade_recent_days
  form.defaults.upgrade_min_size_ratio = Number.isFinite(Number(d.upgrade_min_size_ratio)) ? Number(d.upgrade_min_size_ratio) : base.defaults.upgrade_min_size_ratio
  form.defaults.upgrade_cooldown_hours = Number.isFinite(Number(d.upgrade_cooldown_hours)) ? Math.round(Number(d.upgrade_cooldown_hours)) : base.defaults.upgrade_cooldown_hours
  form.defaults.old_file_action = d.old_file_action || base.defaults.old_file_action

  const mb = d.upgrade_min_bytes_mb || base.defaults.upgrade_min_bytes_mb
  form.defaults.upgrade_min_bytes_mb['4k_tv'] = Math.round(Number(mb['4k_tv'] ?? base.defaults.upgrade_min_bytes_mb['4k_tv']))
  form.defaults.upgrade_min_bytes_mb['4k_movie'] = Math.round(Number(mb['4k_movie'] ?? base.defaults.upgrade_min_bytes_mb['4k_movie']))
  form.defaults.upgrade_min_bytes_mb['1080p_tv'] = Math.round(Number(mb['1080p_tv'] ?? base.defaults.upgrade_min_bytes_mb['1080p_tv']))
  form.defaults.upgrade_min_bytes_mb['1080p_movie'] = Math.round(Number(mb['1080p_movie'] ?? base.defaults.upgrade_min_bytes_mb['1080p_movie']))

  const maxGb = d.max_file_size_gb || base.defaults.max_file_size_gb
  form.defaults.max_file_size_gb.tv = Number(maxGb.tv ?? 0)
  form.defaults.max_file_size_gb.movie = Number(maxGb.movie ?? 0)

  const profs = cfg.profiles || base.profiles
  for (const key of ['tv', 'movie', 'anime', 'variety'] as DramaQualityProfileKey[]) {
    const src = profs[key] || base.profiles[key]
    const dst = form.profiles[key]
    dst.enabled = Boolean(src.enabled)
    dst.mode = src.mode || base.profiles[key].mode
    dst.target_quality = src.target_quality || base.profiles[key].target_quality
    dst.wait_max_hours = Number.isFinite(Number(src.wait_max_hours)) ? Math.round(Number(src.wait_max_hours)) : base.profiles[key].wait_max_hours
    dst.wait_cutoff_time = typeof src.wait_cutoff_time === 'string' ? src.wait_cutoff_time : base.profiles[key].wait_cutoff_time
    dst.cutoff_quality = src.cutoff_quality || base.profiles[key].cutoff_quality
  }
}

function isProfileEffectiveUnderScope(key: DramaQualityProfileKey): { active: boolean; text: string } {
  if (!form.enabled) return { active: false, text: '总开关关闭' }
  if (form.scope === 'tv_only') {
    if (key === 'movie') return { active: false, text: '作用域排除' }
    if (key === 'tv') return { active: true, text: '作用域生效' }
    return form.profiles[key].enabled ? { active: true, text: '已启用' } : { active: false, text: '分档关闭' }
  }
  if (form.scope === 'movie_only') {
    return key === 'movie' ? { active: true, text: '作用域生效' } : { active: false, text: '作用域排除' }
  }
  if (form.scope === 'all') {
    if (key === 'tv' || key === 'movie') return { active: true, text: '作用域生效' }
    return form.profiles[key].enabled ? { active: true, text: '已启用' } : { active: false, text: '分档关闭' }
  }
  return form.profiles[key].enabled ? { active: true, text: '已启用' } : { active: false, text: '分档关闭' }
}

function toStrictInt(raw: unknown, fallback: number, min: number, max: number): number {
  if (raw === '' || raw === null || raw === undefined) return fallback
  const n = Number(raw)
  if (!Number.isFinite(n)) return fallback
  const iv = Math.round(n)
  return Math.max(min, Math.min(max, iv))
}

function toStrictFloat(raw: unknown, fallback: number, min: number, max: number): number {
  if (raw === '' || raw === null || raw === undefined) return fallback
  const n = Number(raw)
  if (!Number.isFinite(n)) return fallback
  const clamped = Math.max(min, Math.min(max, n))
  return Math.round(clamped * 1000) / 1000
}

function validateCutoffTime(val: string, label: string): string | null {
  const trimmed = String(val ?? '').trim()
  if (trimmed === '') return ''
  if (!CUTOFF_TIME_RE.test(trimmed)) {
    toast.error(`${label}时间格式无效，请填写 HH:MM（如 19:30）或留空`)
    return null
  }
  return trimmed
}

async function loadPolicy() {
  if (!canRead.value) return
  loading.value = true
  loadError.value = ''
  try {
    const data = await fetchDramaQualityPolicy()
    serverSnapshot.value = deepClone(data)
    applyConfigToForm(data)
  } catch (err) {
    loadError.value = extractErrorMessage(err, '读取全局画质策略失败')
    toast.error(loadError.value)
  } finally {
    loading.value = false
  }
}

function resetToServer() {
  if (!serverSnapshot.value) return
  applyConfigToForm(serverSnapshot.value)
  toast.info('已恢复为当前服务端已保存的配置')
}

async function savePolicy() {
  if (!canWrite.value || saving.value) return
  const base = serverSnapshot.value ? deepClone(serverSnapshot.value) : makeDefaultConfig()

  const nextProfiles = {} as Record<DramaQualityProfileKey, DramaQualityProfileConfig>
  for (const meta of PROFILE_META) {
    const src = form.profiles[meta.key]
    const prev = base.profiles[meta.key]
    const cutoffTime = validateCutoffTime(src.wait_cutoff_time, `${meta.label} 黄金截止时刻`)
    if (cutoffTime === null) return
    nextProfiles[meta.key] = {
      ...prev,
      enabled: Boolean(src.enabled),
      mode: src.mode,
      target_quality: src.target_quality,
      wait_max_hours: toStrictInt(src.wait_max_hours, prev.wait_max_hours, 0, 72),
      wait_cutoff_time: cutoffTime,
      cutoff_quality: src.cutoff_quality,
    }
  }

  const payload: DramaQualityPolicyConfig = {
    ...base,
    enabled: Boolean(form.enabled),
    scope: form.scope,
    defaults: {
      ...base.defaults,
      hdr_preference: form.defaults.hdr_preference,
      block_cam_ts: Boolean(form.defaults.block_cam_ts),
      upgrade_recent_days: toStrictInt(form.defaults.upgrade_recent_days, base.defaults.upgrade_recent_days, 0, 365),
      upgrade_min_size_ratio: toStrictFloat(form.defaults.upgrade_min_size_ratio, base.defaults.upgrade_min_size_ratio, 1.0, 5.0),
      upgrade_cooldown_hours: toStrictInt(form.defaults.upgrade_cooldown_hours, base.defaults.upgrade_cooldown_hours, 0, 168),
      old_file_action: form.defaults.old_file_action,
      upgrade_min_bytes_mb: {
        ...base.defaults.upgrade_min_bytes_mb,
        '4k_tv': toStrictInt(form.defaults.upgrade_min_bytes_mb['4k_tv'], base.defaults.upgrade_min_bytes_mb['4k_tv'], 0, 200000),
        '4k_movie': toStrictInt(form.defaults.upgrade_min_bytes_mb['4k_movie'], base.defaults.upgrade_min_bytes_mb['4k_movie'], 0, 200000),
        '1080p_tv': toStrictInt(form.defaults.upgrade_min_bytes_mb['1080p_tv'], base.defaults.upgrade_min_bytes_mb['1080p_tv'], 0, 200000),
        '1080p_movie': toStrictInt(form.defaults.upgrade_min_bytes_mb['1080p_movie'], base.defaults.upgrade_min_bytes_mb['1080p_movie'], 0, 200000),
      },
      max_file_size_gb: {
        ...base.defaults.max_file_size_gb,
        tv: toStrictFloat(form.defaults.max_file_size_gb.tv, base.defaults.max_file_size_gb.tv, 0, 500),
        movie: toStrictFloat(form.defaults.max_file_size_gb.movie, base.defaults.max_file_size_gb.movie, 0, 500),
      },
    },
    profiles: nextProfiles,
  }

  saving.value = true
  try {
    const saved = await updateDramaQualityPolicy(payload)
    serverSnapshot.value = deepClone(saved)
    applyConfigToForm(saved)
    toast.success('全局画质等待与洗版策略已保存生效')
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存画质策略失败'))
  } finally {
    saving.value = false
  }
}

const washActive = computed(() => isDramaWashActive(form))
const mismatchedOrganizeTasks = computed(() =>
  washActive.value ? findMismatchedWashOrganizeTasks(organizeTasks.value) : [],
)
const upgradeQualityTokenTasks = computed(() =>
  washActive.value ? findUpgradeTasksWithQualityTokens(organizeTasks.value) : [],
)

async function loadOrganizeTasksSafe() {
  if (!canRead.value) return
  try {
    organizeTasks.value = await fetchOrganizeTasks()
  } catch {
    // 静默忽略权限或网络抖动，不产生 toast 噪音
  }
}

async function handleAlignOrganizeTasks() {
  if (!canWrite.value || aligningTasks.value || !mismatchedOrganizeTasks.value.length) return
  aligningTasks.value = true
  try {
    const targets = [...mismatchedOrganizeTasks.value]
    await Promise.all(targets.map((t) => updateOrganizeTask(t.id, buildUpgradeAlignPayload(t))))
    await loadOrganizeTasksSafe()
    toast.success(`已将 ${targets.length} 个监控整理任务一键升级为智能洗版`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '一键升级监控整理任务失败'))
  } finally {
    aligningTasks.value = false
  }
}

onMounted(() => {
  void loadPolicy()
  void loadOrganizeTasksSafe()
})
</script>

<template>
  <div class="space-y-4">
    <!-- 顶部主操作卡：总开关 + 生效作用域 + 通用画质过滤 -->
    <div class="glass-panel p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="min-w-[min(12.5rem,100%)] flex-1">
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">追剧与电影画质等待 / 自动洗版策略</h3>
            <Badge v-if="!canWrite" variant="outline" class="text-[10px]">只读权限</Badge>
            <Badge :variant="form.enabled ? 'default' : 'outline'" class="text-[10px]">
              {{ form.enabled ? '策略已启用' : '默认关闭（极速直存）' }}
            </Badge>
          </div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            新集首发低画质时可先挂起等待至黄金观影时刻再兜底转存，或在后续发现真 4K 时自动洗版并安全回收旧版（默认关闭，对存量任务零影响）。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            class="h-8 gap-1 text-xs"
            :disabled="!canWrite || loading || saving || !serverSnapshot"
            @click="resetToServer"
          >
            <RotateCcw class="h-3.5 w-3.5" />
            还原
          </Button>
          <Button
            size="sm"
            class="h-8 gap-1 text-xs"
            :disabled="!canWrite || loading || saving || !serverSnapshot"
            @click="savePolicy"
          >
            <Loader2 v-if="saving" class="h-3.5 w-3.5 animate-spin" />
            <Save v-else class="h-3.5 w-3.5" />
            保存画质策略
          </Button>
        </div>
      </div>

      <div v-if="loading" class="flex items-center gap-2 py-6 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" />
        正在加载画质策略配置...
      </div>

      <template v-else>
        <div v-if="loadError" class="rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-600 dark:text-rose-300">
          {{ loadError }}
        </div>

        <!-- 全局开关 + 作用域 -->
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div class="flex items-start justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] p-3.5">
            <div class="min-w-0 text-xs">
              <div class="font-semibold text-[hsl(var(--foreground))]">启用全局画质等待与洗版引擎</div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                关闭时所有跟随全局的任务保持原样极速直存；仍可在单任务编辑弹窗中单独覆写。
              </p>
            </div>
            <ToggleSwitch v-model="form.enabled" :disabled="!canWrite" />
          </div>

          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-3.5 space-y-1.5">
            <label class="block text-xs">
              <span class="font-semibold text-[hsl(var(--foreground))]">全局生效范围</span>
              <select
                v-model="form.scope"
                :disabled="!canWrite"
                class="mt-1.5 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs disabled:opacity-60"
              >
                <option v-for="opt in SCOPE_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              {{ SCOPE_OPTIONS.find((x) => x.value === form.scope)?.desc }}
            </p>
          </div>
        </div>

        <!-- 跨分档高频通用策略（顶部平铺） -->
        <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
          <label class="block rounded-xl border border-[hsl(var(--border))] p-3 text-xs">
            <span class="font-medium text-[hsl(var(--foreground))]">HDR / 杜比视界偏好</span>
            <select
              v-model="form.defaults.hdr_preference"
              :disabled="!canWrite"
              class="mt-1.5 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs disabled:opacity-60"
            >
              <option v-for="opt in HDR_OPTIONS" :key="opt.value" :value="opt.value">
                {{ opt.label }}
              </option>
            </select>
          </label>

          <label class="block rounded-xl border border-[hsl(var(--border))] p-3 text-xs">
            <span class="font-medium text-[hsl(var(--foreground))]">洗版后旧文件处理方式</span>
            <select
              v-model="form.defaults.old_file_action"
              :disabled="!canWrite"
              class="mt-1.5 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs disabled:opacity-60"
            >
              <option v-for="opt in OLD_ACTION_OPTIONS" :key="opt.value" :value="opt.value">
                {{ opt.label }}
              </option>
            </select>
          </label>

          <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] p-3">
            <div class="min-w-0 text-xs">
              <div class="font-medium text-[hsl(var(--foreground))]">自动拦截枪版 / TS 盗摄源</div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                拦截 HDCAM/TC/TS/抢先枪版，自动放行正规片源与 [TC] 繁体字幕。
              </p>
            </div>
            <ToggleSwitch v-model="form.defaults.block_cam_ts" :disabled="!canWrite" />
          </div>
        </div>
      </template>
    </div>

    <!-- 追剧洗版 ↔ 监控整理联动体检提示 -->
    <div
      v-if="!loading && mismatchedOrganizeTasks.length"
      data-testid="drama-wash-linkage-notice"
      class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-900 dark:text-amber-200"
    >
      <div class="flex min-w-[min(14rem,100%)] flex-1 items-start gap-2">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div class="space-y-0.5 leading-relaxed">
          <div class="font-semibold">
            检测到 {{ mismatchedOrganizeTasks.length }} 个监控整理目录尚未开启「智能洗版」，可能导致洗版高画质版本被跳过或误判冲突
          </div>
          <p class="text-[11px] opacity-90">
            涉及任务：{{ mismatchedOrganizeTasks.map((t) => t.name).join('、') }}（已跳过刻意配置「共存 / 覆盖」的任务）。
          </p>
        </div>
      </div>
      <Button
        v-if="canWrite"
        size="sm"
        class="h-8 shrink-0 rounded-xl bg-amber-600 px-3 text-xs text-white hover:bg-amber-700"
        :disabled="aligningTasks"
        @click="handleAlignOrganizeTasks"
      >
        <Loader2 v-if="aligningTasks" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
        <Sparkles v-else class="mr-1.5 h-3.5 w-3.5" />
        {{ aligningTasks ? '升级中...' : '一键升级为智能洗版' }}
      </Button>
    </div>

    <div
      v-if="!loading && form.enabled"
      data-testid="drama-wash-cross-format-note"
      class="rounded-xl border border-emerald-500/25 bg-emerald-500/[0.06] px-3.5 py-2 text-[11px] leading-relaxed text-emerald-900 dark:text-emerald-200"
    >
      跨封装与版本槽位保护已就绪：同集换源异命名与 <code>.mp4 ↔ .mkv</code> 跨格式洗版将原地更新 <code>.strm</code> 保留播放器观看进度，并自动清理旧版媒体信息缓存；特别篇（S00）、不同剪辑版、分盘（CD1/CD2）与衍生加更版严格隔离不误洗。
    </div>

    <div
      v-if="!loading && upgradeQualityTokenTasks.length"
      data-testid="drama-wash-quality-token-tip"
      class="rounded-xl border border-sky-500/30 bg-sky-500/[0.07] px-3.5 py-2 text-[11px] leading-relaxed text-sky-900 dark:text-sky-200"
    >
      提示：已开启智能洗版的监控任务「{{ upgradeQualityTokenTasks.map((t) => t.name).join('、') }}」在文件名模板中嵌入了画质/编码变量（如 <code>{resolution}</code> / <code>{quality}</code>），不同清晰度将生成不同文件名；如需自动覆盖替换旧版，建议使用默认精简命名模板。
    </div>

    <!-- 中层：按 4 个内容分档独立配置（profiles.tv / movie / anime / variety） -->
    <div v-if="!loading" class="glass-panel p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="min-w-[min(12.5rem,100%)]">
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))] inline-flex items-center gap-1.5">
            <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
            内容分档策略（电视剧 / 电影 / 动漫 / 综艺）
          </h3>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            系统依据 TMDB 类型与流派零猜测自动匹配分档；每档独立控制等待模式、目标画质、封顶画质与最晚兜底时刻。
          </p>
        </div>
      </div>

      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div
          v-for="meta in PROFILE_META"
          :key="meta.key"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.45)] p-3.5 space-y-3"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="min-w-[min(10rem,100%)] flex-1">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ meta.label }}</span>
                <Badge
                  variant="outline"
                  class="text-[10px]"
                  :class="
                    isProfileEffectiveUnderScope(meta.key).active
                      ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                      : 'text-[hsl(var(--muted-foreground))]'
                  "
                >
                  {{ isProfileEffectiveUnderScope(meta.key).text }}
                </Badge>
              </div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">{{ meta.hint }}</p>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">分档开关</span>
              <ToggleSwitch v-model="form.profiles[meta.key].enabled" :disabled="!canWrite" />
            </div>
          </div>

          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <label class="block text-xs sm:col-span-2">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">转存与洗版模式</span>
              <select
                v-model="form.profiles[meta.key].mode"
                :disabled="!canWrite"
                class="mt-1 h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs disabled:opacity-60"
              >
                <option v-for="opt in MODE_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>

            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">目标画质</span>
              <select
                v-model="form.profiles[meta.key].target_quality"
                :disabled="!canWrite"
                class="mt-1 h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs disabled:opacity-60"
              >
                <option v-for="opt in QUALITY_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>

            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">洗版封顶画质</span>
              <select
                v-model="form.profiles[meta.key].cutoff_quality"
                :disabled="!canWrite"
                class="mt-1 h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs disabled:opacity-60"
              >
                <option v-for="opt in QUALITY_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>

            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">最长等待（0–72 小时）</span>
              <Input
                v-model.number="form.profiles[meta.key].wait_max_hours"
                type="number"
                min="0"
                max="72"
                step="1"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>

            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">黄金兜底时刻（HH:MM 或留空）</span>
              <Input
                v-model="form.profiles[meta.key].wait_cutoff_time"
                type="text"
                placeholder="如 19:30（留空不限时刻）"
                :disabled="!canWrite"
                class="mt-1 h-8 font-mono text-xs"
              />
            </label>
          </div>
        </div>
      </div>
    </div>

    <!-- 底层：四道防假 4K / 防互洗安全护栏高级参数（默认折叠） -->
    <div v-if="!loading" class="glass-panel overflow-hidden">
      <button
        type="button"
        class="flex w-full flex-wrap items-center justify-between gap-2 px-4 py-3 text-left text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="showGuardrails = !showGuardrails"
      >
        <span class="inline-flex items-center gap-2 min-w-[min(12.5rem,100%)]">
          <ShieldCheck class="h-4 w-4 text-emerald-600 dark:text-emerald-400 shrink-0" />
          四道自动洗版安全护栏与体积上限（防假 4K / 防互洗 / 冷却期，普通用户使用默认值即可）
        </span>
        <ChevronDown
          class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform shrink-0"
          :class="showGuardrails ? 'rotate-180' : ''"
        />
      </button>

      <div v-if="showGuardrails" class="border-t border-[hsl(var(--border))] p-4 space-y-4">
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <label class="block text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">近期入库洗版窗口（天，0=不限）</span>
            <Input
              v-model.number="form.defaults.upgrade_recent_days"
              type="number"
              min="0"
              max="365"
              step="1"
              :disabled="!canWrite"
              class="mt-1 h-8 text-xs"
            />
          </label>

          <label class="block text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">洗版最小体积倍率（1.0–5.0）</span>
            <Input
              v-model.number="form.defaults.upgrade_min_size_ratio"
              type="number"
              min="1"
              max="5"
              step="0.05"
              :disabled="!canWrite"
              class="mt-1 h-8 text-xs"
            />
          </label>

          <label class="block text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">单集洗版冷却期（0–168 小时）</span>
            <Input
              v-model.number="form.defaults.upgrade_cooldown_hours"
              type="number"
              min="0"
              max="168"
              step="1"
              :disabled="!canWrite"
              class="mt-1 h-8 text-xs"
            />
          </label>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3 space-y-2.5">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">防假 4K / 低码率最小体积下限（MiB，整数）</div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">4K 剧集下限 (MiB)</span>
              <Input
                v-model.number="form.defaults.upgrade_min_bytes_mb['4k_tv']"
                type="number"
                min="0"
                max="200000"
                step="50"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>
            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">4K 电影下限 (MiB)</span>
              <Input
                v-model.number="form.defaults.upgrade_min_bytes_mb['4k_movie']"
                type="number"
                min="0"
                max="200000"
                step="100"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>
            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">1080p 剧集下限 (MiB)</span>
              <Input
                v-model.number="form.defaults.upgrade_min_bytes_mb['1080p_tv']"
                type="number"
                min="0"
                max="200000"
                step="50"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>
            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">1080p 电影下限 (MiB)</span>
              <Input
                v-model.number="form.defaults.upgrade_min_bytes_mb['1080p_movie']"
                type="number"
                min="0"
                max="200000"
                step="100"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3 space-y-2.5">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">单文件体积硬上限（GiB，0 表示不限制）</div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">剧集单集体积上限 (GiB)</span>
              <Input
                v-model.number="form.defaults.max_file_size_gb.tv"
                type="number"
                min="0"
                max="500"
                step="0.5"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>
            <label class="block text-xs">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">电影单片体积上限 (GiB)</span>
              <Input
                v-model.number="form.defaults.max_file_size_gb.movie"
                type="number"
                min="0"
                max="500"
                step="1"
                :disabled="!canWrite"
                class="mt-1 h-8 text-xs"
              />
            </label>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
