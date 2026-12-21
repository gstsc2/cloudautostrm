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
const redirectShare = computed(() => {
  const direct = summary.value.active_302_sessions_total
  const total = direct + summary.value.active_proxy_sessions_total
  return total ? Math.round(100 * direct / total) + '%' : '—'
})

function utilization(node: EdgeFleetNode) {
  const limit = node.allocated_quota.max_mbps
  if (node.online_status !== 'online' || !limit) return null
  return node.live_metrics.bandwidth_utilization_pct ?? 100 * (node.live_metrics.proxy_mbps ?? 0) / limit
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
  node, metrics: node.live_metrics, pct: utilization(node),
})))
</script>

<template>
  <section class="min-w-0 space-y-3 text-xs tabular-nums" aria-label="边缘节点实时看板">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="font-semibold">边缘节点实时看板</h3>
      <span class="text-[hsl(var(--muted-foreground))]">每 15 秒刷新</span>
    </div>
    <dl class="grid grid-cols-2 gap-2 lg:grid-cols-4 [&>div]:rounded-xl [&>div]:border [&>div]:bg-[hsl(var(--muted)/0.3)] [&>div]:p-3 [&_dt]:text-[hsl(var(--muted-foreground))] [&_dd]:my-1 [&_dd]:text-base [&_dd]:font-semibold">
      <div>
        <dt>在线节点</dt><dd>{{ summary.online_nodes }} / {{ summary.total_nodes }}</dd>
        离线 {{ summary.offline_nodes }} · 高负载 {{ summary.saturated_nodes }}
      </div>
      <div>
        <dt>302 直连 / VPS 中转</dt><dd>{{ summary.active_302_sessions_total }} / {{ summary.active_proxy_sessions_total }} 路</dd>
        直连占比 {{ redirectShare }}
      </div>
      <div>
        <dt>中转已用 / 已分配带宽</dt><dd>{{ summary.proxy_mbps_total }} / {{ budget.allocated_mbps }} Mbps</dd>
        总额 {{ budget.max_mbps }} · 源站自留 {{ budget.origin_reserved_mbps }} Mbps
      </div>
      <div>
        <dt>回退源站</dt><dd>{{ summary.origin_fallback_total }} 次</dd>
        中转已分配 {{ budget.allocated_streams }} / {{ budget.max_streams }} 路 · 自留 {{ budget.origin_reserved_streams }} 路
      </div>
    </dl>
    <div v-if="rows.length" class="overflow-x-auto rounded-xl border">
      <table class="w-full min-w-[640px] text-left [&_td]:p-3 [&_th]:p-3">
        <thead class="bg-[hsl(var(--muted)/0.4)] text-[hsl(var(--muted-foreground))]">
          <tr><th>节点</th><th>直连 / 中转</th><th class="min-w-44">中转带宽</th><th>解析 P95 · 缓存命中 L1 / L2</th><th>策略版本</th><th v-if="canWrite">操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="{ node, metrics, pct } in rows" :key="node.node_id" class="border-t">
            <td>
              <strong class="break-all">{{ node.name }}</strong>
              <p class="mt-1 text-[hsl(var(--muted-foreground))]">{{ node.group_name || '未分组' }} · {{ node.online_status === 'online' ? '在线' : node.online_status === 'disabled' ? '停用' : '离线' }}</p>
            </td>
            <td>{{ node.online_status === 'online' ? (metrics.active_302_sessions ?? 0) + ' / ' + (metrics.active_proxy_sessions ?? 0) : '—' }}</td>
            <td>
              <template v-if="pct !== null">
                <div class="flex justify-between gap-2"><span>{{ metrics.proxy_mbps }} / {{ node.allocated_quota.max_mbps }} Mbps</span><strong>{{ pct }}%</strong></div>
                <div role="progressbar" :aria-label="node.name + ' 带宽使用率'" :aria-valuenow="Math.min(100, pct)" class="mt-1.5 h-1.5 rounded-full bg-[hsl(var(--muted))]">
                  <div class="h-full rounded-full transition-all" :class="tone(pct)" :style="{ width: Math.min(100, pct) + '%' }" />
                </div>
                <p v-if="pct >= 80" class="mt-1.5 max-w-52 text-rose-700 dark:text-rose-300">小带宽接近满载，新中转请求将优先走 302 或回退源站</p>
              </template>
              <span v-else>{{ node.scope === 'redirect_only' ? '仅直连' : '暂无可用配额' }}</span>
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
