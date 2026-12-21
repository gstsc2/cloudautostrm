<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Input } from '@/components/ui/input'
import { getDriveTypeLabel } from '@/utils/driveType'
import type { RoutingDeployment, RoutingWorkbenchV2 } from '@/types/dl302'
import { proxyBudgetError } from './routingPolicy'
import Dl302ProxyDetection from './Dl302ProxyDetection.vue'

const deployment = defineModel<RoutingDeployment>({ required: true })
const trustedText = defineModel<string>('trustedText', { default: '' })
const props = defineProps<{ state: RoutingWorkbenchV2; trusted: string[] }>()
defineEmits<{ trust: [address: string] }>()

const enabledProxyEdgeCount = ref(0)
const edgeAbort = new AbortController()

onMounted(async () => {
  try {
    const { fetchEdgeNodes } = await import('@/api/edgeGateway')
    const nodes = await fetchEdgeNodes({ signal: edgeAbort.signal })
    if (edgeAbort.signal.aborted) return
    enabledProxyEdgeCount.value = nodes.filter(node => node?.enabled && node.scope === 'stream_headers').length
  } catch {
    if (!edgeAbort.signal.aborted) enabledProxyEdgeCount.value = 0
  }
})

onBeforeUnmount(() => {
  edgeAbort.abort()
})

const proxySplit = computed(() => {
  const shares = enabledProxyEdgeCount.value + 1
  const maxMbps = Math.max(0, Number(deployment.value.proxy.max_mbps) || 0)
  const maxStreams = Math.max(0, Number(deployment.value.proxy.max_streams) || 0)
  const perNodeMbps = Math.floor(maxMbps / shares)
  const perNodeMBs = (perNodeMbps / 8).toFixed(1)
  const perNodeStreams = Math.floor(maxStreams / shares)
  return {
    shares,
    perNodeMbps,
    perNodeMBs,
    perNodeStreams,
    suggestedMbps: 180 * shares,
  }
})

const pure = computed(() => deployment.value.environment === 'cloud_vps')
const limitRevproxy = computed({
  get: () => deployment.value.environment === 'cloud_vps_proxy',
  set(enabled: boolean) {
    if (pure.value) return
    deployment.value.environment = enabled ? 'cloud_vps_proxy' : 'home_nas'
    if (enabled) deployment.value.verified_home_egress = false
  },
})

function requiresServerProxy(drive: string) {
  return drive === 'xunlei' || drive === 'baidu'
}

const hasProxyOnlyAccount = computed(() =>
  props.state.policy_v2.account_topology.some(account => requiresServerProxy(account.drive_type)),
)
</script>

<template>
  <section class="space-y-4 text-xs">
    <div v-if="pure" class="rounded-xl bg-sky-500/10 p-3 leading-relaxed">
      已选「只直连网盘」，本机不转发视频。选「允许中转」后可设置网盘和带宽上限。
      <p v-if="hasProxyOnlyAccount" class="mt-1 font-medium">当前模式下迅雷/百度无法播放。</p>
    </div>
    <fieldset v-else class="space-y-3">
      <legend class="font-semibold">允许本机中转的网盘</legend>
      <div class="flex flex-wrap gap-x-3 gap-y-2">
        <label v-for="drive in Object.keys(state.provider_capabilities)" :key="drive" class="flex items-center gap-1.5">
          <input v-model="deployment.proxy.enabled_drives" type="checkbox" :value="drive" :data-testid="'proxy-drive-' + drive" class="accent-amber-500" />
          {{ getDriveTypeLabel(drive) }}
        </label>
      </div>

      <p v-if="deployment.proxy.enabled_drives.some(requiresServerProxy)" role="status"
        class="rounded-lg bg-sky-500/10 p-2.5 text-[11px] leading-relaxed text-sky-800 dark:text-sky-200">
        迅雷/百度只能通过服务器中转播放，每路持续占用上行带宽。请按实际上行带宽设置路数与带宽上限。
      </p>

      <div class="grid gap-2.5 sm:grid-cols-2">
        <label class="space-y-1">
          <span class="block font-medium">最大中转路数</span>
          <Input v-model.number="deployment.proxy.max_streams" name="max_streams" type="number" :min="deployment.proxy.enabled_drives.length ? 1 : 0" :max="64" />
          <span class="block text-[11px] leading-relaxed text-muted-foreground">同时允许几部影片走本机中转（公益基础版上限 8 路，Pro 最高 64 路）。</span>
        </label>
        <label class="space-y-1">
          <span class="block font-medium">最大中转带宽（Mbps）</span>
          <Input v-model.number="deployment.proxy.max_mbps" name="max_mbps" type="number" :min="deployment.proxy.enabled_drives.length ? 1 : 0" :max="10000" />
          <span class="block text-[11px] leading-relaxed text-muted-foreground">所有中转影片共享的总速率上限（最高 10000 Mbps，如 300 Mbps ≈ 37.5 MB/s）。</span>
        </label>
      </div>
      <div
        v-if="enabledProxyEdgeCount > 0"
        role="status"
        data-testid="proxy-edge-split-banner"
        class="rounded-lg border border-amber-500/35 bg-amber-500/10 p-2.5 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200"
      >
        你当前有 {{ proxySplit.shares }} 台可中转机器（本机 + {{ enabledProxyEdgeCount }} 台边缘云），这里填的是所有机器加起来的总上限：本机约分得 {{ proxySplit.perNodeMbps }} Mbps · 每台边缘云约分得 {{ proxySplit.perNodeMbps }} Mbps（约 {{ proxySplit.perNodeMBs }} MB/s）、{{ proxySplit.perNodeStreams }} 路。（想让单台 200M 边缘云跑满约 180 Mbps，这里直接填 {{ proxySplit.suggestedMbps }} 即可）
      </div>
      <p v-if="proxyBudgetError(deployment)" role="alert" class="text-amber-700 dark:text-amber-300">{{ proxyBudgetError(deployment) }}</p>
    </fieldset>
    <div class="space-y-3 rounded-xl border bg-muted/30 p-3">
      <label class="flex items-center gap-2">
        <input v-model="limitRevproxy" data-testid="limit-revproxy" type="checkbox" class="accent-amber-500" :disabled="pure" />
        限制反向代理转发视频的带宽（端口 8097）
      </label>
      <label class="flex items-center gap-2" :class="{ 'text-muted-foreground': pure || limitRevproxy }">
        <input v-model="deployment.verified_home_egress" type="checkbox" class="accent-amber-500"
          data-testid="verified-home-egress" :disabled="pure || limitRevproxy" />
        115 将内网设备算作一个观看地址
      </label>
      <p class="leading-relaxed text-muted-foreground">限制公网反向代理带宽或选择「只直连网盘」时，每个观看地址单独计算。</p>
    </div>
    <label class="block space-y-1.5">
      <span class="font-medium">可信反向代理服务器地址（IP 或网段）</span>
      <textarea v-model="trustedText" rows="3" data-testid="trusted-proxy-input"
        placeholder="每行一个，如 192.168.1.1/32，直连请留空"
        class="w-full rounded-xl border bg-background p-2.5 font-mono text-xs" />
    </label>
    <Dl302ProxyDetection :state="state" :trusted="trusted" @trust="$emit('trust', $event)" />
  </section>
</template>
