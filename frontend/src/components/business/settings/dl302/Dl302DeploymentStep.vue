<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ChevronDown, ChevronRight } from 'lucide-vue-next'
import { Input } from '@/components/ui/input'
import { getDriveTypeLabel } from '@/utils/driveType'
import type { RoutingDeployment, RoutingWorkbenchV2 } from '@/types/dl302'
import type { EdgeFleetDashboard } from '@/api/dl302Edge'
import { proxyBudgetError } from './routingPolicy'
import { findBroadPrivateCidrs, findInvalidLanExemptCidrs, parseCidrListInput } from './proxyDetectionHelpers'
import Dl302ProxyDetection from './Dl302ProxyDetection.vue'

const deployment = defineModel<RoutingDeployment>({ required: true })
const trustedText = defineModel<string>('trustedText', { default: '' })
const props = defineProps<{ state: RoutingWorkbenchV2; trusted: string[] }>()
defineEmits<{ trust: [address: string] }>()

const fleetSummary = ref<EdgeFleetDashboard['fleet_summary'] | null>(null)
const edgeAbort = new AbortController()

onMounted(async () => {
  try {
    const { fetchEdgeFleetDashboard } = await import('@/api/dl302Edge')
    const data = await fetchEdgeFleetDashboard(edgeAbort.signal)
    if (edgeAbort.signal.aborted) return
    fleetSummary.value = data?.fleet_summary ?? null
  } catch {
    if (!edgeAbort.signal.aborted) fleetSummary.value = null
  }
})

onBeforeUnmount(() => {
  edgeAbort.abort()
})

const pure = computed(() => deployment.value.environment === 'cloud_vps')
const isHomeNas = computed(() => deployment.value.environment === 'home_nas')
const isPureEdgeOrigin = computed(
  () => !pure.value && deployment.value.proxy.max_streams === 0 && deployment.value.proxy.max_mbps === 0,
)

const lanBandwidthExempt = computed({
  get: () => deployment.value.proxy.lan_bandwidth_exempt ?? isHomeNas.value,
  set(enabled: boolean) {
    deployment.value.proxy.lan_bandwidth_exempt = enabled
  },
})

const showLanExemptCidrs = ref(Boolean(deployment.value.lan_exempt_cidrs?.length))
const lanExemptCidrsText = ref((deployment.value.lan_exempt_cidrs ?? []).join('\n'))
let syncFromDraft = false

watch(
  () => deployment.value.lan_exempt_cidrs,
  (list) => {
    if (syncFromDraft) {
      syncFromDraft = false
      return
    }
    lanExemptCidrsText.value = (list ?? []).join('\n')
    if (list?.length) showLanExemptCidrs.value = true
  },
  { deep: true },
)

function handleLanExemptCidrsInput(val: string) {
  lanExemptCidrsText.value = val
  syncFromDraft = true
  deployment.value.lan_exempt_cidrs = parseCidrListInput(val)
}

const invalidLanExemptCidrs = computed(() =>
  findInvalidLanExemptCidrs(parseCidrListInput(lanExemptCidrsText.value)),
)
const broadTrustedCidrs = computed(() =>
  findBroadPrivateCidrs(parseCidrListInput(trustedText.value)),
)

const fleetConcurrency = computed(() => {
  const s = fleetSummary.value
  if (!s) return null
  const cap = s.fleet_stream_cap ?? s.global_proxy_budget?.max_streams
  if (!cap || cap <= 0) return null
  const allocated = s.fleet_allocated_streams ?? s.global_proxy_budget?.allocated_streams
  const used = Math.max(0, Number(allocated ?? 0))
  return {
    used,
    cap,
    remaining: Math.max(0, cap - used),
    hasEdges: s.enabled_nodes > 0 || s.total_nodes > 0,
  }
})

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
          <span class="block font-medium">本机外网中转带宽上限（Mbps）</span>
          <Input v-model.number="deployment.proxy.max_mbps" name="max_mbps" type="number" :min="0" :max="10000" />
          <span class="block text-[11px] leading-relaxed text-muted-foreground">最高 10000 Mbps（如 300 Mbps ≈ 37.5 MB/s）。全部中转交给边缘节点时填 0。</span>
        </label>
        <label class="space-y-1">
          <span class="block font-medium">本机最大同时中转路数</span>
          <Input v-model.number="deployment.proxy.max_streams" name="max_streams" type="number" :min="0" :max="64" />
          <span class="block text-[11px] leading-relaxed text-muted-foreground">同时允许几部影片走本机中转（基础版上限 8 路，Pro 最高 64 路）。</span>
        </label>
      </div>

      <p class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-2.5 py-2 text-[11px] leading-relaxed text-muted-foreground">
        只管这台主服务器自己的中转上限，不会再去平分边缘云节点的带宽。如果视频中转全部交给边缘云节点，这里直接填 0（本机零中转，仅做 302 跳转）。
      </p>

      <div
        v-if="isPureEdgeOrigin"
        role="status"
        data-testid="pure-edge-origin-banner"
        class="rounded-lg border border-emerald-500/35 bg-emerald-500/10 p-2.5 text-[11px] leading-relaxed text-emerald-800 dark:text-emerald-200"
      >
        当前为本机零中转模式（仅做 302 跳转），所有视频中转流量均由已启用的边缘云节点独立承担。
      </div>

      <div
        v-if="fleetConcurrency"
        role="status"
        data-testid="fleet-concurrency-summary"
        class="rounded-lg border border-sky-500/30 bg-sky-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-sky-800 dark:text-sky-200 tabular-nums"
      >
        全集群已分配并发：<strong>{{ fleetConcurrency.used }} / {{ fleetConcurrency.cap }}</strong> 路（剩余 {{ fleetConcurrency.remaining }} 路，各机器带宽完全独立）
      </div>

      <p v-if="proxyBudgetError(deployment)" role="alert" class="text-amber-700 dark:text-amber-300">{{ proxyBudgetError(deployment) }}</p>
    </fieldset>

    <div
      v-if="isHomeNas"
      data-testid="lan-bandwidth-exempt-card"
      class="space-y-2.5 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.25)] p-3"
    >
      <label class="flex items-center gap-2 font-medium text-[hsl(var(--foreground))]">
        <input
          v-model="lanBandwidthExempt"
          type="checkbox"
          data-testid="lan-bandwidth-exempt-toggle"
          class="accent-amber-500"
        />
        家里局域网播放不限速
      </label>
      <p class="text-[11px] leading-relaxed text-muted-foreground">
        家里电视、手机直接连内网地址看片时不占宽带上传，开启后可跑满千兆局域网；出门在外或通过外网访问仍按上方带宽上限严格保护。所有播放仍计入并发路数。
      </p>

      <div v-if="lanBandwidthExempt" class="space-y-1.5 pt-0.5">
        <button
          type="button"
          data-testid="lan-exempt-cidrs-toggle"
          class="inline-flex items-center gap-1 text-[11px] font-medium text-muted-foreground transition hover:text-[hsl(var(--foreground))] cursor-pointer"
          @click="showLanExemptCidrs = !showLanExemptCidrs"
        >
          <ChevronDown v-if="showLanExemptCidrs" class="h-3.5 w-3.5" />
          <ChevronRight v-else class="h-3.5 w-3.5" />
          仅限指定家庭网段免限速（选填，留空默认自动识别家庭内网）
        </button>
        <div v-if="showLanExemptCidrs" class="space-y-1">
          <textarea
            :value="lanExemptCidrsText"
            rows="2"
            data-testid="lan-exempt-cidrs-input"
            placeholder="例如：192.168.9.0/24（多个网段用换行或逗号分隔，留空默认自动保护所有家庭内网）"
            class="w-full rounded-xl border bg-background p-2 font-mono text-xs"
            @input="handleLanExemptCidrsInput(($event.target as HTMLTextAreaElement).value)"
          />
          <p class="text-[11px] leading-relaxed text-muted-foreground">
            如果你使用异地组网（如 WireGuard 或软路由子网），可在此填入家庭设备的网段，仅该网段内的设备享受免限速。
          </p>
          <p
            v-if="invalidLanExemptCidrs.length"
            role="alert"
            data-testid="lan-exempt-cidrs-error"
            class="text-[11px] font-medium text-rose-600 dark:text-rose-400"
          >
            以下家庭免限速网段格式无效或范围过大（不允许 /0）：{{ invalidLanExemptCidrs.join('、') }}。请填写正确网段（如 192.168.9.0/24）或留空。
          </p>
        </div>
      </div>
    </div>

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
        placeholder="每行一个，如 192.168.9.122/32，直连请留空"
        class="w-full rounded-xl border bg-background p-2.5 font-mono text-xs" />
      <span class="block text-[11px] leading-relaxed text-muted-foreground">请只填写实际反向代理服务器的具体地址（例如 Lucky 所在机器 <code class="font-mono">192.168.9.122/32</code>），不要填写整个内网段，以免外部访客伪造内网地址。</span>
    </label>
    <div
      v-if="broadTrustedCidrs.length"
      data-testid="deployment-broad-cidr-warning"
      role="alert"
      class="rounded-xl border border-amber-500/45 bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-900 dark:text-amber-200"
    >
      检测到已填写的可信反代包含宽泛内网段（<strong class="font-mono break-all">{{ broadTrustedCidrs.join('、') }}</strong>），建议缩小为实际反代服务器的具体地址（如 <code class="font-mono">192.168.9.122/32</code>），防止外部访客伪造内网地址。
    </div>
    <Dl302ProxyDetection :state="state" :trusted="trusted" @trust="$emit('trust', $event)" />
  </section>
</template>
