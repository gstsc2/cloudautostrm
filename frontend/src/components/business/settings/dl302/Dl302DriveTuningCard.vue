<script setup lang="ts">
import { ref, onBeforeUnmount, onMounted } from 'vue'
import { RefreshCw } from 'lucide-vue-next'
import { applyDriveTuningSuggestion, fetchDriveTuning, type DriveTuningReport } from '@/api/dl302'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { getDriveTypeLabel } from '@/utils/driveType'

const props = defineProps<{ locked?: boolean }>()
const emit = defineEmits<{ applied: [] }>()
const { toast } = useToast()
const report = ref<DriveTuningReport>()
const inFlight = ref(false)
const controller = new AbortController()
const { signal } = controller
const rate = (n: number | null) => n == null ? '—' : Number((n * 100).toFixed(1)) + '%'
const ms = (n: number | null) => n == null ? '—' : Math.round(n) + ' 毫秒'
async function refresh(hours = report.value?.hours ?? 24, id?: string) {
  if (signal.aborted || inFlight.value || (id && props.locked)) return
  inFlight.value = true
  try {
    if (id && report.value) {
      const result = await applyDriveTuningSuggestion(id, report.value.revision, signal, report.value.routing_revision)
      if (signal.aborted) return
      report.value = { ...result.tuning, routing_revision: result.tuning.routing_revision ?? result.workbench?.routing_revision }
      emit('applied')
      toast.success('建议已保存，分析已更新')
    } else {
      const result = await fetchDriveTuning(hours, signal)
      if (!signal.aborted) report.value = result
    }
  } catch {
    if (!signal.aborted) toast.error(id ? '未能应用建议，请刷新分析后重试' : '分析加载失败，请稍后重试')
  } finally {
    inFlight.value = false
  }
}
onMounted(() => refresh())
onBeforeUnmount(() => controller.abort())
</script>

<template>
  <section class="space-y-3 rounded-2xl border bg-card p-4 text-xs" :aria-busy="inFlight">
    <div class="flex flex-wrap items-center gap-2">
      <h3 class="mr-auto text-sm font-semibold">网盘播放分析与建议</h3>
      <Button v-for="hours in [24, 168]" :key="hours" size="sm" :disabled="inFlight"
        :aria-pressed="(report?.hours ?? 24) === hours" :variant="(report?.hours ?? 24) === hours ? 'secondary' : 'ghost'"
        @click="refresh(hours)">{{ hours === 24 ? '近 24 小时' : '近 7 天' }}</Button>
      <Button size="sm" variant="outline" :disabled="inFlight" @click="refresh()"><RefreshCw class="mr-1 size-3.5" />刷新分析</Button>
    </div>
    <p class="leading-relaxed text-muted-foreground">播放器拿到链接后可能不会回传结果。没有起播反馈的请求会计入未知。{{ report?.truncated ? '仅统计最新 20,000 条记录。' : '' }}</p>
    <p v-if="report && !report.drives.length" class="py-4 text-center text-muted-foreground">暂无已启用的网盘或播放记录</p>
    <div class="grid grid-cols-1 gap-3 lg:grid-cols-3">
      <article v-for="d in report?.drives" :key="d.drive_type" class="min-w-0 space-y-3 rounded-xl border p-3">
        <div class="flex items-center justify-between gap-1">
          <h4 class="text-sm font-semibold">{{ d.drive_type === '123pan' ? '123 云盘' : getDriveTypeLabel(d.drive_type) }}</h4>
          <span class="text-muted-foreground">{{ d.total_requests }} 次请求</span>
        </div>
        <dl class="space-y-2 tabular-nums">
          <div class="flex justify-between"><dt>获取链接成功率</dt><dd>{{ rate(d.link_delivery_rate) }}</dd></div>
          <div class="flex justify-between font-semibold"><dt>确认开始播放的比例</dt><dd>{{ rate(d.confirmed_playback_rate) }}</dd></div>
          <div class="flex justify-between"><dt>播放结果未知</dt><dd>{{ rate(d.unknown_rate) }}</dd></div>
          <div class="flex flex-wrap justify-between gap-1 border-t pt-2">
            <dt>规则拦截 / 网盘异常 / 超时</dt>
            <dd>{{ [d.policy_reject_rate, d.upstream_error_rate, d.timeout_rate].map(rate).join(' / ') }}</dd>
          </div>
          <div class="flex flex-wrap justify-between gap-1"><dt>平均耗时 / 95% 的请求在此时间内完成</dt><dd>{{ ms(d.avg_resolve_ms) }} / {{ ms(d.p95_resolve_ms) }}</dd></div>
        </dl>
        <p v-if="!d.sample_sufficient" class="leading-relaxed text-muted-foreground">播放记录还不够，再看几天影片后可查看建议</p>
        <div v-for="item in d.suggestions" :key="item.id" class="space-y-2 rounded-lg bg-muted/60 p-3 leading-relaxed">
          <p class="font-medium">{{ item.title }}</p>
          <p class="text-muted-foreground">{{ item.reason }}</p>
          <Button v-if="item.can_apply" size="sm" :disabled="inFlight || locked" @click="refresh(report?.hours, item.id)">一键应用此建议</Button>
        </div>
      </article>
    </div>
  </section>
</template>
