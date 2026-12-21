<script setup lang="ts">
import { driveTypeLabel } from '@/utils/driveType'
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Bot, Clock, Play, RefreshCw, Save, ShieldCheck, Zap } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  fetchCasAutomationStatus,
  runCasAutomationNow,
  updateCasAutomationConfig,
  type CasAutomationConfig,
  type CasAutomationRuntime,
} from '@/api/webdav'
import { useLicensePolicy } from '@/composables/useLicensePolicy'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import type { DL302SupportedAccount } from '@/types/dl302'
import { useDl302Context } from './useDl302State'
import { CAS_ZERO_TRAFFIC_SUMMARY } from './dl302Guides'

type CasAccountItem = DL302SupportedAccount & {
  supports_cas_source?: boolean
  supports_cas_target?: boolean
}
type TargetMode = 'auto' | 'whitelist'
type CasAutoForm = CasAutomationConfig & { target_account_mode: TargetMode }

const { canWrite, drivers, casEngine } = useDl302Context()
const { toast } = useToast()
const router = useRouter()
const { isPro } = useLicensePolicy()
const canEditCasAuto = computed(() => canWrite.value && isPro.value)

const flatAccounts = computed<CasAccountItem[]>(() => (drivers.value || []).flatMap((g) => (g.accounts || []) as CasAccountItem[]))
const supportedRapidDrives = computed<string[]>(() => casEngine.value?.supported_rapid_drives ?? [])

function isRapidTargetSupported(acc: CasAccountItem): boolean {
  if (
    acc.supports_cas_target === false ||
    acc.supports_cas === false ||
    acc.supports_302 === false ||
    acc.credential_mode === 'tv_only'
  ) {
    return false
  }
  if (casEngine.value) {
    if (!casEngine.value.native_enabled) return false
    return supportedRapidDrives.value.includes(acc.drive_type)
  }
  return true
}

function rapidTargetHint(acc: CasAccountItem): string {
  if (casEngine.value && !casEngine.value.native_enabled) {
    return 'CAS 核心引擎离线或处于开源壳模式，暂不支持作为秒传目标'
  }
  if (acc.supports_cas === false || acc.supports_302 === false || acc.credential_mode === 'tv_only') {
    return '缺少网页 Cookie（TV 模式），不支持作为秒传目标'
  }
  if ((casEngine.value && !supportedRapidDrives.value.includes(acc.drive_type)) || acc.supports_cas_target === false) {
    return `${driveTypeLabel(acc.drive_type)} 暂不支持作为当前引擎的秒传目标盘（当前支持：${supportedRapidDrives.value.map(driveTypeLabel).join(' / ') || '无'}）`
  }
  return `选择 ${acc.account_name} (${driveTypeLabel(acc.drive_type)}) 作为自动秒传备源目标`
}

function formatTs(raw: string | null | undefined): string {
  const dt = parseServerDate(raw)
  return dt ? dt.toLocaleString('zh-CN', { hour12: false }) : ''
}

function errMsg(err: any, fallback: string): string {
  return err?.response?.data?.message || err?.response?.data?.detail || err?.message || fallback
}

const loading = ref(false)
const statusLoaded = ref(false)
const saving = ref(false)
const runningNow = ref(false)

const form = reactive<CasAutoForm>({
  enabled: false,
  event_trigger_enabled: false,
  debounce_seconds: 60,
  schedule_enabled: false,
  schedule_hour: 3,
  schedule_minute: 30,
  fast_compute_only: true,
  max_files_per_run: 20,
  max_bytes_per_run_gb: 50,
  quiet_window_enabled: false,
  quiet_window_start: '01:00',
  quiet_window_end: '06:30',
  account_ids: [],
  target_account_mode: 'auto',
  target_account_ids: [],
})

const runtime = ref<CasAutomationRuntime | null>(null)
const supportedTargetIds = computed(() => {
  if (!casEngine.value?.native_enabled || !flatAccounts.value.length) return null
  return new Set(flatAccounts.value.filter(isRapidTargetSupported).map((acc) => acc.account_id))
})
const isTargetAvailable = (id: number) => supportedTargetIds.value?.has(id) ?? true
const filteredTargetIds = computed(() =>
  form.target_account_mode === 'auto' ? [] : form.target_account_ids.filter(isTargetAvailable),
)
const targetsPaused = computed(() => form.target_account_mode === 'whitelist' && !filteredTargetIds.value.length)
const savedTargets = ref<{ mode: TargetMode; ids: number[] }>()
const savedTargetsInvalid = computed(() =>
  savedTargets.value?.mode === 'whitelist' && !savedTargets.value.ids.some(isTargetAvailable),
)
const targetsChanged = computed(() => {
  const saved = savedTargets.value
  return saved && (saved.mode !== form.target_account_mode ||
    saved.ids.length !== filteredTargetIds.value.length || saved.ids.some(id => !filteredTargetIds.value.includes(id)))
})

function applyStatus(cfg: CasAutomationConfig & { target_account_mode?: TargetMode }, rt: CasAutomationRuntime) {
  const ids = cfg.target_account_ids ?? []
  Object.assign(form, cfg, {
    target_account_mode: cfg.target_account_mode ?? (ids.length ? 'whitelist' : 'auto'),
    target_account_ids: [...ids],
  })
  savedTargets.value = { mode: form.target_account_mode, ids: [...ids] }
  runtime.value = rt
}

async function loadStatus() {
  loading.value = true
  try {
    const res = await fetchCasAutomationStatus()
    applyStatus(res.config, res.runtime)
    statusLoaded.value = true
  } catch (err) {
    toast.error(errMsg(err, '加载 CAS 自动化配置失败'))
  } finally {
    loading.value = false
  }
}

function toggleId(list: number[], id: number) {
  const idx = list.indexOf(id)
  if (idx >= 0) list.splice(idx, 1)
  else list.push(id)
}

function toggleTargetId(acc: CasAccountItem) {
  if (!isRapidTargetSupported(acc)) return
  toggleId(form.target_account_ids, acc.account_id)
}

async function handleSave() {
  if (!canEditCasAuto.value || !statusLoaded.value || saving.value || loading.value || runningNow.value) return
  if (targetsPaused.value && savedTargets.value?.mode === 'auto') {
    toast.error('请先勾选要写入的目标账号，再保存白名单')
    return
  }
  saving.value = true
  try {
    const payload: CasAutoForm = {
      ...form,
      target_account_ids: filteredTargetIds.value,
      debounce_seconds: Number(form.debounce_seconds) || 60,
      schedule_hour: Number(form.schedule_hour) || 0,
      schedule_minute: Number(form.schedule_minute) || 0,
      max_files_per_run: Number(form.max_files_per_run) || 20,
      max_bytes_per_run_gb: Number(form.max_bytes_per_run_gb) || 50,
    }
    const res = await updateCasAutomationConfig(payload)
    applyStatus(res.config, res.runtime)
    if (form.target_account_mode !== payload.target_account_mode) {
      toast.error('目标选择方式未生效，请刷新后检查自动化配置')
      return
    }
    toast.success('CAS 自动化配置已保存并热生效')
  } catch (err) {
    toast.error(errMsg(err, '保存 CAS 自动化配置失败'))
  } finally {
    saving.value = false
  }
}

async function handleRunNow() {
  if (!canEditCasAuto.value || runningNow.value || saving.value || loading.value || targetsChanged.value || targetsPaused.value) return
  runningNow.value = true
  try {
    const res = await runCasAutomationNow({ force_ignore_quiet: true })
    toast.success(res.summary || '已触发 CAS 自动化增量补漏')
    await loadStatus()
  } catch (err) {
    toast.error(errMsg(err, '执行 CAS 增量补漏失败'))
  } finally {
    runningNow.value = false
  }
}

onMounted(() => {
  void loadStatus()
})
</script>

<template>
  <SettingCard
    title="CAS 自动化增量任务（入库合并等待 + 夜间补漏）"
    description="默认关闭；支持追剧/整理/同步后 60 秒合并等待并增量生成 .cas（可选自动秒传备源至 189/139），及夜间低峰定时补漏，内置 4 道防风控护栏。"
    :icon="Bot"
  >
    <template #actions>
      <div class="flex flex-wrap items-center gap-2">
        <span class="rounded-full border border-[#E5B869]/60 bg-[#E5B869]/15 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-[#E5B869]">Pro</span>
        <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="loading" @click="loadStatus">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
        <Button
          v-if="canWrite"
          variant="outline"
          size="sm"
          class="h-8 text-xs"
          :disabled="!canEditCasAuto || runningNow || saving || loading || targetsPaused || targetsChanged"
          @click="handleRunNow"
        >
          <Play class="mr-1 h-3.5 w-3.5" />
          {{ runningNow ? '检查中...' : '立即增量补漏' }}
        </Button>
        <Button v-if="canWrite" size="sm" class="h-8 text-xs" :disabled="!canEditCasAuto || saving || !statusLoaded" @click="handleSave">
          <Save class="mr-1 h-3.5 w-3.5" />
          {{ saving ? '保存中...' : '保存自动化配置' }}
        </Button>
      </div>
    </template>

    <div class="space-y-4">
      <div v-if="!isPro" class="flex flex-wrap items-center gap-3 rounded-xl border border-[#E5B869]/40 bg-amber-500/[0.06] px-3.5 py-2.5 text-xs text-amber-900 dark:text-amber-200">
        <p class="min-w-48 flex-1 leading-relaxed">入库自动生成与夜间定时补漏需要 Pro。标准版仍可手动生成 .cas 清单、进行单文件秒传试算，以及管理和恢复已有资产。</p>
        <Button size="sm" variant="outline" class="border-[#E5B869]/60 text-xs" @click="router.push({ path: '/settings', query: { section: 'license' } })">
          前往激活 Pro
        </Button>
      </div>

      <!-- 总开关与双模式 -->
      <div class="grid gap-3 md:grid-cols-3">
        <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
          <div class="min-w-0">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">启用 CAS 自动化总开关</div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">关闭时不响应事件也不跑定时补漏</p>
          </div>
          <ToggleSwitch v-model="form.enabled" :disabled="!canEditCasAuto" />
        </div>

        <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
          <div class="min-w-0">
            <div class="flex items-center gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <Zap class="h-3.5 w-3.5 text-amber-500" />
              模式 A · 入库事件自动增量
            </div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">追剧/整理/同步后自动合并触发</p>
          </div>
          <ToggleSwitch v-model="form.event_trigger_enabled" :disabled="!canEditCasAuto || !form.enabled" />
        </div>

        <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
          <div class="min-w-0">
            <div class="flex items-center gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <Clock class="h-3.5 w-3.5 text-sky-500" />
              模式 B · 夜间低峰定时补漏
            </div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">每日定时扫描缺失 .cas（同步至调度日历）</p>
          </div>
          <ToggleSwitch v-model="form.schedule_enabled" :disabled="!canEditCasAuto || !form.enabled" />
        </div>
      </div>

      <!-- 4 道防风控护栏 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-3">
        <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
          <ShieldCheck class="h-4 w-4 text-emerald-500" />
          4 道防风控护栏（含写协调锁自动避让）
        </div>

        <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <div class="space-y-1">
            <label class="field-label mb-0">合并等待秒数（10~600 秒）</label>
            <Input v-model.number="form.debounce_seconds" type="number" min="10" max="600" :disabled="!canEditCasAuto" />
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">每日补漏时间（北京时间）</label>
            <div class="flex items-center gap-1.5">
              <Input v-model.number="form.schedule_hour" type="number" min="0" max="23" class="w-20" :disabled="!canEditCasAuto" />
              <span class="text-xs text-[hsl(var(--muted-foreground))]">:</span>
              <Input v-model.number="form.schedule_minute" type="number" min="0" max="59" class="w-20" :disabled="!canEditCasAuto" />
            </div>
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">单轮最多文件数（超额顺延）</label>
            <Input v-model.number="form.max_files_per_run" type="number" min="1" max="500" :disabled="!canEditCasAuto" />
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">单轮体积预算（GB）</label>
            <Input v-model.number="form.max_bytes_per_run_gb" type="number" min="1" max="1000" :disabled="!canEditCasAuto" />
          </div>
        </div>

        <div class="grid gap-3 md:grid-cols-2">
          <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
            <div>
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">纯零流量模式（仅用已有指纹）</div>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                推荐开启：仅用本地指纹缓存或源盘自带哈希执行零流量秒传，绝不整片下载；若当前部署模式为「云服务器 · 小带宽纯 302」，无论此开关是否关闭均会自动锁定零流量秒传保护
              </p>
            </div>
            <ToggleSwitch v-model="form.fast_compute_only" :disabled="!canEditCasAuto" />
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
            <div class="min-w-0">
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">流式算哈希低峰时间窗</div>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">窗外自动切回纯零流量模式，避免白天抢占带宽</p>
            </div>
            <div class="flex items-center gap-2">
              <Input v-model="form.quiet_window_start" placeholder="01:00" class="h-8 w-20 text-xs" :disabled="!canEditCasAuto || !form.quiet_window_enabled" />
              <span class="text-xs text-[hsl(var(--muted-foreground))]">~</span>
              <Input v-model="form.quiet_window_end" placeholder="06:30" class="h-8 w-20 text-xs" :disabled="!canEditCasAuto || !form.quiet_window_enabled" />
              <ToggleSwitch v-model="form.quiet_window_enabled" :disabled="!canEditCasAuto" />
            </div>
          </div>
        </div>
      </div>

      <!-- 源账号与秒传备源目标限定 -->
      <div v-if="flatAccounts.length || form.target_account_mode === 'whitelist'" class="grid gap-3 md:grid-cols-2">
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] p-3 space-y-2">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
            自动生成源账号（不选则覆盖全部已配 STRM 目录账号）
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="d in flatAccounts"
              :key="`src-${d.account_id}`"
              type="button"
              class="rounded-lg border px-2.5 py-1 text-xs transition cursor-pointer"
              :class="
                form.account_ids.includes(d.account_id)
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-semibold text-[hsl(var(--foreground))]'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              :disabled="!canEditCasAuto"
              @click="toggleId(form.account_ids, d.account_id)"
            >
              {{ d.account_name }}（{{ driveTypeLabel(d.drive_type) }}）
            </button>
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] p-3 space-y-2">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
            自动秒传的目标账号
          </div>
          <div class="flex flex-wrap gap-x-4 gap-y-2 text-xs">
            <label class="flex items-center gap-1.5">
              <input v-model="form.target_account_mode" type="radio" value="auto" :disabled="!canEditCasAuto" />
              自动选择所有支持秒传的账号
            </label>
            <label class="flex items-center gap-1.5">
              <input v-model="form.target_account_mode" type="radio" value="whitelist" :disabled="!canEditCasAuto" />
              只写入指定账号（白名单）
            </label>
          </div>
          <p v-if="targetsPaused && savedTargetsInvalid" role="status" class="text-xs leading-relaxed text-amber-700 dark:text-amber-300">
            原指定目标账号已失效，已暂停自动写入，请重新勾选目标账号或改回自动选择。
          </p>
          <p v-else-if="targetsChanged" role="status" class="text-xs text-amber-700 dark:text-amber-300">
            {{ targetsPaused && savedTargets?.mode === 'auto' ? '请勾选目标账号后保存。' :
              targetsPaused ? '保存后将暂停自动写入。' : '目标账号有变更，请先保存再补漏。' }}
          </p>
          <div v-if="form.target_account_mode === 'whitelist'" class="flex flex-wrap gap-1.5">
            <button
              v-for="d in flatAccounts"
              :key="`dst-${d.account_id}`"
              type="button"
              class="rounded-lg border px-2.5 py-1 text-xs transition"
              :class="
                !isRapidTargetSupported(d)
                  ? 'cursor-not-allowed border-[hsl(var(--border)/0.6)] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] opacity-55'
                  : form.target_account_ids.includes(d.account_id)
                    ? 'cursor-pointer border-emerald-500 bg-emerald-500/12 font-semibold text-emerald-700 dark:text-emerald-300'
                    : 'cursor-pointer border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              :disabled="!canEditCasAuto || !isRapidTargetSupported(d)"
              :aria-pressed="form.target_account_ids.includes(d.account_id)"
              :title="rapidTargetHint(d)"
              @click="toggleTargetId(d)"
            >
              {{ d.account_name }}（{{ driveTypeLabel(d.drive_type) }}）<span v-if="!isRapidTargetSupported(d)" class="ml-1 text-[10px]">· 不支持秒传</span>
            </button>
          </div>
          <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
            当前引擎支持秒传目标盘：{{ supportedRapidDrives.length ? supportedRapidDrives.map(driveTypeLabel).join(' / ') : (casEngine ? '当前引擎离线或未开启秒传' : '加载中...') }}
          </p>
          <p data-testid="cas-zero-traffic-summary" class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            {{ CAS_ZERO_TRAFFIC_SUMMARY }}
          </p>
        </div>
      </div>

      <!-- 最近运行态与合并等待队列 -->
      <div
        v-if="runtime && (runtime.last_summary || runtime.pending_debounce.length)"
        class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))] space-y-1"
      >
        <div v-if="runtime.last_summary" class="text-[hsl(var(--foreground))]">
          最近执行：{{ runtime.last_summary }}
          <span v-if="runtime.last_run_at" class="ml-2 text-[11px] text-[hsl(var(--muted-foreground))]">
            ({{ formatTs(runtime.last_run_at) }})
          </span>
        </div>
        <div v-if="runtime.pending_debounce.length" class="text-amber-600 dark:text-amber-300">
          合并等待排队中：{{ runtime.pending_debounce.length }} 个账号正在等待批量触发
        </div>
      </div>
    </div>
  </SettingCard>
</template>
