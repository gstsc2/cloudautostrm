<script lang="ts">
import { computed, onBeforeUnmount, onMounted, onScopeDispose, ref } from 'vue'
import { createSharedComposable } from '@vueuse/core'
import {
  getBasicDeployment,
  updateBasicDeployment,
  type BasicDeploymentState,
  type BasicDeploymentUpdatePayload,
} from '@/api/dl302'
import { useToast } from '@/composables/useToast'
import { normalizeProxyDetectionItems, parseCidrListInput } from './proxyDetectionHelpers'

// 两个面板通过 v-show 切换，共享已保存的配置与写锁，模式草稿只留在基础卡片。
const useDeploymentStore = createSharedComposable(() => {
  const state = ref<(BasicDeploymentState & { expected_revision?: number }) | null>(null)
  const loading = ref(false)
  const saving = ref(false)
  const { toast } = useToast()
  let reqSeq = 0
  let controller: AbortController | null = null

  async function request(payload?: BasicDeploymentUpdatePayload) {
    if (loading.value || saving.value) return false
    const seq = ++reqSeq
    controller = new AbortController()
    const { signal } = controller
    const pending = payload ? saving : loading
    pending.value = true
    try {
      // PUT 封装只接收请求体，取消后丢弃回包。
      const revision = state.value?.expected_revision ?? state.value?.saved_revision
      const change = payload && { ...payload, expected_revision: revision }
      if (change && (revision == null || !Number.isSafeInteger(revision) || revision < 0)) {
        toast.error('尚未取得最新设置，请刷新页面后再保存。')
        return false
      }
      const data = change ? await updateBasicDeployment(change) : await getBasicDeployment(signal)
      if (signal.aborted || seq !== reqSeq) return false
      state.value = data
      if (payload) {
        if (data.go_snapshot_synced === false) toast.info('配置已保存，等待播放服务同步')
        else toast.success(payload.trusted_proxy_cidrs ? '可信反代白名单已更新并生效' : '基础运行模式已保存并同步生效')
      }
      return true
    } catch (err: any) {
      if (!signal.aborted && seq === reqSeq) {
        if (payload && err?.response?.status === 409) {
          // Reload while holding the shared write lock. Never replay a stale draft.
          try {
            const latest = await getBasicDeployment(signal)
            if (signal.aborted || seq !== reqSeq) return false
            state.value = latest
            toast.error('其他窗口已更新设置，本次未保存。已加载最新设置，请核对后再保存。')
          } catch {
            if (!signal.aborted && seq === reqSeq) toast.error('设置已变更，本次未保存。请刷新页面后重新核对。')
          }
          return false
        }
        toast.error(err?.response?.data?.message || err?.message || '基础运行模式请求失败')
      }
      return false
    } finally {
      if (seq === reqSeq) {
        pending.value = false
        controller = null
      }
    }
  }

  onScopeDispose(() => {
    reqSeq++
    controller?.abort()
  })

  const trustedProxies = computed(() => state.value?.trusted_proxy_cidrs ?? [])
  const detectedProxyItems = computed(() =>
    normalizeProxyDetectionItems(state.value?.proxy_detection, trustedProxies.value),
  )
  const detectedProxySuggestions = computed(() =>
    [...new Set(detectedProxyItems.value.filter(item => item.can_quick_trust).map(item => item.cidr))],
  )
  return { state, loading, saving, request, trustedProxies, detectedProxyItems, detectedProxySuggestions }
})

export function useTrustedProxies(canWrite: () => boolean) {
  const store = useDeploymentStore()
  const { state, request, trustedProxies } = store
  const customTrustedInput = ref('')
  let disposed = false
  onMounted(() => {
    if (!state.value) void request()
  })
  onBeforeUnmount(() => {
    disposed = true
  })

  function saveTrusted(next: string[]) {
    const cur = state.value
    if (!cur || !canWrite() || disposed) return false
    return request({
      environment: cur.environment,
      verified_home_egress: cur.environment === 'home_nas' ? cur.verified_home_egress : undefined,
      trusted_proxy_cidrs: next,
      ...(cur.environment === 'home_nas' && cur.proxy.lan_bandwidth_exempt !== undefined
        ? { lan_bandwidth_exempt: cur.proxy.lan_bandwidth_exempt }
        : {}),
      ...(cur.lan_exempt_cidrs !== undefined ? { lan_exempt_cidrs: cur.lan_exempt_cidrs } : {}),
    })
  }

  function mergeTrusted(items: string[]) {
    return saveTrusted([...new Set([...trustedProxies.value, ...items])])
  }

  async function addCustomTrustedProxies() {
    const items = parseCidrListInput(customTrustedInput.value)
    if (items.length && await mergeTrusted(items) && !disposed) customTrustedInput.value = ''
  }

  function removeTrustedProxy(cidr: string) {
    return saveTrusted(trustedProxies.value.filter(item => item !== cidr))
  }

  return { ...store, customTrustedInput, addCustomTrustedProxies, removeTrustedProxy, mergeTrusted, saveTrusted }
}
</script>

<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { Save, Server, Plus, Trash2, BookOpen, RefreshCw, ShieldCheck, X } from 'lucide-vue-next'
import { fetchMediaTargets } from '@/api/mediaTargets'
import type { MediaTargetItem } from '@/types/mediaTargets'
import { describeProxyDetectionItem, findBroadPrivateCidrs } from './proxyDetectionHelpers'
import { useDl302Context } from './useDl302State'

const {
  props,
  canWrite,
  configLoaded,
  policySubTab,
  activeTab,
  savingProxy,
  PROXY_TYPE_OPTIONS,
  proxyTargets,
  reverseProxyStatus,
  reloadingReverseProxy,
  reloadReverseProxyNow,
  addProxyTarget,
  removeProxyTarget,
  saveProxy,
} = useDl302Context()

const {
  state: basicDeploymentState, saving: savingTrusted, loading, request,
  trustedProxies, detectedProxyItems, customTrustedInput,
  addCustomTrustedProxies, removeTrustedProxy, mergeTrusted, saveTrusted,
} = useTrustedProxies(() => canWrite.value)

const broadTrustedCidrs = computed(() => findBroadPrivateCidrs(trustedProxies.value))

const mediaTargets = ref<MediaTargetItem[]>([])
const selectedImportTargetId = ref('')

async function loadConfiguredMediaTargets() {
  try {
    mediaTargets.value = (await fetchMediaTargets()).filter((t) =>
      ['emby', 'jellyfin', 'fnv'].includes(String(t.kind || '').toLowerCase()),
    )
  } catch {
    // 非阻断
  }
}

function handleImportFromMediaTarget() {
  const id = Number(selectedImportTargetId.value)
  if (!id) return
  const mt = mediaTargets.value.find((t) => t.id === id)
  if (!mt) return
  addProxyTarget({ name: mt.name, type: mt.kind, target_url: mt.url })
  selectedImportTargetId.value = ''
}

onMounted(() => {
  void loadConfiguredMediaTargets()
})
</script>

<template>
  <!-- ================= 反代设置 ================= -->
  <div v-show="activeTab === 'proxy' || (props.mode === 'policy' && policySubTab === 'proxy')" class="grid w-full grid-cols-1 items-start gap-5 xl:grid-cols-12">
    <div class="xl:col-span-12 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))] flex flex-wrap items-center justify-between gap-2">
      <div class="space-y-0.5">
        <div class="flex flex-wrap items-center gap-2">
          <span
            class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
            :class="reverseProxyStatus?.running
              ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
              : reverseProxyStatus?.enabled
                ? reverseProxyStatus?.env_mode === 'auto'
                  ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                  : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
          >
            {{
              reverseProxyStatus?.running
                ? '监听运行中'
                : reverseProxyStatus?.enabled
                  ? (reverseProxyStatus?.env_mode === 'auto' ? '自动就绪（auto）' : '已开启待监听')
                  : '已强制禁用（off）'
            }}
          </span>
          <span class="text-[hsl(var(--foreground))]">
            {{ reverseProxyStatus?.note || '默认 auto 自动模式（零目标零开销）：添加有效反代目标并保存即自动热启监听；仅在通过 Emby/Jellyfin 反代（如 :8097）走 302 直连时需要配置。' }}
          </span>
        </div>
        <div v-if="reverseProxyStatus?.listeners?.length" class="flex flex-wrap gap-1.5 pt-1">
          <span
            v-for="l in reverseProxyStatus.listeners"
            :key="l.port"
            class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[11px]"
            :class="l.listening
              ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
              : 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300'"
          >
            {{ l.listen_addr }} → {{ l.target_url }}
            <span v-if="l.rewrite_playback_info && (l.type === 'emby' || l.type === 'jellyfin')">· PlaybackInfo</span>
          </span>
        </div>
        <div v-else-if="reverseProxyStatus && !reverseProxyStatus.enabled" class="text-[11px] text-[hsl(var(--muted-foreground))]">
          当前容器通过 <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED=0</code> 强制禁用了反代；
          如需启用，请在 <code class="rounded bg-[hsl(var(--muted))] px-1">docker-compose.yaml</code> 改为
          <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED=auto</code>（或 <code class="rounded bg-[hsl(var(--muted))] px-1">1</code>）并映射宿主端口
          <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code>（Docker bridge 模式必需）后重建容器。
        </div>
        <div v-else-if="reverseProxyStatus?.enabled && !reverseProxyStatus?.running" class="text-[11px] text-[hsl(var(--muted-foreground))]">
          自动就绪（<code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED={{ reverseProxyStatus.env_mode || 'auto' }}</code>）：
          在下方添加并启用反代目标保存后即自动热启；Docker bridge 部署请确认已映射宿主端口 <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code>。
        </div>
      </div>
      <div class="flex items-center gap-2">
        <a
          href="/docs#external-playback"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1 text-xs text-[hsl(var(--primary))] hover:underline"
        >
          <BookOpen class="h-3.5 w-3.5" />
          外网播放保姆级教程
        </a>
        <Button
          v-if="reverseProxyStatus?.enabled"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs"
          :disabled="!canWrite || reloadingReverseProxy"
          @click="reloadReverseProxyNow"
        >
          <RefreshCw class="mr-1 h-3 w-3" :class="reloadingReverseProxy ? 'animate-spin' : ''" />
          {{ reloadingReverseProxy ? '重载中...' : '热重载监听' }}
        </Button>
      </div>
    </div>

    <div class="xl:col-span-12">
    <!-- 多目标反代列表 -->
    <SettingCard
      title="8097 播放器透明反代"
      description="不改内网 .strm 地址，让外网 Emby / Jellyfin 客户端自动劫持并 302 直连网盘 CDN，节省家庭上传与云服务器中转带宽"
      :icon="Server"
    >
      <template #actions>
        <a
          href="/docs#proxy-settings"
          target="_blank"
          rel="noopener noreferrer"
          title="查看反代参数说明（新页面打开）"
          class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
        >
          <BookOpen class="h-3 w-3" />
          参数说明
        </a>
      </template>
      <div v-if="proxyTargets.length === 0" class="rounded-lg border border-dashed border-[hsl(var(--border))] py-6 text-center text-sm text-[hsl(var(--muted-foreground))]">
        暂无反代目标，点击下方按钮添加（例如监听 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> 反代原生 Emby <code class="rounded bg-[hsl(var(--muted))] px-1">:8096</code>）
      </div>
      <div v-for="(target, idx) in proxyTargets" :key="target._key" class="rounded-lg border border-[hsl(var(--border))] p-3 space-y-2.5">
        <div class="flex items-center justify-between">
          <span class="text-sm font-medium text-[hsl(var(--foreground))]">#{{ idx + 1 }} {{ target.name || '未命名' }}</span>
          <Button variant="ghost" size="sm" class="h-7 w-7 p-0 text-[hsl(var(--destructive))]" :disabled="!canWrite" @click="removeProxyTarget(idx)">
            <Trash2 class="h-4 w-4" />
          </Button>
        </div>
        <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">名称</label>
            <Input v-model="target.name" placeholder="如：Emby 302 反代" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">系统类型</label>
            <select
              v-model="target.type"
              :disabled="!canWrite"
              class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
            >
              <option v-for="opt in PROXY_TYPE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">目标地址（原生 Emby/Jellyfin）</label>
            <Input v-model="target.target_url" placeholder="http://192.168.1.100:8096" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">监听端口（容器内端口）</label>
            <Input v-model="target.listen_addr" placeholder=":8097" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div class="sm:col-span-2 flex flex-wrap items-center gap-x-4 gap-y-2 pt-1">
            <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer">
              <input type="checkbox" v-model="target.enabled" :disabled="!canWrite" class="rounded" />
              启用
            </label>
            <label
              v-if="target.type === 'emby' || target.type === 'jellyfin'"
              class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer"
              title="请求 PlaybackInfo 时自动改写 DirectStreamUrl 走反代流接口 302 跳转网盘 CDN，并脱敏内网路径"
            >
              <input type="checkbox" v-model="target.rewrite_playback_info" :disabled="!canWrite" class="rounded" />
              改写 PlaybackInfo
            </label>
          </div>
        </div>

        <!-- 禁止客户端离线下载原片（防拖库）开关与内联白话说明 -->
        <div
          v-if="target.type === 'emby' || target.type === 'jellyfin'"
          class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5 space-y-1"
        >
          <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
            <input type="checkbox" v-model="target.block_download_endpoints" :disabled="!canWrite" class="rounded" />
            <span>禁止客户端离线下载原片（防拖库）</span>
          </label>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            禁止 Emby/Jellyfin 离线下载原片，不影响正常在线播放；分享给家人/朋友防拖库时开启，自用需离线缓存保持关闭；对反代下全部网盘生效，尤其保护 115/123/夸克/189。
          </p>
        </div>

        <p
          v-if="target.type === 'emby' || target.type === 'jellyfin'"
          class="rounded-md border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--muted)/0.3)] px-2.5 py-1.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]"
        >
          <strong class="font-medium text-[hsl(var(--foreground))]">「改写 PlaybackInfo」说明：</strong>
          开启后既可保持 <code class="rounded bg-[hsl(var(--background))] px-1">.strm</code> 内网地址不变并走 302 直连网盘 CDN，也会自动将客户端「媒体信息」中的 <code class="rounded bg-[hsl(var(--background))] px-1">Path</code> 脱敏为纯相对路径以隐藏内网 IP 与防盗链 <code class="rounded bg-[hsl(var(--background))] px-1">?token=</code>（不含 IP 属正常安全保护）。
        </p>

        <!-- 高级参数折叠区（仅 Emby/Jellyfin 特殊多库同名冲突时按需手填 STRM 容器路径映射） -->
        <details
          v-if="target.type === 'emby' || target.type === 'jellyfin'"
          class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.18)] px-3 py-2"
        >
          <summary class="cursor-pointer select-none text-xs font-medium text-[hsl(var(--foreground))]">
            高级参数（STRM 路径映射，通常留空）
          </summary>
          <div class="mt-3 space-y-2.5">
            <div>
              <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">
                STRM 容器路径映射（可选，默认全自动自适应，通常留空即可）
              </label>
              <textarea
                v-model="target.strm_path_map"
                rows="2"
                :disabled="!canWrite"
                placeholder="默认留空自动识别（如仅特殊多库同名冲突需手填，每行一条：Emby路径 => 本容器路径）"
                class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
              />
              <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                默认留空即可开箱即用：反代会自动按最长后缀匹配本容器 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code> 目录（兼容 Emby 多挂任意父目录层级或直接挂单盘子目录），并在首次命中后缓存前缀；即使手填路径偏了一层也会自动回退匹配。仅在多网盘存在同名镜像路径冲突时按需手填。
              </p>
            </div>
          </div>
        </details>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" :disabled="!canWrite" @click="addProxyTarget()">
          <Plus class="mr-1 h-4 w-4" />
          添加反代目标
        </Button>
        <select
          v-if="mediaTargets.length && canWrite"
          v-model="selectedImportTargetId"
          class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
          @change="handleImportFromMediaTarget"
        >
          <option value="">从已配媒体服务器一键带入...</option>
          <option v-for="mt in mediaTargets" :key="mt.id" :value="String(mt.id)">
            {{ mt.name }}（{{ mt.url }}）
          </option>
        </select>
      </div>
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        类型说明：Emby/Jellyfin＝自动改写 PlaybackInfo + 流接口 302 劫持 + WebSocket 透传（如需经 Lucky / Nginx / Docker 网桥或外部反代转发 <code class="rounded bg-[hsl(var(--muted))] px-1">X-Forwarded-For</code> 真实客户端 IP，请在下方「可信反代 IP / 网段白名单」中一键添加或手动填写，并内置浏览器 Web 端 CORS / Mixed Content 单跳兜底）；飞牛影视＝响应改写模式；通用透传＝纯代理无干预。
      </p>
      <details class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]">
        <summary class="cursor-pointer select-none font-medium text-[hsl(var(--foreground))]">
          Lucky / 外网对接速查（保持 .strm 内网 IP 不改，点击展开）
        </summary>
        <div class="mt-2 space-y-1 leading-relaxed">
          <div>1. 默认 <code class="rounded bg-[hsl(var(--background))] px-1">REVERSE_PROXY_302_ENABLED=auto</code>（配目标即自动热启）；若使用 Docker bridge，请确认已映射 <code class="rounded bg-[hsl(var(--background))] px-1">8097:8097</code>；</div>
          <div>2. 添加 Emby/Jellyfin 目标：目标填原生地址（如 <code class="rounded bg-[hsl(var(--background))] px-1">http://192.168.1.100:8096</code>）、监听填 <code class="rounded bg-[hsl(var(--background))] px-1">:8097</code>、勾选「改写 PlaybackInfo」即可内外网统一 302 直连；</div>
          <div>3. Lucky 把外网 Emby 域名后端从 <code class="rounded bg-[hsl(var(--background))] px-1">:8096</code> 改指到 <code class="rounded bg-[hsl(var(--background))] px-1">http://NAS_IP:8097</code>（保留默认透传真实客户端地址，并在下方「可信反代 IP / 网段白名单」只填入 Lucky 所在机器的具体地址，例如 <code class="rounded bg-[hsl(var(--background))] px-1">192.168.9.122/32</code>）。</div>
        </div>
      </details>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingProxy" @click="saveProxy">
          <Save class="mr-1 h-4 w-4" />
          {{ savingProxy ? '保存中...' : '保存反代设置' }}
        </Button>
      </template>
    </SettingCard>
    </div>
    <SettingCard
      class="xl:col-span-12"
      data-testid="reverse-proxy-trusted-cidrs-card"
      title="可信反代 IP / 网段白名单"
      description="仅白名单内的前端反代（Lucky / Nginx / Docker 网桥 / 外部公网反代）转发的 X-Forwarded-For 与 X-Real-IP 会被采信为真实客户端 IP，供 :8097 与 /dl2/ 共用并实时生效"
      :icon="ShieldCheck"
    >
      <div v-if="basicDeploymentState" class="space-y-3 text-xs">
        <div
          v-if="broadTrustedCidrs.length"
          data-testid="reverse-proxy-broad-cidr-warning"
          role="alert"
          class="rounded-xl border border-amber-500/45 bg-amber-500/10 p-3 text-amber-900 dark:text-amber-200 leading-relaxed"
        >
          检测到白名单中包含宽泛内网网段（<strong class="font-mono break-all">{{ broadTrustedCidrs.join('、') }}</strong>）。建议收窄为实际反向代理服务器的具体单机地址（例如 Lucky 所在机器 <code class="rounded bg-[hsl(var(--background)/0.6)] px-1 font-mono">192.168.9.122/32</code>），防止外部访客伪造内网地址。
        </div>
        <div v-if="detectedProxyItems.length" class="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-900 dark:text-amber-200">
          <div
            v-for="item in detectedProxyItems"
            :key="(item.kind || 'legacy') + ':' + item.cidr"
            class="flex flex-wrap items-center justify-between gap-2 rounded-lg p-1.5"
            :class="describeProxyDetectionItem(item, basicDeploymentState.proxy_detection?.source === 'playback_telemetry').tone === 'sky' ? 'bg-sky-500/10 text-sky-900 dark:text-sky-200' : ''"
          >
            <div class="min-w-0 flex-1 space-y-0.5">
              <p class="font-medium break-all">{{ describeProxyDetectionItem(item, basicDeploymentState.proxy_detection?.source === 'playback_telemetry').title }}</p>
              <p class="text-[11px] opacity-85 leading-relaxed">{{ describeProxyDetectionItem(item, basicDeploymentState.proxy_detection?.source === 'playback_telemetry').detail }}</p>
            </div>
            <Button
              v-if="item.can_quick_trust"
              size="sm"
              variant="outline"
              :disabled="!canWrite || savingTrusted"
              @click="mergeTrusted([item.cidr])"
            >
              一键信任并生效
            </Button>
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Input
            v-model="customTrustedInput"
            class="min-w-[min(12.5rem,100%)] flex-1"
            data-testid="reverse-proxy-trusted-input"
            placeholder="输入反向代理服务器的具体地址，如 192.168.9.122/32 或公网反代地址（支持逗号分隔）"
            :disabled="!canWrite || savingTrusted"
            @keyup.enter="addCustomTrustedProxies"
          />
          <Button size="sm" data-testid="reverse-proxy-trusted-add-btn"
            :disabled="!canWrite || savingTrusted || !customTrustedInput.trim()" @click="addCustomTrustedProxies">
            添加并生效
          </Button>
        </div>
        <div v-if="trustedProxies.length" class="flex flex-wrap items-center gap-2">
          <span v-for="cidr in trustedProxies" :key="cidr" class="inline-flex max-w-full items-center gap-1 rounded-full border px-2.5 py-1 font-mono">
            <span class="break-all">{{ cidr }}</span>
            <button v-if="canWrite" type="button" :aria-label="'移除反代 ' + cidr" :disabled="savingTrusted" @click="removeTrustedProxy(cidr)">
              <X class="h-3.5 w-3.5" />
            </button>
          </span>
          <Button v-if="canWrite" size="sm" variant="ghost" :disabled="savingTrusted" @click="saveTrusted([])">清空全部</Button>
        </div>
        <p v-else class="text-[hsl(var(--muted-foreground))]">当前白名单为空（仅直连客户端 IP 生效，不会采信前端反代转发的地址）</p>
        <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
          请只填写实际反向代理服务器的具体地址（例如 Lucky 所在机器 <code class="font-mono">192.168.9.122/32</code>），不要把整个内网网段全部加入，以免外部访客伪造内网地址。单个 IP 会自动补全 /32，严禁填写 0.0.0.0/0。
        </p>
      </div>
      <span v-else-if="loading" class="text-xs">正在读取白名单…</span>
      <Button v-else size="sm" variant="outline" @click="request()">重新读取白名单</Button>
    </SettingCard>
  </div>
</template>
