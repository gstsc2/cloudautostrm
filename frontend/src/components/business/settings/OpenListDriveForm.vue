<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { FolderTree, Info, RefreshCw, ShieldAlert, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { listOpenListMounts, type OpenListMountItem } from '@/api/openlistDrivePlugin'
import { useToast } from '@/composables/useToast'

const props = defineProps<{
  configData: Record<string, any>
  accountId?: number
}>()

const { toast } = useToast()
const loadingMounts = ref(false)
const discoveredMounts = ref<OpenListMountItem[]>([])
const mountError = ref('')
const manualPath = ref('')
let mountReqSeq = 0
let mountAbortCtrl: AbortController | null = null
let isUnmounted = false

export type OpenListTransportMode = 'auto' | 'redirect_302' | 'proxy_stream'

const TRANSPORT_OPTIONS: Array<{ value: OpenListTransportMode; label: string; desc: string }> = [
  {
    value: 'auto',
    label: '智能自动（推荐）',
    desc: '无防盗链请求头直出 302；带鉴权/Referer 头自动切 Go 流代',
  },
  {
    value: 'redirect_302',
    label: '强制 302 直链',
    desc: '适合 OneDrive / S3 / 公网直链 CDN，零中转流量消耗',
  },
  {
    value: 'proxy_stream',
    label: '强制 Go 流代',
    desc: '适合绑定 OpenList 宿主机出口 IP 的严苛上游盘，带片头缓存',
  },
]

function resetMountProbeState() {
  mountReqSeq += 1
  if (mountAbortCtrl) {
    mountAbortCtrl.abort()
    mountAbortCtrl = null
  }
  loadingMounts.value = false
  discoveredMounts.value = []
  mountError.value = ''
}

watch(
  () => [props.accountId, String(props.configData.base_url || '').trim()],
  () => {
    resetMountProbeState()
  },
)

onBeforeUnmount(() => {
  isUnmounted = true
  mountReqSeq += 1
  if (mountAbortCtrl) {
    mountAbortCtrl.abort()
    mountAbortCtrl = null
  }
})

function normalizeMountPath(raw: string): string {
  const cleaned = String(raw || '').trim().replace(/\\/g, '/').replace(/\/+/g, '/')
  if (!cleaned) return ''
  const withLead = cleaned.startsWith('/') ? cleaned : `/${cleaned}`
  return withLead.length > 1 ? withLead.replace(/\/+$/, '') : '/'
}

const selectedWhitelist = computed<string[]>(() => {
  const raw = props.configData.mount_whitelist
  const list = Array.isArray(raw)
    ? raw.map((x) => normalizeMountPath(String(x || '')))
    : typeof raw === 'string' && raw.trim()
      ? raw.split(/[\n,]/).map((s) => normalizeMountPath(s))
      : []
  return list.filter((p) => Boolean(p) && p !== '/')
})

const hasNativeHintSelected = computed(() => {
  const picked = new Set(selectedWhitelist.value)
  return discoveredMounts.value.some((m) => m.native_drive_hint && picked.has(normalizeMountPath(m.path)))
})

const transportMode = computed<OpenListTransportMode>({
  get() {
    const raw = String(props.configData.transport_mode || 'auto').trim().toLowerCase()
    if (raw === 'redirect_302' || raw === 'proxy_stream') return raw
    return 'auto'
  },
  set(val) {
    props.configData.transport_mode = val
  },
})

const linkTtlSec = computed<number>({
  get() {
    const n = Number(props.configData.link_ttl_sec)
    if (!Number.isFinite(n)) return 600
    return Math.max(60, Math.min(7200, Math.round(n)))
  },
  set(val) {
    const n = Number(val)
    props.configData.link_ttl_sec = Number.isFinite(n) ? Math.max(60, Math.min(7200, Math.round(n))) : 600
  },
})

function setWhitelist(next: string[]) {
  const filtered = Array.from(new Set(next.map((x) => normalizeMountPath(x)).filter((p) => Boolean(p) && p !== '/')))
  props.configData.mount_whitelist = filtered
}

function toggleMountPath(path: string) {
  const norm = normalizeMountPath(path)
  if (!norm || norm === '/') {
    toast.error('禁止绑定根目录 /，请选择具体影视挂载子目录（如 /pikpak/影视）')
    return
  }
  const cur = new Set(selectedWhitelist.value)
  if (cur.has(norm)) {
    cur.delete(norm)
  } else {
    cur.add(norm)
  }
  setWhitelist(Array.from(cur))
}

function removeMountPath(path: string) {
  setWhitelist(selectedWhitelist.value.filter((p) => p !== path))
}

function addManualPath() {
  const norm = normalizeMountPath(manualPath.value)
  if (!norm) return
  if (norm === '/') {
    toast.error('禁止绑定根目录 /，请填写具体影视挂载子目录（例如 /pikpak/剧集）')
    return
  }
  setWhitelist([...selectedWhitelist.value, norm])
  manualPath.value = ''
}

async function handleFetchMounts() {
  const baseUrl = String(props.configData.base_url || '').trim()
  if (!baseUrl) {
    toast.error('请先填写 OpenList 服务地址')
    return
  }
  if (mountAbortCtrl) {
    mountAbortCtrl.abort()
  }
  const ctrl = new AbortController()
  mountAbortCtrl = ctrl
  const seq = ++mountReqSeq
  loadingMounts.value = true
  mountError.value = ''
  try {
    const res = await listOpenListMounts(
      {
        base_url: baseUrl,
        token: String(props.configData.token || ''),
        username: String(props.configData.username || ''),
        password: String(props.configData.password || ''),
        account_id: props.accountId,
      },
      { signal: ctrl.signal },
    )
    if (isUnmounted || seq !== mountReqSeq) return
    discoveredMounts.value = (res.mounts || []).filter((m) => normalizeMountPath(m.path) !== '/')
    if (!discoveredMounts.value.length) {
      toast.info('未在 OpenList 根目录发现子挂载目录')
    } else {
      toast.success(`已读取 ${discoveredMounts.value.length} 个挂载子目录`)
    }
  } catch (err: any) {
    if (isUnmounted || seq !== mountReqSeq) return
    if (err?.name === 'CanceledError' || err?.name === 'AbortError' || err?.code === 'ERR_CANCELED') {
      return
    }
    mountError.value = err?.response?.data?.message || err?.message || '拉取挂载目录失败'
    toast.error(mountError.value)
  } finally {
    if (!isUnmounted && seq === mountReqSeq) {
      loadingMounts.value = false
      if (mountAbortCtrl === ctrl) {
        mountAbortCtrl = null
      }
    }
  }
}
</script>

<template>
  <div
    data-testid="openlist-drive-form"
    class="space-y-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.15)] p-4"
  >
    <!-- 安全小贴士：只读子账号指引 -->
    <div
      data-testid="openlist-readonly-tip"
      class="flex items-start gap-2.5 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2.5 text-xs leading-relaxed text-amber-800 dark:text-amber-200"
    >
      <ShieldAlert class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-300" />
      <span>强烈建议在 OpenList 为影视目录创建独立只读子账号，勿填最高管理员账密；且仅支持选择具体挂载子目录（禁止绑定根目录 <code class="font-mono">/</code>）。</span>
    </div>

    <!-- Step 1: 探测挂载目录 -->
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
        <FolderTree class="h-4 w-4 text-amber-500" />
        <span>挂载子目录白名单与播放策略</span>
      </div>
      <Button
        type="button"
        variant="outline"
        size="sm"
        data-testid="openlist-fetch-mounts-btn"
        :disabled="loadingMounts"
        @click="handleFetchMounts"
      >
        <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-spin': loadingMounts }" />
        {{ loadingMounts ? '探测中...' : '测试连接并读取挂载目录' }}
      </Button>
    </div>

    <p v-if="mountError" class="rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs text-destructive">
      {{ mountError }}
    </p>

    <!-- Step 2: 点选子目录 -->
    <div v-if="discoveredMounts.length" class="flex flex-wrap gap-2">
      <button
        v-for="m in discoveredMounts"
        :key="m.path"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs transition cursor-pointer"
        :class="
          selectedWhitelist.includes(normalizeMountPath(m.path))
            ? 'border-amber-500/70 bg-amber-500/15 text-[hsl(var(--foreground))] font-medium'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
        "
        @click="toggleMountPath(m.path)"
      >
        <span>{{ m.path }}</span>
        <span
          v-if="m.native_drive_hint"
          class="rounded bg-amber-500/20 px-1 text-[10px] text-amber-700 dark:text-amber-300"
        >
          已有原生
        </span>
      </button>
    </div>

    <p
      v-if="hasNativeHintSelected"
      data-testid="openlist-native-hint-notice"
      class="flex items-start gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
    >
      <Info class="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span>检测到已勾选名称类似原生网盘（如 115 / 夸克 / 123 等）的挂载目录；建议优先直接添加原生网盘账号以获得更佳直链速率与风控保护。</span>
    </p>

    <div class="space-y-2">
      <label class="block text-xs font-medium text-[hsl(var(--foreground))]">已选白名单挂载子目录（必填，禁止根目录 /）</label>
      <div v-if="selectedWhitelist.length" class="flex flex-wrap gap-1.5">
        <span
          v-for="p in selectedWhitelist"
          :key="p"
          class="inline-flex items-center gap-1 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2 py-0.5 text-xs"
        >
          <span class="font-mono">{{ p }}</span>
          <button
            type="button"
            class="text-[hsl(var(--muted-foreground))] hover:text-destructive cursor-pointer"
            :aria-label="`移除 ${p}`"
            @click="removeMountPath(p)"
          >
            <X class="h-3 w-3" />
          </button>
        </span>
      </div>
      <div class="flex gap-2">
        <Input
          v-model="manualPath"
          data-testid="openlist-manual-path-input"
          class="h-8 flex-1 text-xs font-mono"
          placeholder="手动输入子目录，例如 /pikpak/影视"
          @keyup.enter.prevent="addManualPath"
        />
        <Button
          type="button"
          variant="outline"
          size="sm"
          data-testid="openlist-add-path-btn"
          @click="addManualPath"
        >
          添加目录
        </Button>
      </div>
    </div>

    <!-- Step 3: 传输模式 & 直链 TTL -->
    <div class="space-y-2 border-t border-[hsl(var(--border)/0.6)] pt-3">
      <label class="block text-xs font-medium text-[hsl(var(--foreground))]">播放传输模式</label>
      <div class="grid gap-2 sm:grid-cols-3">
        <button
          v-for="opt in TRANSPORT_OPTIONS"
          :key="opt.value"
          type="button"
          class="rounded-xl border p-2.5 text-left transition cursor-pointer"
          :class="
            transportMode === opt.value
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] hover:bg-[hsl(var(--muted)/0.35)]'
          "
          @click="transportMode = opt.value"
        >
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</div>
          <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
        </button>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <label class="block text-xs font-medium text-[hsl(var(--foreground))]">直链缓存有效期（秒）</label>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">范围 60–7200 秒（默认 600 秒；若上游预签名链接过期更早则自动取较小值）</p>
      </div>
      <Input
        v-model.number="linkTtlSec"
        data-testid="openlist-ttl-input"
        type="number"
        min="60"
        max="7200"
        class="h-8 w-28 text-xs font-mono"
      />
    </div>
  </div>
</template>
