<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { CheckCircle2, ChevronDown, ChevronRight, Cloud, Home, Save, ShieldCheck, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { getDriveTypeLabel } from '@/utils/driveType'
import { useTrustedProxies } from './Dl302ReverseProxyPanel.vue'
import { describeProxyDetectionItem, findBroadPrivateCidrs, parseCidrListInput } from './proxyDetectionHelpers'

const props = defineProps<{ canWrite: boolean }>()
const {
  state, loading, saving, request, trustedProxies, detectedProxyItems, detectedProxySuggestions,
  customTrustedInput, addCustomTrustedProxies, mergeTrusted, removeTrustedProxy,
} = useTrustedProxies(() => props.canWrite)
const draftEnv = ref<'home_nas' | 'cloud_vps' | 'cloud_vps_proxy'>('cloud_vps')
const draftHomeVerified = ref(false)
const draftLanExempt = ref(true)
const draftLanExemptCidrsText = ref('')
const showLanExemptCidrs = ref(false)
const manualProxyExpanded = ref(false)
const showManualProxyControls = computed(
  () => manualProxyExpanded.value || trustedProxies.value.length > 0 || detectedProxyItems.value.length > 0 || detectedProxySuggestions.value.length > 0,
)
const broadTrustedCidrs = computed(() => findBroadPrivateCidrs(trustedProxies.value))

// 仅白名单变化时保留尚未提交的模式选择。
watch(() => state.value?.environment, env => {
  if (env) draftEnv.value = env
}, { immediate: true })
watch(() => state.value?.verified_home_egress, verified => {
  draftHomeVerified.value = Boolean(verified)
}, { immediate: true })
watch(() => state.value?.proxy?.lan_bandwidth_exempt, exempt => {
  draftLanExempt.value = exempt !== false
}, { immediate: true })
watch(() => (state.value?.lan_exempt_cidrs ?? []).join('\n'), joined => {
  draftLanExemptCidrsText.value = joined
  if (joined) showLanExemptCidrs.value = true
}, { immediate: true })

const normalizedSavedLanCidrs = computed(() => (state.value?.lan_exempt_cidrs ?? []).map(s => s.trim()).filter(Boolean).join(','))
const normalizedDraftLanCidrs = computed(() => parseCidrListInput(draftLanExemptCidrsText.value).join(','))

const hasUnsavedChanges = computed(() => {
  const cur = state.value
  if (!cur) return false
  if (draftEnv.value !== cur.environment) return true
  if (draftEnv.value === 'home_nas') {
    if (draftHomeVerified.value !== Boolean(cur.verified_home_egress)) return true
    if (draftLanExempt.value !== (cur.proxy.lan_bandwidth_exempt !== false)) return true
    if (normalizedDraftLanCidrs.value !== normalizedSavedLanCidrs.value) return true
  }
  return false
})

const proxySummaryText = computed(() => {
  const cur = state.value
  if (!cur) return ''
  const drives = cur.proxy.enabled_drives
  if (!drives.length) return '只直连网盘，本机不转发视频'
  if (cur.proxy.max_streams === 0 && cur.proxy.max_mbps === 0) return '本机零中转（仅 302 跳转，由边缘云负责中转）'
  const names = drives.map(d => getDriveTypeLabel(d)).join(' / ')
  return `${names} · 上限 ${cur.proxy.max_streams} 路 / ${cur.proxy.max_mbps} Mbps`
})

function selectMode(mode: 'home_nas' | 'cloud_vps') {
  draftEnv.value = mode
  if (mode === 'home_nas') {
    draftHomeVerified.value = true
    draftLanExempt.value = state.value?.proxy?.lan_bandwidth_exempt !== false
  } else {
    draftHomeVerified.value = false
  }
}

function saveMode() {
  if (!props.canWrite || !state.value) return
  const payload: Parameters<typeof request>[0] = {
    environment: draftEnv.value,
    verified_home_egress: draftEnv.value === 'home_nas' ? draftHomeVerified.value : false,
  }
  if (draftEnv.value === 'home_nas') {
    payload.lan_bandwidth_exempt = draftLanExempt.value
    if (normalizedDraftLanCidrs.value !== normalizedSavedLanCidrs.value || state.value.lan_exempt_cidrs !== undefined) {
      payload.lan_exempt_cidrs = parseCidrListInput(draftLanExemptCidrsText.value)
    }
  }
  return request(payload)
}
</script>

<template>
  <section
    v-if="state || loading"
    data-testid="dl302-basic-deployment-card"
    class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3.5"
  >
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div class="space-y-0.5">
        <div class="flex flex-wrap items-center gap-2">
          <ShieldCheck class="h-4 w-4 text-[#C6933A] dark:text-[#E5B869]" />
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">基础运行模式（个人版 / Pro 通用）</h3>
          <span
            v-if="state"
            class="rounded-full px-2 py-0.5 text-[10px] font-medium"
            :class="
              state.environment === 'home_nas'
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                : state.environment === 'cloud_vps'
                  ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                  : 'bg-[#E5B869]/20 text-[#795018] dark:text-[#E5B869]'
            "
          >
            {{
              state.environment === 'home_nas'
                ? '当前：家里 NAS 默认播放'
                : state.environment === 'cloud_vps'
                  ? '当前：只直连网盘'
                  : '当前：大带宽按盘中转（Pro）'
            }}
          </span>
        </div>
        <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          个人用户在这里选择播放方式即可。要让多个账号轮流播放或自动复制到子号，请在 Pro「分流与风控」工作台设置。
        </p>
      </div>
      <Button
        v-if="canWrite && state"
        size="sm"
        data-testid="basic-deployment-save-btn"
        :disabled="saving || !hasUnsavedChanges"
        @click="saveMode()"
      >
        <Save class="mr-1 h-3.5 w-3.5" />
        {{ saving ? '保存中...' : hasUnsavedChanges ? '保存并生效' : '已生效' }}
      </Button>
    </div>

    <div
      v-if="state && state.environment === 'cloud_vps_proxy' && draftEnv === 'cloud_vps_proxy'"
      class="rounded-xl border border-[#E5B869]/40 bg-[#E5B869]/10 px-3 py-2 text-xs text-[#795018] dark:text-[#E5B869]"
    >
      当前已由 Pro 工作台配置为「云服务器 · 大带宽按盘中转」（{{ proxySummaryText }}）。如需切回个人 NAS 或只直连网盘，点击下方卡片并保存即可。
    </div>

    <div v-if="state" class="grid gap-3 md:grid-cols-2">
      <button
        type="button"
        data-testid="basic-mode-home_nas"
        :aria-pressed="draftEnv === 'home_nas'"
        :disabled="!canWrite || saving"
        class="flex flex-col gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-60"
        :class="
          draftEnv === 'home_nas'
            ? 'border-[#E5B869] bg-[#E5B869]/10'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] hover:border-[hsl(var(--primary)/0.5)]'
        "
        @click="selectMode('home_nas')"
      >
        <div class="flex w-full items-center justify-between gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
          <span class="inline-flex items-center gap-1.5">
            <Home class="h-3.5 w-3.5 text-[#C6933A] dark:text-[#E5B869]" />
            <span>家里 NAS · 默认播放（个人推荐）</span>
          </span>
          <CheckCircle2 v-if="draftEnv === 'home_nas'" class="h-4 w-4 shrink-0 text-[#C6933A] dark:text-[#E5B869]" />
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          装在家里 NAS、软路由或小主机自用。能直连的盘走 302 直连，不能直连或限速的盘（夸克原画、UC、光鸭、迅雷、百度）自动走本机中转与多路加速，免手工填路数。
        </p>
      </button>

      <button
        type="button"
        data-testid="basic-mode-cloud_vps"
        :aria-pressed="draftEnv === 'cloud_vps'"
        :disabled="!canWrite || saving"
        class="flex flex-col gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-60"
        :class="
          draftEnv === 'cloud_vps'
            ? 'border-sky-500/70 bg-sky-500/10'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] hover:border-[hsl(var(--primary)/0.5)]'
        "
        @click="selectMode('cloud_vps')"
      >
        <div class="flex w-full items-center justify-between gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
          <span class="inline-flex items-center gap-1.5">
            <Cloud class="h-3.5 w-3.5 text-sky-600 dark:text-sky-400" />
            <span>云服务器 · 只直连网盘（适合小带宽）</span>
          </span>
          <CheckCircle2 v-if="draftEnv === 'cloud_vps'" class="h-4 w-4 shrink-0 text-sky-600 dark:text-sky-400" />
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          适合上传带宽较小的服务器。只能播放支持直连的网盘影片，本机不转发视频。传到其他网盘时只用零流量秒传。
        </p>
      </button>
    </div>

    <div
      v-if="state && draftEnv === 'home_nas'"
      class="space-y-2.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3 py-2.5 text-xs"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <label class="flex items-center gap-2 text-[hsl(var(--foreground))]">
          <input
            v-model="draftHomeVerified"
            type="checkbox"
            :disabled="!canWrite || saving"
            class="accent-amber-500"
          />
          <span>家里局域网设备共用同一条宽带（115 家庭多设备合并算 1 个地址，防互相挤下线）</span>
        </label>
        <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
          {{
            state.environment === 'home_nas'
              ? `当前：${proxySummaryText}`
              : state.proxy.enabled_drives.length > 0
                ? `保存后保留当前配置：${proxySummaryText}`
                : '保存后保留现有配置（如需开启中转，请在 Pro 工作台配置）'
          }}
        </span>
      </div>
      <div class="space-y-1.5 border-t border-[hsl(var(--border)/0.6)] pt-2">
        <label class="flex items-center gap-2 font-medium text-[hsl(var(--foreground))]">
          <input
            v-model="draftLanExempt"
            type="checkbox"
            data-testid="basic-lan-bandwidth-exempt-toggle"
            :disabled="!canWrite || saving"
            class="accent-amber-500"
          />
          <span>家里局域网播放不限速</span>
        </label>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          家里电视、手机直接连内网地址看片时不占宽带上传，开启后可跑满千兆局域网；出门在外或通过外网访问仍按上方带宽上限严格保护。所有播放仍计入并发路数。
        </p>
        <div v-if="draftLanExempt" class="pt-0.5 space-y-1">
          <button
            type="button"
            class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))] transition hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="showLanExemptCidrs = !showLanExemptCidrs"
          >
            <ChevronDown v-if="showLanExemptCidrs" class="h-3.5 w-3.5" />
            <ChevronRight v-else class="h-3.5 w-3.5" />
            <span>仅限指定家庭网段免限速（选填，留空默认自动识别家庭内网）</span>
          </button>
          <div v-if="showLanExemptCidrs" class="space-y-1">
            <Input
              v-model="draftLanExemptCidrsText"
              data-testid="basic-lan-exempt-cidrs-input"
              placeholder="例如：192.168.9.0/24（多个网段用逗号分隔，留空默认自动识别）"
              :disabled="!canWrite || saving"
            />
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              使用异地组网（如 WireGuard 或软路由子网）时可填入家庭网段，仅该网段享受免限速。
            </p>
          </div>
        </div>
      </div>
    </div>

    <div
      v-if="broadTrustedCidrs.length"
      data-testid="basic-broad-cidr-warning"
      role="alert"
      class="rounded-xl border border-amber-500/45 bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-900 dark:text-amber-200"
    >
      检测到已信任的白名单包含宽泛内网段（<strong class="font-mono break-all">{{ broadTrustedCidrs.join('、') }}</strong>），建议缩小为实际反代服务器的具体地址（如 <code class="font-mono">192.168.9.122/32</code>），防止外部访客伪造内网地址。
    </div>

    <div
      v-if="detectedProxyItems.length"
      data-testid="basic-proxy-detection-banner"
      class="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-900 dark:text-amber-200"
    >
      <div
        v-for="item in detectedProxyItems"
        :key="(item.kind || 'legacy') + ':' + item.cidr"
        class="flex flex-wrap items-center justify-between gap-2.5 rounded-lg p-1.5"
        :class="describeProxyDetectionItem(item, state?.proxy_detection?.source === 'playback_telemetry').tone === 'sky' ? 'bg-sky-500/10 text-sky-900 dark:text-sky-200' : ''"
      >
        <div class="min-w-0 flex-1 space-y-0.5">
          <p class="font-medium break-all">{{ describeProxyDetectionItem(item, state?.proxy_detection?.source === 'playback_telemetry').title }}</p>
          <p class="text-[11px] opacity-85 leading-relaxed">{{ describeProxyDetectionItem(item, state?.proxy_detection?.source === 'playback_telemetry').detail }}</p>
        </div>
        <Button
          v-if="item.can_quick_trust"
          size="sm"
          variant="outline"
          :data-testid="'basic-trust-proxy-' + item.cidr"
          :disabled="!canWrite || saving"
          @click="mergeTrusted([item.cidr])"
        >
          一键信任并生效
        </Button>
      </div>
    </div>

    <div v-if="state && canWrite && !showManualProxyControls" class="pt-0.5">
      <button
        type="button"
        data-testid="basic-trusted-proxy-toggle"
        class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))] transition hover:text-[hsl(var(--foreground))] cursor-pointer"
        @click="manualProxyExpanded = true"
      >
        <ChevronRight class="h-3.5 w-3.5" />
        <span>手动登记反向代理地址（直连无需设置）</span>
      </button>
    </div>

    <div v-if="showManualProxyControls" class="space-y-2">
      <div v-if="trustedProxies.length" class="flex flex-wrap items-center gap-1.5 text-[11px]">
        <span class="text-[hsl(var(--muted-foreground))]">已信任的反代地址：</span>
        <span
          v-for="cidr in trustedProxies"
          :key="cidr"
          class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-2 py-0.5 font-mono text-[11px]"
        >
          {{ cidr }}
          <button
            v-if="canWrite"
            type="button"
            class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            :aria-label="'移除反代 ' + cidr"
            :disabled="saving"
            @click="removeTrustedProxy(cidr)"
          >
            <X class="h-3 w-3" />
          </button>
        </span>
      </div>
      <div v-if="state && canWrite" class="space-y-1.5">
        <button
          v-if="trustedProxies.length === 0 && detectedProxyItems.length === 0"
          type="button"
          class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))] transition hover:text-[hsl(var(--foreground))] cursor-pointer"
          @click="manualProxyExpanded = false"
        >
          <ChevronDown class="h-3.5 w-3.5" />
          <span>收起反向代理设置</span>
        </button>
        <div class="flex flex-wrap items-center gap-2">
          <Input
            v-model="customTrustedInput"
            class="min-w-[min(12.5rem,100%)] flex-1"
            data-testid="basic-trusted-proxy-input"
            placeholder="填写实际反向代理服务器的具体地址（如 192.168.9.122/32，勿填整个内网段）"
            :disabled="saving"
            @keyup.enter="addCustomTrustedProxies"
          />
          <Button size="sm" variant="outline" data-testid="basic-trusted-proxy-add-btn"
            :disabled="!canWrite || saving || !customTrustedInput.trim()" @click="addCustomTrustedProxies">
            添加并生效
          </Button>
        </div>
      </div>
    </div>
  </section>
</template>
