<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { AlertTriangle, CalendarClock, Clock, RefreshCw, ShieldCheck } from 'lucide-vue-next'
import { fetchSchedulerCalendar, type SchedulerCalendarResult } from '@/api/v218Ops'
import { Button } from '@/components/ui/button'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { useToast } from '@/composables/useToast'
import { formatTime } from '@/lib/monitorOrganize'

const { toast } = useToast()
const loading = ref(false)
const hours = ref(24)
const data = ref<SchedulerCalendarResult | null>(null)

async function loadCalendar() {
  loading.value = true
  try {
    data.value = await fetchSchedulerCalendar(hours.value)
  } catch {
    toast.error('加载调度日历失败')
  } finally {
    loading.value = false
  }
}

function heatClass(cell: { has_conflict: boolean; fire_count: number }) {
  if (cell.has_conflict) return 'bg-rose-500/85 text-white ring-1 ring-rose-400'
  if (cell.fire_count >= 12) return 'bg-amber-500/75 text-white'
  if (cell.fire_count >= 4) return 'bg-primary/65 text-primary-foreground'
  if (cell.fire_count > 0) return 'bg-primary/25 text-foreground'
  return 'bg-muted/60 text-muted-foreground'
}

onMounted(() => void loadCalendar())
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="调度日历与错峰视图"
      subtitle="查看未来 24 小时全部定时任务（追剧、监控整理、网盘探活、日报与系统维护）的触发密度、同分钟冲突告警与历史耗时"
      :icon="CalendarClock"
    >
      <template #actions>
        <select
          v-model.number="hours"
          class="h-8 rounded-lg border border-border bg-background px-2.5 text-xs"
          @change="loadCalendar"
        >
          <option :value="12">未来 12 小时</option>
          <option :value="24">未来 24 小时</option>
          <option :value="48">未来 48 小时</option>
        </select>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadCalendar">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <div class="space-y-6">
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
            <div class="glass-tile__top"><span class="glass-tile__label">同分钟冲突桶（≥3 Job）</span></div>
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
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-2 text-sm font-semibold">
              <Clock class="h-4 w-4 text-primary" />
              <span>{{ hours }} 小时触发热力条</span>
            </div>
            <span class="text-[11px] text-muted-foreground">红色表示该小时内存在单分钟 ≥3 个任务并发冲突</span>
          </div>
          <div class="grid grid-cols-6 gap-1.5 sm:grid-cols-12">
            <div
              v-for="cell in data?.hourly_heatmap || []"
              :key="cell.hour_iso"
              class="flex flex-col items-center justify-center rounded-lg px-1.5 py-2 text-center transition"
              :class="heatClass(cell)"
              :title="`${cell.date_label} ${cell.hour_label} · 触发 ${cell.fire_count} 次 · 峰值 ${cell.max_per_minute}/分`"
            >
              <span class="font-mono text-[10px] font-semibold">{{ cell.hour_label }}</span>
              <span class="text-[10px] opacity-90">{{ cell.fire_count }}次</span>
            </div>
          </div>
        </div>

        <!-- 冲突告警列表 -->
        <div v-if="data?.conflicts?.length" class="rounded-2xl border border-rose-500/35 bg-rose-500/5 p-4 space-y-2.5">
          <div class="flex items-center gap-2 text-sm font-semibold text-rose-500">
            <AlertTriangle class="h-4 w-4" />
            <span>发现 {{ data.conflict_count }} 处同分钟并发冲突（≥3 任务同时触发）</span>
          </div>
          <div class="grid gap-2 md:grid-cols-2">
            <div
              v-for="c in data.conflicts.slice(0, 12)"
              :key="c.minute"
              class="rounded-xl border border-rose-500/20 bg-background/70 px-3 py-2 text-xs"
            >
              <div class="flex items-center justify-between font-medium">
                <span class="font-mono text-rose-500">{{ c.local_time }}</span>
                <span>{{ c.count }} 个任务冲突</span>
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
          <span>未来 {{ hours }} 小时无同分钟 ≥3 任务撞车冲突，所有内置定时任务均已错峰并配置随机抖动。</span>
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
                    <div class="font-medium text-foreground">{{ job.name }}</div>
                    <div class="font-mono text-[10px] text-muted-foreground">{{ job.id }}</div>
                  </td>
                  <td class="px-3 py-2.5 font-mono text-[11px] text-muted-foreground">{{ job.trigger }}</td>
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
        </PageFrame>
      </div>
    </div>
  </div>
</template>
