<script setup lang="ts">
import { RefreshCw } from 'lucide-vue-next'
import { parseServerDate } from '@/lib/datetime'
import { isRoutingOffline } from './routingPolicy'
import type { WorkbenchState } from './useRoutingWorkbenchState'

const props = defineProps<{ state: WorkbenchState }>()
const { workbench, busy, checking, stale, playing, cooling, percent, protection115, traffic, peak, seeding, fleet,
  refreshStatus, recentSeeds, normalizeDriveLabel } = props.state
</script>

<template>
  <section v-if="workbench" data-testid="workbench-radar-banner" class="cockpit-card radar space-y-3 text-xs tabular-nums" aria-label="播放与风控概览">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <h3 class="text-[15px] font-bold">播放与风控概览</h3>
        <span class="rounded-full bg-[#E5B869]/15 px-2.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-[#E5B869]">
          活跃 {{ workbench.accounts.filter(playing).length }} · 冷却 {{ workbench.accounts.filter(cooling).length }}
        </span>
      </div>
      <div class="flex flex-wrap items-center gap-3 text-[11px]">
        <span
          v-if="!stale && (workbench.authority_source || isRoutingOffline(workbench))"
          class="inline-flex items-center gap-1.5 font-medium"
          :class="isRoutingOffline(workbench) ? 'text-amber-700 dark:text-amber-300' : 'text-emerald-700 dark:text-emerald-300'"
        >
          <span class="size-1.5 rounded-full" :class="isRoutingOffline(workbench) ? 'bg-amber-500' : 'bg-emerald-500'" />
          {{ isRoutingOffline(workbench) ? '播放服务离线，显示本地记录' : '播放服务在线' }}
        </span>
        <a href="/logs?tab=playback" target="_blank" rel="noopener" class="font-medium text-[var(--ink-gold)] hover:underline">播放记录 ↗</a>
        <button type="button" class="inline-flex shrink-0 items-center gap-1 text-muted-foreground transition-colors hover:text-[hsl(var(--foreground))]" :disabled="busy" @click="refreshStatus(true)">
          <RefreshCw class="size-3.5" :class="{ 'animate-spin': checking }" />重新检查同步
        </button>
      </div>
    </div>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-12 lg:items-center">
      <div class="flex items-center justify-center lg:col-span-3 lg:justify-start">
        <div class="w-36 text-center">
          <svg viewBox="0 0 160 94" class="w-full" aria-hidden="true">
            <path d="M12 82 A68 68 0 0 1 148 82" fill="none" stroke="currentColor" stroke-opacity=".09" stroke-width="11" />
            <path d="M12 82 A68 68 0 0 1 148 82" fill="none" v-if="workbench.outcome_metrics.link_delivery_rate" stroke="#E5B869" stroke-width="11" stroke-linecap="round"
              pathLength="100" :stroke-dasharray="(workbench.outcome_metrics.link_delivery_rate ?? 0) * 100 + ' 101'" />
            <text x="80" y="51" text-anchor="middle" fill="currentColor" font-size="11">获取链接成功率</text>
            <text x="80" y="78" text-anchor="middle" fill="currentColor" font-size="23" font-weight="700">{{ percent(workbench.outcome_metrics.link_delivery_rate) }}</text>
          </svg>
        </div>
      </div>

      <dl class="space-y-1.5 lg:col-span-4">
        <div class="metric"><dt>确认开始播放的比例</dt><dd class="text-emerald-700 dark:text-emerald-300">{{ percent(workbench.outcome_metrics.confirmed_playback_rate) }}</dd></div>
        <div class="metric" title="播放器未回传结果，无法确认是否起播。"><dt>播放结果未知</dt><dd>{{ percent(workbench.outcome_metrics.unknown_rate) }}</dd></div>
        <div class="metric"><dt>115 换地址等待时间</dt><dd>{{ protection115 == null ? '—' : protection115 + ' 分钟' }}</dd></div>
      </dl>

      <div class="space-y-2 lg:col-span-5 lg:border-l lg:border-[hsl(var(--border)/0.75)] lg:pl-4">
        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="text-muted-foreground">近 24 小时播放请求</span>
            <strong>{{ traffic?.total?.toLocaleString() ?? '—' }} 次</strong>
          </div>
          <div v-if="traffic?.trend?.length" class="flex h-8 items-end gap-1">
            <span v-for="point in traffic.trend" :key="point.bucket" class="flex-1 rounded-full"
              :title="point.bucket + ' · ' + point.total + ' 次'"
              :class="point.total >= peak * 0.75 ? 'bg-[#E5B869]' : 'bg-current opacity-20'"
              :style="{ height: Math.max(6, 100 * point.total / peak) + '%' }" />
          </div>
        </div>
        <div class="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
          <div class="metric"><span>近 24 小时复制</span>
            <b v-if="seeding?.summary">成功 {{ seeding.summary.success }} · 失败 {{ seeding.summary.failed }}</b><span v-else>暂无数据</span>
          </div>
          <div class="metric"><span>边缘节点</span>
            <b v-if="fleet">在线 {{ fleet.online_nodes }} / {{ fleet.total_nodes }} · 播放 {{ fleet.active_sessions_total }} 路</b><span v-else>暂无数据</span>
          </div>
        </div>
      </div>
    </div>
    <div v-if="recentSeeds.length" class="grid gap-2 sm:grid-cols-2">
      <div v-for="seed in recentSeeds.slice(0, 2)" :key="seed.drive + seed.account_name" class="flex justify-between gap-2 rounded-lg bg-[hsl(var(--muted)/0.32)] px-2.5 py-1.5 text-[11px] text-muted-foreground">
        <span class="truncate">{{ normalizeDriveLabel(seed.drive) }} · {{ seed.account_name }}</span>
        <span class="shrink-0">成功 {{ seed.success }} / {{ seed.total }} · {{ parseServerDate(seed.last_at)?.toLocaleTimeString() }}</span>
      </div>
    </div>
    <div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 border-t border-[hsl(var(--border)/0.75)] pt-2.5 text-[11px] text-muted-foreground">
      <div class="flex flex-wrap gap-x-3 gap-y-1">
        <span>规则拦截 {{ percent(workbench.outcome_metrics.policy_reject_rate) }}</span>
        <span>网盘异常 {{ percent(workbench.outcome_metrics.upstream_error_rate) }}</span>
        <span>超时 {{ percent(workbench.outcome_metrics.timeout_rate) }}</span>
        <span>收到播放反馈的比例 {{ percent(workbench.outcome_metrics.feedback_coverage_rate) }}</span>
      </div>
      <div v-if="!stale" class="flex flex-wrap gap-x-3 gap-y-1">
        <span>可播放的影片备份 {{ workbench.readiness_summary.ready_replicas }} 份</span>
        <span>已保存版本 {{ workbench.saved_revision }} · 播放服务上次确认版本 {{ workbench.applied_go_revision }}</span>
      </div>
    </div>
  </section>
</template>

<style scoped>
.radar {
  border-color: var(--rim);
  background: radial-gradient(circle at 92% 0%, #e5b86924, transparent 48%), var(--panel);
}
.metric {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 6px;
  padding: 6px 9px;
  border-radius: 10px;
  border: 1px solid hsl(var(--border) / .65);
  background: hsl(var(--muted) / .36);
}
.metric dt { color: hsl(var(--muted-foreground)); }
.metric dd { font-weight: 650; }
</style>
