<script setup lang="ts">
import { computed } from 'vue'
import type { EdgeFleetDashboard, EdgeFleetNode } from '@/api/dl302Edge'

const props = defineProps<{
  dashboard: EdgeFleetDashboard
  canWrite: boolean
  pending: Record<string, boolean>
}>()
defineEmits<{ redirect: [node: EdgeFleetNode] }>()

const summary = computed(() => props.dashboard.fleet_summary)
const budget = computed(() => summary.value.global_proxy_budget)

const originProxyMbps = computed(() => summary.value.origin_proxy_mbps ?? budget.value?.origin_reserved_mbps ?? 0)
const edgeTotalMbps = computed(() => summary.value.edge_total_proxy_mbps ?? budget.value?.allocated_mbps ?? 0)
const allocatedStreams = computed(() => summary.value.fleet_allocated_streams ?? budget.value?.allocated_streams ?? 0)
const streamCap = computed(() => summary.value.fleet_stream_cap ?? budget.value?.max_streams ?? 0)
const remainingStreams = computed(() => Math.max(0, streamCap.value - allocatedStreams.value))

const redirectShare = computed(() => {
  const direct = summary.value.active_302_sessions_total
  const total = direct + summary.value.active_proxy_sessions_total
  return total ? Math.round(100 * direct / total) + '%' : '—'
})

function effectiveMbps(node: EdgeFleetNode) {
  return node.effective_max_proxy_mbps ?? node.allocated_quota?.max_mbps ?? 0
}

function effectiveStreams(node: EdgeFleetNode) {
  return node.effective_max_proxy_streams ?? node.allocated_quota?.max_streams ?? 0
}

function quotaSourceLabel(node: EdgeFleetNode) {
  if (node.quota_source === 'custom') return '独立配额'
  if (node.quota_source === 'inherited') return '跟随默认'
  if (node.quota_source === 'disabled') return '已暂停中转'
  return ''
}

function quotaSourceClass(node: EdgeFleetNode) {
  if (node.quota_source === 'custom') return 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
  if (node.quota_source === 'disabled') return 'bg-rose-500/15 text-rose-700 dark:text-rose-300'
  return 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
}

function utilization(node: EdgeFleetNode) {
  const limit = effectiveMbps(node)
  if (node.online_status !== 'online' || !limit) return null
  return node.live_metrics.bandwidth_utilization_pct ?? Math.round(100 * (node.live_metrics.proxy_mbps ?? 0) / limit)
}

function tone(pct: number) {
  if (pct >= 80) return 'bg-rose-500'
  if (pct >= 60) return 'bg-[#E5B869]'
  return 'bg-emerald-500'
}

function hitRate(value?: number) {
  return value == null ? '—' : Math.round(value * 100) + '%'
}

const rows = computed(() => props.dashboard.nodes.map(node => ({
  node,
  metrics: node.live_metrics,
  pct: utilization(node),
  mbpsCap: effectiveMbps(node),
  streamsCap: effectiveStreams(node),
})))
</script>

<template>
  <section class="min-w-0 space-y-3 text-xs tabular-nums" aria-label="边缘节点实时看板">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="font-semibold">边缘节点实时看板</h3>
      <span class="text-[hsl(var(--muted-foreground))]">每 15 秒刷新 · 各机器带宽完全独立</span>
    </div>
    <dl class="grid grid-cols-2 gap-2 lg:grid-cols-4 [&>div]:rounded-xl [&>div]:border [&>div]:bg-[hsl(var(--muted)/0.3)] [&>div]:p-3 [&_dt]:text-[hsl(var(--muted-foreground))] [&_dd]:my-1 [&_dd]:text-base [&_dd]:font-semibold">
      <div>
        <dt>在线节点</dt><dd>{{ summary.online_nodes }} / {{ summary.total_nodes }}</dd>
        离线 {{ summary.offline_nodes }} · 高负载 {{ summary.saturated_nodes }}
      </div>
      <div>
        <dt>302 直连 / 边缘中转</dt><dd>{{ summary.active_302_sessions_total }} / {{ summary.active_proxy_sessions_total }} 路</dd>
        直连占比 {{ redirectShare }}
      </div>
      <div>
        <dt>边缘节点总带宽</dt><dd>{{ summary.proxy_mbps_total }} / {{ edgeTotalMbps }} Mbps</dd>
        {{ originProxyMbps > 0 ? `本机中转上限 ${originProxyMbps} Mbps` : '本机已关闭中转' }}
      </div>
      <div>
        <dt>全集群并发分配</dt><dd>{{ allocatedStreams }} / {{ streamCap }} 路</dd>
        {{ streamCap > 0 ? `剩余 ${remainingStreams} 路 · ` : '' }}回退源站 {{ summary.origin_fallback_total }} 次
      </div>
    </dl>
    <div v-if="rows.length" class="overflow-x-auto rounded-xl border">
      <table class="w-full min-w-[640px] text-left [&_td]:p-3 [&_th]:p-3">
        <thead class="bg-[hsl(var(--muted)/0.4)] text-[hsl(var(--muted-foreground))]">
          <tr><th>节点</th><th>直连 / 中转</th><th class="min-w-44">该节点中转带宽 / 路数</th><th>解析 P95 · 缓存命中 L1 / L2</th><th>策略版本</th><th v-if="canWrite">操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="{ node, metrics, pct, mbpsCap, streamsCap } in rows" :key="node.node_id" class="border-t">
            <td>
              <div class="flex flex-wrap items-center gap-1.5">
                <strong class="break-all">{{ node.name }}</strong>
                <span
                  v-if="node.scope === 'stream_headers' && quotaSourceLabel(node)"
                  class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="quotaSourceClass(node)"
                >
                  {{ quotaSourceLabel(node) }}
                </span>
              </div>
              <p class="mt-1 text-[hsl(var(--muted-foreground))]">{{ node.group_name || '未分组' }} · {{ node.online_status === 'online' ? '在线' : node.online_status === 'disabled' ? '停用' : '离线' }}</p>
            </td>
            <td>
              <template v-if="node.online_status === 'online'">
                {{ metrics.active_302_sessions ?? 0 }} / {{ metrics.active_proxy_sessions ?? 0 }}
                <p v-if="node.scope === 'stream_headers' && streamsCap > 0" class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                  中转上限 {{ streamsCap }} 路
                </p>
              </template>
              <template v-else>—</template>
            </td>
            <td>
              <template v-if="pct !== null">
                <div class="flex justify-between gap-2"><span>{{ metrics.proxy_mbps }} / {{ mbpsCap }} Mbps</span><strong>{{ pct }}%</strong></div>
                <div role="progressbar" :aria-label="node.name + ' 带宽使用率'" :aria-valuenow="Math.min(100, pct)" class="mt-1.5 h-1.5 rounded-full bg-[hsl(var(--muted))]">
                  <div class="h-full rounded-full transition-all" :class="tone(pct)" :style="{ width: Math.min(100, pct) + '%' }" />
                </div>
                <p v-if="pct >= 80" class="mt-1.5 max-w-52 text-rose-700 dark:text-rose-300">小带宽接近满载，新中转请求将优先走 302 或回退源站</p>
              </template>
              <span v-else>{{ node.scope === 'redirect_only' ? '仅直连' : node.quota_source === 'disabled' ? '已暂停中转' : '暂无可用配额' }}</span>
            </td>
            <td>
              <template v-if="node.online_status === 'online'">
                {{ metrics.resolve_p95_ms }} ms
                <p class="mt-1 text-[hsl(var(--muted-foreground))]">{{ hitRate(metrics.l1_hit_rate) }} / {{ hitRate(metrics.l2_hit_rate) }}</p>
              </template>
              <template v-else>—</template>
            </td>
            <td :class="metrics.policy_in_sync ? 'text-emerald-700 dark:text-emerald-400' : 'text-amber-700 dark:text-[#E5B869]'">
              {{ metrics.applied_policy_revision || '—' }} {{ metrics.policy_in_sync ? '✓ 已同步' : '待同步' }}
            </td>
            <td v-if="canWrite">
              <button v-if="node.scope === 'stream_headers'" type="button" class="whitespace-nowrap rounded-lg border px-2 py-1.5 hover:border-[#E5B869] disabled:opacity-50"
                :disabled="pending[node.node_id]" title="停止为此节点分配新中转请求，仅允许 302 直连" @click="$emit('redirect', node)">排空中转</button>
              <span v-else>仅直连</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
