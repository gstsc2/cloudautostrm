<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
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
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import { useDl302Context } from './useDl302State'

const { canWrite, drivers } = useDl302Context()
const { toast } = useToast()

const flatAccounts = computed(() => (drivers.value || []).flatMap((g) => g.accounts || []))

function formatTs(raw: string | null | undefined): string {
  const dt = parseServerDate(raw)
  return dt ? dt.toLocaleString('zh-CN', { hour12: false }) : ''
}

function errMsg(err: any, fallback: string): string {
  return err?.response?.data?.message || err?.response?.data?.detail || err?.message || fallback
}

const loading = ref(false)
const saving = ref(false)
const runningNow = ref(false)

const form = reactive<CasAutomationConfig>({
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
  target_account_ids: [],
})

const runtime = ref<CasAutomationRuntime | null>(null)

function applyStatus(cfg: CasAutomationConfig, rt: CasAutomationRuntime) {
  Object.assign(form, cfg)
  runtime.value = rt
}

async function loadStatus() {
  loading.value = true
  try {
    const res = await fetchCasAutomationStatus()
    applyStatus(res.config, res.runtime)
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

async function handleSave() {
  saving.value = true
  try {
    const res = await updateCasAutomationConfig({
      ...form,
      debounce_seconds: Number(form.debounce_seconds) || 60,
      schedule_hour: Number(form.schedule_hour) || 0,
      schedule_minute: Number(form.schedule_minute) || 0,
      max_files_per_run: Number(form.max_files_per_run) || 20,
      max_bytes_per_run_gb: Number(form.max_bytes_per_run_gb) || 50,
    })
    applyStatus(res.config, res.runtime)
    toast.success('CAS 自动化配置已保存并热生效')
  } catch (err) {
    toast.error(errMsg(err, '保存 CAS 自动化配置失败'))
  } finally {
    saving.value = false
  }
}

async function handleRunNow() {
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
    title="CAS 自动化增量任务（入库防抖 + 夜间补漏）"
    description="默认关闭；支持追剧/整理/同步后 60 秒防抖增量生成 .cas（可选自动秒传备源至 189/139），及夜间低峰定时补漏，内置 4 道防风控护栏。"
    :icon="Bot"
  >
    <template #actions>
      <div class="flex items-center gap-2">
        <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="loading" @click="loadStatus">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
        <Button
          v-if="canWrite"
          variant="outline"
          size="sm"
          class="h-8 text-xs"
          :disabled="runningNow"
          @click="handleRunNow"
        >
          <Play class="mr-1 h-3.5 w-3.5" />
          {{ runningNow ? '检查中...' : '立即增量补漏' }}
        </Button>
        <Button v-if="canWrite" size="sm" class="h-8 text-xs" :disabled="saving" @click="handleSave">
          <Save class="mr-1 h-3.5 w-3.5" />
          {{ saving ? '保存中...' : '保存自动化配置' }}
        </Button>
      </div>
    </template>

    <div class="space-y-4">
      <!-- 总开关与双模式 -->
      <div class="grid gap-3 md:grid-cols-3">
        <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
          <div class="min-w-0">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">启用 CAS 自动化总开关</div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">关闭时不响应事件也不跑定时补漏</p>
          </div>
          <ToggleSwitch v-model="form.enabled" :disabled="!canWrite" />
        </div>

        <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
          <div class="min-w-0">
            <div class="flex items-center gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <Zap class="h-3.5 w-3.5 text-amber-500" />
              模式 A · 入库事件防抖增量
            </div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">追剧/整理/同步后自动聚合触发</p>
          </div>
          <ToggleSwitch v-model="form.event_trigger_enabled" :disabled="!canWrite || !form.enabled" />
        </div>

        <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
          <div class="min-w-0">
            <div class="flex items-center gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <Clock class="h-3.5 w-3.5 text-sky-500" />
              模式 B · 夜间低峰定时补漏
            </div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">每日定时扫描缺失 .cas（同步至调度日历）</p>
          </div>
          <ToggleSwitch v-model="form.schedule_enabled" :disabled="!canWrite || !form.enabled" />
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
            <label class="field-label mb-0">防抖聚合秒数（10~600s）</label>
            <Input v-model.number="form.debounce_seconds" type="number" min="10" max="600" :disabled="!canWrite" />
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">每日补漏时间（北京时间）</label>
            <div class="flex items-center gap-1.5">
              <Input v-model.number="form.schedule_hour" type="number" min="0" max="23" class="w-20" :disabled="!canWrite" />
              <span class="text-xs text-[hsl(var(--muted-foreground))]">:</span>
              <Input v-model.number="form.schedule_minute" type="number" min="0" max="59" class="w-20" :disabled="!canWrite" />
            </div>
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">单轮最多文件数（超额顺延）</label>
            <Input v-model.number="form.max_files_per_run" type="number" min="1" max="500" :disabled="!canWrite" />
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">单轮体积预算（GB）</label>
            <Input v-model.number="form.max_bytes_per_run_gb" type="number" min="1" max="1000" :disabled="!canWrite" />
          </div>
        </div>

        <div class="grid gap-3 md:grid-cols-2">
          <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
            <div>
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">纯零流量模式（fast_compute_only）</div>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                推荐开启：仅命中本地哈希缓存时秒建 .cas，绝不拉流下载；关闭后才允许流式算哈希
              </p>
            </div>
            <ToggleSwitch v-model="form.fast_compute_only" :disabled="!canWrite" />
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
            <div class="min-w-0">
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">流式算哈希低峰时间窗</div>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">窗外自动切回纯零流量模式，避免白天抢占带宽</p>
            </div>
            <div class="flex items-center gap-2">
              <Input v-model="form.quiet_window_start" placeholder="01:00" class="h-8 w-20 text-xs" :disabled="!canWrite || !form.quiet_window_enabled" />
              <span class="text-xs text-[hsl(var(--muted-foreground))]">~</span>
              <Input v-model="form.quiet_window_end" placeholder="06:30" class="h-8 w-20 text-xs" :disabled="!canWrite || !form.quiet_window_enabled" />
              <ToggleSwitch v-model="form.quiet_window_enabled" :disabled="!canWrite" />
            </div>
          </div>
        </div>
      </div>

      <!-- 源账号与秒传备源目标限定 -->
      <div v-if="flatAccounts.length" class="grid gap-3 md:grid-cols-2">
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
              :disabled="!canWrite"
              @click="toggleId(form.account_ids, d.account_id)"
            >
              {{ d.account_name }} ({{ d.drive_type }})
            </button>
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] p-3 space-y-2">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
            限定自动秒传备源盘（如 189 / 139；不选则自动探测全部支持秒传盘）
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="d in flatAccounts"
              :key="`dst-${d.account_id}`"
              type="button"
              class="rounded-lg border px-2.5 py-1 text-xs transition cursor-pointer"
              :class="
                form.target_account_ids.includes(d.account_id)
                  ? 'border-emerald-500 bg-emerald-500/12 font-semibold text-emerald-700 dark:text-emerald-300'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              :disabled="!canWrite"
              @click="toggleId(form.target_account_ids, d.account_id)"
            >
              {{ d.account_name }} ({{ d.drive_type }})
            </button>
          </div>
        </div>
      </div>

      <!-- 最近运行态与防抖队列 -->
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
          防抖聚合排队中：{{ runtime.pending_debounce.length }} 个账号正在等待聚合触发
        </div>
      </div>
    </div>
  </SettingCard>
</template>
