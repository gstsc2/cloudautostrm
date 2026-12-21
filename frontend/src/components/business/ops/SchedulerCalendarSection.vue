<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { AlertTriangle, Clock, RefreshCw, ShieldCheck } from 'lucide-vue-next'
import { fetchSchedulerCalendar, type SchedulerCalendarResult } from '@/api/v218Ops'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { formatTime } from '@/lib/monitorOrganize'

const props = withDefaults(defineProps<{ hideRefresh?: boolean }>(), { hideRefresh: false })
const { toast } = useToast()
const loading = ref(false)
const hours = ref(24)
const lastRefreshedAt = ref('')
type CalendarJob = SchedulerCalendarResult['jobs'][number] & { trigger_label?: string; job_tier?: string }
const data = ref<(Omit<SchedulerCalendarResult, 'jobs'> & { jobs: CalendarJob[] }) | null>(null)

async function loadCalendar() {
  loading.value = true
  try {
    data.value = await fetchSchedulerCalendar(hours.value)
    lastRefreshedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    return true
  } catch {
    toast.error('加载调度日历失败')
  } finally {
    loading.value = false
  }
}

defineExpose({ refresh: loadCalendar, loading })

type HeatmapCell = SchedulerCalendarResult['hourly_heatmap'][number] & {
  heavy_fire_count?: number
  light_fire_count?: number
  heavy_max_per_minute?: number
}

function heatClass(cell: HeatmapCell) {
  const heavyCount = cell.heavy_fire_count ?? cell.fire_count
  if (cell.has_conflict) return 'bg-rose-500/85 text-white ring-1 ring-rose-400'
  if (heavyCount >= 12) return 'bg-amber-500/75 text-white'
  if (heavyCount >= 4) return 'bg-primary/65 text-primary-foreground'
  if (heavyCount > 0) return 'bg-primary/25 text-foreground'
  if (cell.fire_count > 0) return 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
  return 'bg-muted/60 text-muted-foreground'
}

function heatTooltip(cell: HeatmapCell) {
  if (cell.heavy_fire_count != null && cell.light_fire_count != null) {
    return `${cell.date_label} ${cell.hour_label} · 业务重任务 ${cell.heavy_fire_count} 次 · 轻巡检 ${cell.light_fire_count} 次 · 峰值 ${cell.max_per_minute}/分`
  }
  return `${cell.date_label} ${cell.hour_label} · 触发 ${cell.fire_count} 次 · 峰值 ${cell.max_per_minute}/分`
}

function jobTier(job: CalendarJob): 'light' | 'heavy' {
  return job.job_tier === 'light' ? 'light' : 'heavy'
}

// 兼容尚未返回 trigger_label 的旧服务。
function formatTriggerZh(raw: string) {
  if (raw === 'disabled') return '已停用'
  const interval = /^interval\[(?:(\d+) days?, )?(\d+):(\d+):(\d+)\]$/.exec(raw)
  if (interval) {
    const hours = Number(interval[1] || 0) * 24 + Number(interval[2])
    const minutes = Number(interval[3])
    const seconds = Number(interval[4])
    const parts = [hours && `${hours} 小时`, minutes && `${minutes} 分钟`, seconds && `${seconds} 秒`]
    return `每 ${parts.filter(Boolean).join(' ')}`
  }
  const expr = /^cron\[(.*)\]$/.exec(raw)?.[1]
  if (!expr) return raw
  let minute, hour, day, month, dow
  if (/^\w+='[^']*'(?:, *\w+='[^']*')*$/.test(expr)) {
    const fields = Object.fromEntries(Array.from(expr.matchAll(/(\w+)='([^']*)'/g), m => [m[1], m[2]]))
    if ((fields.year ?? '*') !== '*' || (fields.week ?? '*') !== '*' || (fields.second ?? '0') !== '0') return raw
    minute = fields.minute ?? '0'
    hour = fields.hour ?? (fields.minute ? '*' : '0')
    day = fields.day ?? '*'
    month = fields.month ?? '*'
    dow = fields.day_of_week ?? '*'
  } else {
    const fields = expr.trim().split(/\s+/)
    if (fields.length !== 5) return raw
    ;[minute, hour, day, month, dow] = fields
  }
  if (day !== '*' || month !== '*') return raw
  if (hour === '*' && dow === '*') {
    if (minute === '*') return '每分钟'
    const step = /^(?:\*|(\d+)-59)\/(\d+)$/.exec(minute)
    if (step) return `每 ${step[2]} 分钟` + (step[1] ? `（第 ${step[1]} 分起）` : '')
    if (/^\d+(,\d+)*$/.test(minute)) return `每小时第 ${minute.replace(/,/g, '、')} 分`
  }
  if (!/^\d+$/.test(hour) || !/^\d+$/.test(minute)) return raw
  const time = `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`
  if (dow === '*') return `每天 ${time}`
  const index = /^[0-6]$/.test(dow) ? Number(dow) : ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'].indexOf(dow)
  return index < 0 ? raw : `每周${'一二三四五六日'[index]} ${time}`
}

onMounted(() => void loadCalendar())
</script>

<template>
  <div class="space-y-6">
    <!-- 顶部控制栏 -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="text-xs text-[hsl(var(--muted-foreground))]">
        查看未来 {{ hours }} 小时全部定时任务（系统定时任务 / 追剧与探活）的触发密度、同分钟冲突告警与历史耗时
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <span
          v-if="lastRefreshedAt"
          data-testid="scheduler-calendar-last-refreshed"
          class="text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]"
        >
          最近刷新 {{ lastRefreshedAt }}
        </span>
        <select
          v-model.number="hours"
          class="h-8 rounded-lg border border-border bg-background px-2.5 text-xs"
          @change="loadCalendar"
        >
          <option :value="12">未来 12 小时</option>
          <option :value="24">未来 24 小时</option>
          <option :value="48">未来 48 小时</option>
        </select>
        <Button v-if="!props.hideRefresh" size="sm" variant="outline" :disabled="loading" @click="loadCalendar">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>
    </div>

    <!-- 汇总指标 -->
    <div class="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">已注册调度任务</span></div>
        <div class="glass-tile__value">{{ data?.total_jobs ?? 0 }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">已启用任务</span></div>
        <div class="glass-tile__value text-emerald-500">{{ data?.enabled_jobs ?? 0 }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">同分钟重任务冲突（≥3 项）</span></div>
        <div
          class="glass-tile__value"
          :class="(data?.conflict_count ?? 0) > 0 ? 'text-rose-500' : 'text-emerald-500'"
        >
          {{ data?.conflict_count ?? 0 }}
        </div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">调度时区</span></div>
        <div class="glass-tile__value text-base">{{ data?.timezone || 'Asia/Shanghai' }}</div>
      </div>
    </div>

    <!-- 24 小时热力条 -->
    <div class="glass-card p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <Clock class="h-4 w-4 text-primary" />
          <span>{{ hours }} 小时触发热力条</span>
        </div>
        <div class="flex flex-wrap items-center gap-3 text-[11px] text-muted-foreground">
          <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-primary/65" />业务重任务</span>
          <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-sky-500/35" />仅轻巡检</span>
          <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-rose-500" />单分钟 ≥3 重任务冲突</span>
        </div>
      </div>
      <div class="grid grid-cols-6 gap-1.5 sm:grid-cols-12">
        <div
          v-for="cell in (data?.hourly_heatmap || []) as HeatmapCell[]"
          :key="cell.hour_iso"
          class="flex flex-col items-center justify-center rounded-lg px-1.5 py-2 text-center transition"
          :class="heatClass(cell)"
          :title="heatTooltip(cell)"
        >
          <span class="font-mono text-[10px] font-semibold">{{ cell.hour_label }}</span>
          <span class="text-[10px] opacity-90">
            {{ cell.heavy_fire_count != null ? `重 ${cell.heavy_fire_count}` : `${cell.fire_count}次` }}
          </span>
          <span v-if="(cell.light_fire_count ?? 0) > 0" class="text-[9px] opacity-75">
            轻 {{ cell.light_fire_count }}
          </span>
        </div>
      </div>
    </div>

    <!-- 冲突告警列表 -->
    <div v-if="data?.conflicts?.length" class="rounded-2xl border border-rose-500/35 bg-rose-500/5 p-4 space-y-2.5">
      <div class="flex items-center gap-2 text-sm font-semibold text-rose-500">
        <AlertTriangle class="h-4 w-4" />
        <span>发现 {{ data.conflict_count }} 处同分钟重任务冲突（≥3 项同时触发）</span>
      </div>
      <div class="grid gap-2 md:grid-cols-2">
        <div
          v-for="c in data.conflicts.slice(0, 12)"
          :key="c.minute"
          class="rounded-xl border border-rose-500/20 bg-background/70 px-3 py-2 text-xs"
        >
          <div class="flex items-center justify-between font-medium">
            <span class="font-mono text-rose-500">{{ c.local_time }}</span>
            <span>{{ c.count }} 项重任务冲突</span>
          </div>
          <p class="mt-1 text-[11px] text-muted-foreground">{{ c.job_names.join(' / ') }}</p>
        </div>
      </div>
    </div>
    <div
      v-else-if="data"
      class="flex items-center gap-2 rounded-2xl border border-emerald-500/30 bg-emerald-500/5 px-4 py-3 text-xs text-emerald-600 dark:text-emerald-400"
    >
      <ShieldCheck class="h-4 w-4 shrink-0" />
      <span>未来 {{ hours }} 小时无同分钟 ≥3 项业务重任务撞车冲突，轻巡检不计入冲突告警。</span>
    </div>

    <!-- 全部任务明细表 -->
    <div class="glass-card overflow-hidden">
      <div class="border-b border-border/70 px-4 py-3 text-sm font-semibold">
        调度任务明细（共 {{ data?.jobs?.length ?? 0 }} 项）
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="bg-muted/40 text-[11px] text-muted-foreground">
            <tr>
              <th class="px-4 py-2.5">任务名称</th>
              <th class="px-3 py-2.5">触发规则</th>
              <th class="px-3 py-2.5">抖动</th>
              <th class="px-3 py-2.5">下次执行</th>
              <th class="px-3 py-2.5">上次耗时</th>
              <th class="px-3 py-2.5">失败数</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border/50">
            <tr v-for="job in data?.jobs || []" :key="job.id" class="hover:bg-muted/25">
              <td class="px-4 py-2.5">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-foreground" :title="job.id !== job.name ? job.id : undefined">{{ job.name }}</span>
                  <span
                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    :class="jobTier(job) === 'light' ? 'bg-sky-500/15 text-sky-600 dark:text-sky-300' : 'bg-amber-500/12 text-amber-700 dark:text-amber-300'"
                  >
                    {{ jobTier(job) === 'light' ? '轻巡检' : '重任务' }}
                  </span>
                </div>
              </td>
              <td class="px-3 py-2.5 text-xs" :title="job.trigger">{{ job.trigger_label || formatTriggerZh(job.trigger) }}</td>
              <td class="px-3 py-2.5 font-mono text-[11px]">{{ job.jitter_seconds }}s</td>
              <td class="px-3 py-2.5 text-[11px]">
                {{ job.next_run_time ? formatTime(job.next_run_time) : (job.enabled ? '-' : '已停用') }}
              </td>
              <td class="px-3 py-2.5 font-mono text-[11px]">
                {{ job.last_duration_ms != null ? `${job.last_duration_ms} ms` : '-' }}
              </td>
              <td class="px-3 py-2.5">
                <span
                  class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="job.fail_count > 0 ? 'bg-rose-500/15 text-rose-500' : 'bg-emerald-500/15 text-emerald-500'"
                >
                  {{ job.fail_count }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
