<script setup lang="ts">
import { computed, ref } from 'vue'
import { RefreshCw } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import type { RoutingWorkbenchState } from '@/api/dl302'
import { WORKBENCH_SETUP_STEPS, routingMessage } from './dl302Guides'
import { isRoutingOffline, isRoutingSynced, offlineSaveMessage } from './routingPolicy'

const props = defineProps<{ state: RoutingWorkbenchState; busy: boolean }>()
defineEmits<{ refresh: [] }>()

const showGuide = ref(false)
const offline = computed(() => isRoutingOffline(props.state))
const synced = computed(() => isRoutingSynced(props.state))
const warnings = computed(() => {
  const { readiness_summary, compiled_policy, accounts } = props.state
  const messages = [...readiness_summary.warnings, ...compiled_policy.warnings].map(message => {
    if (message.startsWith('Legacy media proxy settings')) {
      return '原来的中转设置已停用。可选「只直连网盘」，或选「允许中转」并勾选网盘、填写路数和带宽上限。'
    }
    const match = /^storage (\d+): no enabled player/.exec(message)
    if (!match) return routingMessage(message, '部分播放规则未生效，请检查账号和中转设置。')
    const name = accounts.find(a => a.id === Number(match[1]))?.name || '名称未知'
    return `主号「${name}」只存片，暂无可用播放子号。请绑定子号，或检查其他网盘是否有已校验的同一部影片。`
  })
  return [...new Set(messages)]
})
const percent = (rate: number | null) => rate == null ? '—' : Number((rate * 100).toFixed(1)) + '%'
const metrics = computed(() => {
  const m = props.state.outcome_metrics
  return [
    { label: '获取链接成功率', rate: m.link_delivery_rate },
    { label: '确认开始播放的比例', rate: m.confirmed_playback_rate },
    { label: '播放结果未知', rate: m.unknown_rate,
      tip: '302 直连只交付播放链接。播放器未回传结果时，无法判断是否起播，未知也不代表播放失败。' },
  ]
})
</script>

<template>
  <section aria-label="同步与播放情况" class="space-y-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 text-xs sm:px-5">
    <div class="grid items-center gap-3 xl:grid-cols-[1fr_auto_auto_auto]">
      <div class="flex flex-wrap items-center gap-x-3 gap-y-2 tabular-nums" aria-live="polite">
        <span v-if="state.authority_source || offline" class="rounded-full border px-3 py-1 font-medium">
          {{ offline ? '播放服务离线，显示本地记录' : '播放服务在线' }}
        </span>
        <span v-if="offline" class="rounded-full bg-amber-500/10 px-3 py-1 font-medium text-amber-800 dark:text-amber-200">{{ offlineSaveMessage }}</span>
        <span v-else-if="synced" class="rounded-full bg-emerald-500/10 px-3 py-1 font-medium text-emerald-700 dark:text-emerald-300">规则已同步生效</span>
        <span>已保存版本 <b>{{ state.saved_revision }}</b></span>
        <span>播放服务上次确认版本 <b>{{ state.applied_go_revision }}</b></span>
        <span class="text-[hsl(var(--muted-foreground))]">可播放的影片备份 {{ state.readiness_summary.ready_replicas }} 份</span>
      </div>
      <dl class="grid gap-4 rounded-xl bg-[hsl(var(--muted)/0.4)] px-4 py-2 sm:grid-cols-3">
        <div v-for="item in metrics" :key="item.label" class="flex items-center justify-between gap-2 sm:block">
          <dt class="text-[hsl(var(--muted-foreground))]">
            {{ item.label }}
            <span v-if="item.tip" tabindex="0" :aria-label="item.tip" class="group relative cursor-help">
              ⓘ
              <span role="tooltip" class="absolute bottom-full -left-20 z-10 hidden w-48 rounded-lg border bg-[hsl(var(--card))] p-2 shadow-md group-hover:block group-focus:block sm:left-auto sm:right-0">{{ item.tip }}</span>
            </span>
          </dt>
          <dd class="text-lg font-semibold tabular-nums">{{ percent(item.rate) }}</dd>
        </div>
      </dl>
      <div class="flex flex-wrap gap-2 xl:max-w-60 tabular-nums text-[hsl(var(--muted-foreground))]">
        <span class="rounded-full border px-2 py-1">规则拦截 {{ percent(state.outcome_metrics.policy_reject_rate) }}</span>
        <span class="rounded-full border px-2 py-1">网盘异常 {{ percent(state.outcome_metrics.upstream_error_rate) }}</span>
        <span class="rounded-full border px-2 py-1">超时 {{ percent(state.outcome_metrics.timeout_rate) }}</span>
        <span class="self-center">收到播放反馈的比例 {{ percent(state.outcome_metrics.feedback_coverage_rate) }}</span>
      </div>
      <div class="flex flex-wrap gap-2 xl:flex-col">
        <Button variant="outline" size="sm" :disabled="busy" @click="$emit('refresh')">
          <RefreshCw class="mr-1 size-3.5" :class="{ 'animate-spin': busy }" />重新检查同步
        </Button>
        <button type="button" class="rounded-full border px-3 py-1.5 hover:bg-[hsl(var(--muted))]" :aria-expanded="showGuide" @click="showGuide = !showGuide">三步完成设置</button>
      </div>
    </div>
    <ol v-if="showGuide" aria-label="三步完成设置" class="grid gap-3 pt-3 md:grid-cols-3">
      <li v-for="step in WORKBENCH_SETUP_STEPS" :key="step.step" class="flex gap-2">
        <span class="grid size-6 shrink-0 place-items-center rounded-full bg-[hsl(var(--primary)/0.1)] font-semibold text-[hsl(var(--primary))]">{{ step.step }}</span>
        <div>
          <h3 class="font-semibold leading-6">{{ step.title }}</h3>
          <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">{{ step.detail }}</p>
        </div>
      </li>
    </ol>
    <div v-if="!synced" role="alert" class="space-y-1 rounded-xl bg-amber-500/10 p-3 text-amber-800 dark:text-amber-200">
      <p v-if="offline">播放服务尚未就绪，观看地址和冷却记录可能有延迟。请稍后重新检查同步。</p>
      <p v-else>规则已保存，播放服务尚未确认生效。</p>
      <p v-if="state.go_snapshot_error" class="break-all">{{ routingMessage(state.go_snapshot_error, '同步失败，请稍后重新检查同步。') }}</p>
    </div>
    <p v-for="warning in warnings" :key="warning" class="rounded-xl bg-amber-500/10 p-3 leading-relaxed text-amber-800 dark:text-amber-200">{{ warning }}</p>
  </section>
</template>
