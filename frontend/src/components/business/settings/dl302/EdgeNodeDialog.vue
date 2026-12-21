<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import { useModalLeaveGuard } from '@/lib/useModalLeaveGuard'
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  KeyRound,
  Link2,
  Loader2,
  Plus,
  RefreshCw,
  ShieldAlert,
  SlidersHorizontal,
  Terminal,
  Trash2,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  createEdgeNode,
  createEdgePairing,
  deleteEdgeNode,
  fetchEdgeNodes,
  rotateEdgeNodeSecret,
  updateEdgeNode,
} from '@/api/edgeGateway'
import { fetchOpenListDrivePluginStatus } from '@/api/openlistDrivePlugin'
import {
  buildEdgeInvalidateWebhookUrl,
  buildStrmEdgeBootstrapSnippet,
  isLoopbackHostOrUrl,
  type StrmEdgeSnippetKind,
} from '@/components/business/settings/dl302/edgeSnippetHelpers'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type {
  EdgeGatewayNodeWithQuota,
  EdgeGatewayScope,
  EdgeNodeUpdatePayloadWithQuota,
  EdgePairResult,
} from '@/types/edgeGateway'

export type EdgeDialogMode =
  | 'pairing'
  | 'create'
  | 'edit'
  | 'secret'
  | 'rotate_confirm'
  | 'delete'

const props = defineProps<{
  open: boolean
  mode: EdgeDialogMode
  node?: EdgeGatewayNodeWithQuota | null
  initialSecret?: { nodeId: string; nodeName: string; secret: string; rotated?: boolean } | null
}>()

const emit = defineEmits<{
  close: []
  saved: []
  rotated: [payload: { nodeId: string; nodeName: string; secret: string }]
  deleted: [nodeId: string]
}>()

const { toast } = useToast()

const submitting = ref(false)
const copiedKey = ref<string | null>(null)

// Pairing state
const pairForm = reactive({
  scope: 'redirect_only' as EdgeGatewayScope,
  origin_url: '',
})
const pairResult = ref<EdgePairResult | null>(null)
const showBootstrapSnippet = ref(true)
const snippetKind = ref<StrmEdgeSnippetKind>('compose')
const dockerPrepCommand = [
  'mkdir -p ./strmedge-data &&',
  'chown -R 10001:10001 ./strmedge-data && chmod 700 ./strmedge-data',
].join('\n')
const snippetOpts = reactive({
  nodeName: 'strmedge-edge-01',
  image: 'strmedge:latest',
  edgeHost: '',
  proxyPort: 8097,
  adminPort: 8098,
})
const nowMs = ref(Date.now())
let countdownTimer: ReturnType<typeof setInterval> | null = null
let handshakeTimer: ReturnType<typeof setInterval> | null = null
let handshakeAbort: AbortController | null = null
const prePairNodeIds = ref<Set<string>>(new Set())
const handshakePolling = ref(false)
const pairedNode = ref<EdgeGatewayNodeWithQuota | null>(null)
const openlistPluginActive = ref(false)

// Create / Edit state
const nodeForm = reactive({
  name: '',
  scope: 'redirect_only' as EdgeGatewayScope,
  group_name: '',
  admin_url: '',
  allowed_cidrs: '',
  invalidate_webhook_url: '',
  allowed_drives: '',
  max_resolve_qps: 0,
  max_proxy_mbps: '',
  max_proxy_streams: '',
  enabled: true,
})
const showAdvancedGuardrails = ref(false)
const rotateGraceSeconds = ref<number>(300)

function formatQuotaField(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return ''
  return String(Math.floor(Number(value)))
}

function parseOptionalQuotaInt(raw: string): number | null | 'invalid' {
  const s = String(raw ?? '').trim()
  if (!s) return null
  if (!/^\d+$/.test(s)) return 'invalid'
  const n = Number(s)
  return Number.isSafeInteger(n) ? n : 'invalid'
}

const showDisabledInheritedWarning = computed(
  () =>
    currentMode.value === 'edit' &&
    props.node?.quota_source === 'disabled' &&
    !nodeForm.max_proxy_mbps.trim() &&
    !nodeForm.max_proxy_streams.trim(),
)

const nodeQuotaError = computed(() => {
  if (nodeForm.scope !== 'stream_headers') return ''
  const mbps = parseOptionalQuotaInt(nodeForm.max_proxy_mbps)
  const streams = parseOptionalQuotaInt(nodeForm.max_proxy_streams)
  if (mbps === 'invalid' || streams === 'invalid') {
    return '中转带宽和路数请填写整数（留空表示继承默认）。'
  }
  if ((mbps === null) !== (streams === null)) {
    return '中转带宽和路数需要同时填写（或同时留空继承默认）。'
  }
  if (mbps === null || streams === null) return ''
  if (mbps < 0 || mbps > 10000) return '该节点中转带宽上限请填写 0 到 10000 的整数。'
  if (streams < 0 || streams > 64) return '该节点最大同时中转路数请填写 0 到 64 的整数。'
  if ((mbps === 0) !== (streams === 0)) {
    return '开启该节点中转时，带宽和路数都要大于 0；如需暂停该节点中转，请将两项都填为 0。'
  }
  return ''
})

const DRIVE_WHITELIST_OPTIONS: Array<{ key: string; label: string }> = [
  { key: '115', label: '115' },
  { key: '189', label: '天翼 189' },
  { key: '139', label: '移动 139' },
  { key: '123', label: '123 云盘' },
  { key: 'quark', label: '夸克' },
  { key: 'uc', label: 'UC' },
  { key: 'aliyun', label: '阿里云盘' },
  { key: 'guangya', label: '光鸭云盘' },
  { key: 'cas', label: 'CAS 灾备' },
  { key: 'auto', label: 'Auto' },
]

const visibleDriveWhitelistOptions = computed(() => {
  if (!openlistPluginActive.value) return DRIVE_WHITELIST_OPTIONS
  return [...DRIVE_WHITELIST_OPTIONS, { key: 'openlist', label: 'OpenList 边缘盘' }]
})

// Secret display state (set on manual create or rotate)
const displayedSecret = ref<{
  nodeId: string
  nodeName: string
  secret: string
  rotated?: boolean
  graceSeconds?: number
  prevSecretExpiresAt?: string | null
} | null>(null)
const currentMode = ref<EdgeDialogMode>('pairing')

function stopCountdown() {
  if (countdownTimer) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
}

function stopHandshakePolling() {
  if (handshakeTimer) {
    clearInterval(handshakeTimer)
    handshakeTimer = null
  }
  if (handshakeAbort) {
    handshakeAbort.abort()
    handshakeAbort = null
  }
  handshakePolling.value = false
}

function startCountdown() {
  stopCountdown()
  nowMs.value = Date.now()
  countdownTimer = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
}

function startHandshakePolling() {
  stopHandshakePolling()
  pairedNode.value = null
  handshakePolling.value = true
  let ticks = 0
  const maxTicks = 36 // 5s * 36 = 3 minutes

  const pollOnce = async () => {
    if (!props.open || currentMode.value !== 'pairing' || !pairResult.value) {
      stopHandshakePolling()
      return
    }
    ticks += 1
    if (ticks > maxTicks) {
      stopHandshakePolling()
      return
    }
    if (handshakeAbort) handshakeAbort.abort()
    const ctrl = new AbortController()
    handshakeAbort = ctrl
    try {
      const nodes = await fetchEdgeNodes({ signal: ctrl.signal })
      const newlyPaired = nodes.find((n) => n && n.node_id && !prePairNodeIds.value.has(n.node_id))
      if (newlyPaired) {
        pairedNode.value = newlyPaired
        stopHandshakePolling()
        toast.success(`边缘节点「${newlyPaired.name || newlyPaired.node_id}」已自动连线成功！`)
        emit('saved')
      }
    } catch {
      // ignore aborted or transient poll error
    }
  }

  handshakeTimer = setInterval(() => {
    void pollOnce()
  }, 5000)
}

async function refreshOpenListPluginVisibility() {
  try {
    const st = await fetchOpenListDrivePluginStatus()
    openlistPluginActive.value = Boolean(st?.feature_enabled && st?.plugin_enabled)
  } catch {
    openlistPluginActive.value = false
  }
}

onBeforeUnmount(() => {
  stopCountdown()
  stopHandshakePolling()
})

const initialForm = ref('')
function snapshot() {
  switch (currentMode.value) {
    case 'create':
    case 'edit': return JSON.stringify(nodeForm)
    case 'pairing': return JSON.stringify({ pairForm, snippetOpts })
    case 'rotate_confirm': return String(rotateGraceSeconds.value)
    default: return ''
  }
}

watch(
  () => [props.open, props.mode, props.node, props.initialSecret] as const,
  ([isOpen, nextMode, targetNode, initSecret]) => {
    copiedKey.value = null
    if (!isOpen) {
      stopCountdown()
      stopHandshakePolling()
      return
    }
    currentMode.value = nextMode
    if (nextMode === 'create' || nextMode === 'edit') {
      void refreshOpenListPluginVisibility()
    }
    if (nextMode === 'pairing') {
      pairForm.scope = 'redirect_only'
      pairForm.origin_url = typeof window !== 'undefined' && window.location?.origin ? window.location.origin : ''
      pairResult.value = null
      pairedNode.value = null
      showBootstrapSnippet.value = true
      snippetKind.value = 'compose'
      snippetOpts.nodeName = 'strmedge-edge-01'
      snippetOpts.image = 'strmedge:latest'
      snippetOpts.edgeHost = ''
      snippetOpts.proxyPort = 8097
      snippetOpts.adminPort = 8098
      stopCountdown()
      stopHandshakePolling()
    } else if (nextMode === 'create') {
      nodeForm.name = ''
      nodeForm.scope = 'redirect_only'
      nodeForm.group_name = ''
      nodeForm.admin_url = ''
      nodeForm.allowed_cidrs = ''
      nodeForm.invalidate_webhook_url = ''
      nodeForm.allowed_drives = ''
      nodeForm.max_resolve_qps = 0
      nodeForm.max_proxy_mbps = ''
      nodeForm.max_proxy_streams = ''
      nodeForm.enabled = true
      showAdvancedGuardrails.value = false
    } else if (nextMode === 'edit' && targetNode) {
      nodeForm.name = targetNode.name || ''
      nodeForm.scope = targetNode.scope || 'redirect_only'
      nodeForm.group_name = targetNode.group_name || ''
      nodeForm.admin_url = targetNode.admin_url || ''
      nodeForm.allowed_cidrs = targetNode.allowed_cidrs || ''
      nodeForm.invalidate_webhook_url = targetNode.invalidate_webhook_url || ''
      nodeForm.allowed_drives = targetNode.allowed_drives || ''
      nodeForm.max_resolve_qps = Number(targetNode.max_resolve_qps || 0)
      nodeForm.max_proxy_mbps = formatQuotaField(targetNode.max_proxy_mbps)
      nodeForm.max_proxy_streams = formatQuotaField(targetNode.max_proxy_streams)
      nodeForm.enabled = Boolean(targetNode.enabled)
      showAdvancedGuardrails.value = Boolean(nodeForm.allowed_drives.trim() || nodeForm.max_resolve_qps > 0)
    } else if (nextMode === 'rotate_confirm') {
      rotateGraceSeconds.value = 300
    } else if (nextMode === 'secret') {
      displayedSecret.value = initSecret ? { ...initSecret } : null
    }
    initialForm.value = snapshot()
  },
  { immediate: true },
)

const isDirty = computed(() => {
  if (!props.open) return false
  const current = snapshot()
  return !!current && current !== initialForm.value
})
useModalLeaveGuard(isDirty, () => emit('close'))

const remainingSeconds = computed(() => {
  if (!pairResult.value) return 0
  const expiresAtMs = Date.parse(pairResult.value.expires_at)
  if (!Number.isFinite(expiresAtMs)) return 0
  return Math.max(0, Math.floor((expiresAtMs - nowMs.value) / 1000))
})

const countdownText = computed(() => {
  const secs = remainingSeconds.value
  const m = Math.floor(secs / 60)
  const s = secs % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
})

const originLoopbackWarning = computed(() => isLoopbackHostOrUrl(pairForm.origin_url))

const edgeWebhookPreview = computed(() =>
  buildEdgeInvalidateWebhookUrl(snippetOpts.edgeHost, snippetOpts.adminPort, 'http'),
)

const bootstrapSnippet = computed(() => {
  if (!pairResult.value) return ''
  return buildStrmEdgeBootstrapSnippet({
    kind: snippetKind.value,
    pairingToken: pairResult.value.pairing_token,
    nodeName: snippetOpts.nodeName,
    image: snippetOpts.image,
    proxyPort: snippetOpts.proxyPort,
    adminPort: snippetOpts.adminPort,
    edgeHost: snippetOpts.edgeHost,
  })
})

const dialogTitle = computed(() => {
  switch (currentMode.value) {
    case 'pairing':
      return '新增边缘节点（一键配对）'
    case 'create':
      return '手动创建边缘节点'
    case 'edit':
      return `编辑边缘节点 · ${props.node?.name || ''}`
    case 'secret':
      return displayedSecret.value?.rotated ? '新节点密钥已生成（仅展示一次）' : '边缘节点已创建（密钥仅展示一次）'
    case 'rotate_confirm':
      return `轮换节点密钥 · ${props.node?.name || ''}`
    case 'delete':
      return `吊销并删除节点 · ${props.node?.name || ''}`
    default:
      return '边缘节点管理'
  }
})

async function copyText(value: string, key: string, label: string) {
  if (!value) return
  const ok = await copyToClipboard(value)
  if (ok) {
    copiedKey.value = key
    toast.success(`已复制${label}`)
    setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = null
    }, 1800)
  } else {
    toast.error('复制失败，请手动选中复制')
  }
}

async function handleGeneratePairing() {
  submitting.value = true
  try {
    try {
      const existing = await fetchEdgeNodes()
      prePairNodeIds.value = new Set(existing.map((n) => n.node_id))
    } catch {
      prePairNodeIds.value = new Set()
    }
    const trimmedOrigin = pairForm.origin_url.trim()
    const res = await createEdgePairing({
      scope: pairForm.scope,
      origin_url: trimmedOrigin ? trimmedOrigin : null,
    })
    pairResult.value = res
    initialForm.value = snapshot()
    showBootstrapSnippet.value = true
    startCountdown()
    startHandshakePolling()
    toast.success('已生成 10 分钟一次性配对码，正在监听节点自动握手')
  } catch (err) {
    toast.error(extractErrorMessage(err, '生成配对码失败'))
  } finally {
    submitting.value = false
  }
}

function selectedDriveKeys(): string[] {
  return nodeForm.allowed_drives
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean)
}

function isDriveAllowedSelected(key: string): boolean {
  return selectedDriveKeys().includes(key)
}

function toggleAllowedDrive(key: string) {
  const cur = selectedDriveKeys()
  const idx = cur.indexOf(key)
  if (idx >= 0) {
    cur.splice(idx, 1)
  } else {
    cur.push(key)
  }
  nodeForm.allowed_drives = cur.join(',')
}

async function handleSaveNode() {
  const trimmedName = nodeForm.name.trim()
  if (!trimmedName) {
    toast.error('请输入节点名称')
    return
  }
  if (nodeQuotaError.value) {
    toast.error(nodeQuotaError.value)
    return
  }

  submitting.value = true
  try {
    if (currentMode.value === 'create') {
      const trimmedCidrs = nodeForm.allowed_cidrs.trim()
      const trimmedWebhook = nodeForm.invalidate_webhook_url.trim()
      const trimmedGroup = nodeForm.group_name.trim()
      const trimmedAdminUrl = nodeForm.admin_url.trim()
      const trimmedDrives = nodeForm.allowed_drives.trim()
      const qpsVal = Math.max(0, Math.min(10000, Math.floor(Number(nodeForm.max_resolve_qps || 0))))
      const mbpsParsed = nodeForm.scope === 'stream_headers' ? parseOptionalQuotaInt(nodeForm.max_proxy_mbps) : null
      const streamsParsed = nodeForm.scope === 'stream_headers' ? parseOptionalQuotaInt(nodeForm.max_proxy_streams) : null
      const created = await createEdgeNode({
        name: trimmedName,
        scope: nodeForm.scope,
        group_name: trimmedGroup ? trimmedGroup : null,
        admin_url: trimmedAdminUrl ? trimmedAdminUrl : null,
        allowed_cidrs: trimmedCidrs ? trimmedCidrs : null,
        invalidate_webhook_url: trimmedWebhook ? trimmedWebhook : null,
        allowed_drives: trimmedDrives ? trimmedDrives : null,
        max_resolve_qps: qpsVal,
        ...(nodeForm.scope === 'stream_headers' && mbpsParsed !== 'invalid' && streamsParsed !== 'invalid'
          ? { max_proxy_mbps: mbpsParsed, max_proxy_streams: streamsParsed }
          : {}),
        enabled: nodeForm.enabled,
      })
      displayedSecret.value = {
        nodeId: created.node_id,
        nodeName: created.name || trimmedName,
        secret: created.node_secret,
        rotated: false,
      }
      currentMode.value = 'secret'
      toast.success(`边缘节点「${created.name || trimmedName}」已创建`)
      emit('saved')
    } else if (currentMode.value === 'edit' && props.node) {
      // 严格保留未修改字段（仅发送发生变更的字段，避免误将未触碰字段覆盖为 null）
      const payload: EdgeNodeUpdatePayloadWithQuota = {}
      if (trimmedName !== (props.node.name || '')) {
        payload.name = trimmedName
      }
      if (nodeForm.scope !== props.node.scope) {
        payload.scope = nodeForm.scope
      }
      const nextGroup = nodeForm.group_name.trim()
      const prevGroup = (props.node.group_name || '').trim()
      if (nextGroup !== prevGroup) {
        payload.group_name = nextGroup ? nextGroup : null
      }
      const nextAdminUrl = nodeForm.admin_url.trim()
      const prevAdminUrl = (props.node.admin_url || '').trim()
      if (nextAdminUrl !== prevAdminUrl) {
        payload.admin_url = nextAdminUrl ? nextAdminUrl : null
      }
      const nextCidrs = nodeForm.allowed_cidrs.trim()
      const prevCidrs = (props.node.allowed_cidrs || '').trim()
      if (nextCidrs !== prevCidrs) {
        payload.allowed_cidrs = nextCidrs ? nextCidrs : null
      }
      const nextWebhook = nodeForm.invalidate_webhook_url.trim()
      const prevWebhook = (props.node.invalidate_webhook_url || '').trim()
      if (nextWebhook !== prevWebhook) {
        payload.invalidate_webhook_url = nextWebhook ? nextWebhook : null
      }
      const nextDrives = nodeForm.allowed_drives.trim()
      const prevDrives = (props.node.allowed_drives || '').trim()
      if (nextDrives !== prevDrives) {
        payload.allowed_drives = nextDrives ? nextDrives : null
      }
      const nextQps = Math.max(0, Math.min(10000, Math.floor(Number(nodeForm.max_resolve_qps || 0))))
      const prevQps = Number(props.node.max_resolve_qps || 0)
      if (nextQps !== prevQps) {
        payload.max_resolve_qps = nextQps
      }
      if (nodeForm.scope === 'stream_headers') {
        const nextMbps = parseOptionalQuotaInt(nodeForm.max_proxy_mbps)
        const nextStreams = parseOptionalQuotaInt(nodeForm.max_proxy_streams)
        const prevMbps = props.node.max_proxy_mbps ?? null
        const prevStreams = props.node.max_proxy_streams ?? null
        if (
          nextMbps !== 'invalid' &&
          nextStreams !== 'invalid' &&
          (nextMbps !== prevMbps || nextStreams !== prevStreams)
        ) {
          payload.max_proxy_mbps = nextMbps
          payload.max_proxy_streams = nextStreams
        }
      }
      if (nodeForm.enabled !== Boolean(props.node.enabled)) {
        payload.enabled = nodeForm.enabled
      }

      if (Object.keys(payload).length === 0) {
        toast.info('未检测到字段变更')
        emit('close')
        return
      }

      await updateEdgeNode(props.node.node_id, payload)
      toast.success(`已更新节点「${trimmedName}」`)
      emit('saved')
      emit('close')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, currentMode.value === 'create' ? '创建节点失败' : '更新节点失败'))
  } finally {
    submitting.value = false
  }
}

async function handleConfirmRotate() {
  if (!props.node) return
  submitting.value = true
  try {
    const res = await rotateEdgeNodeSecret(props.node.node_id, rotateGraceSeconds.value)
    displayedSecret.value = {
      nodeId: res.node_id,
      nodeName: props.node.name,
      secret: res.node_secret,
      rotated: true,
      graceSeconds: res.grace_seconds || 0,
      prevSecretExpiresAt: res.prev_secret_expires_at || null,
    }
    currentMode.value = 'secret'
    if ((res.grace_seconds || 0) > 0) {
      toast.success(`已为「${props.node.name}」签发新密钥（旧密钥保留 ${res.grace_seconds}s 双密钥平滑过渡）`)
    } else {
      toast.success(`已为「${props.node.name}」轮换密钥，旧密钥已立即失效`)
    }
    emit('rotated', {
      nodeId: res.node_id,
      nodeName: props.node.name,
      secret: res.node_secret,
    })
    emit('saved')
  } catch (err) {
    toast.error(extractErrorMessage(err, '轮换节点密钥失败'))
  } finally {
    submitting.value = false
  }
}

async function handleConfirmDelete() {
  if (!props.node) return
  submitting.value = true
  try {
    await deleteEdgeNode(props.node.node_id)
    toast.success(`已吊销并删除节点「${props.node.name}」`)
    emit('deleted', props.node.node_id)
    emit('saved')
    emit('close')
  } catch (err) {
    toast.error(extractErrorMessage(err, '吊销节点失败'))
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <BaseModal
      :open="Boolean(props.open)"
      hide-header
      width="max-w-[600px]"
      z-class="z-[90]"
      :close-on-backdrop="false"
      :close-on-esc="!submitting"
      @close="emit('close')"
    >
          <!-- Header -->
          <div class="modal-header relative z-10 flex items-center justify-between gap-3 px-4 py-3.5 sm:px-5 sm:py-4">
            <div class="flex min-w-0 items-center gap-2.5">
              <span
                class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl ring-1"
                :class="
                  currentMode === 'delete'
                    ? 'bg-rose-500/12 text-rose-600 ring-rose-500/25 dark:text-rose-300'
                    : currentMode === 'secret' || currentMode === 'rotate_confirm'
                      ? 'bg-amber-500/14 text-amber-700 ring-amber-500/30 dark:text-amber-300'
                      : 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-[hsl(var(--primary)/0.22)]'
                "
              >
                <Trash2 v-if="currentMode === 'delete'" class="h-3.5 w-3.5" />
                <KeyRound v-else-if="currentMode === 'secret' || currentMode === 'rotate_confirm'" class="h-3.5 w-3.5" />
                <Link2 v-else-if="currentMode === 'pairing'" class="h-3.5 w-3.5" />
                <Plus v-else class="h-3.5 w-3.5" />
              </span>
              <h2 class="truncate text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">
                {{ dialogTitle }}
              </h2>
            </div>
            <button
              type="button"
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              aria-label="关闭"
              :disabled="submitting"
              @click="emit('close')"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <!-- Body -->
          <div class="relative z-10 flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 space-y-4 sm:px-5 sm:py-4">
            <!-- 1. Pairing Mode -->
            <template v-if="currentMode === 'pairing'">
              <div class="modal-inset rounded-2xl p-3.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                生成 10 分钟有效的一次性配对串（Base64），供第三方边缘网关调用 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">POST /api/dl2/edge/register</code> 自动换取长期 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">node_id</code> 与 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">node_secret</code>，免手工拷贝密钥。
              </div>

              <div class="space-y-2">
                <label class="field-label mb-0">授权范围</label>
                <div class="grid gap-2.5 sm:grid-cols-2">
                  <button
                    type="button"
                    class="rounded-xl border p-3 text-left transition cursor-pointer"
                    :class="
                      pairForm.scope === 'redirect_only'
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]'
                        : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'
                    "
                    @click="pairForm.scope = 'redirect_only'"
                  >
                    <div class="flex items-center justify-between gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>仅 302 直链（默认推荐）</span>
                      <span class="pill pill--success">最小权限</span>
                    </div>
                    <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      仅下发 CDN 直链与缓存有效期；需 Cookie 的流式盘自动通过 <code class="font-mono">/dl2/</code> 回源，绝不暴露网盘凭据。
                    </p>
                  </button>

                  <button
                    type="button"
                    class="rounded-xl border p-3 text-left transition cursor-pointer"
                    :class="
                      pairForm.scope === 'stream_headers'
                        ? 'border-amber-500/70 bg-amber-500/10'
                        : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'
                    "
                    @click="pairForm.scope = 'stream_headers'"
                  >
                    <div class="flex items-center justify-between gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>授权上游拉流头</span>
                      <span class="pill pill--warning">高敏权限</span>
                    </div>
                    <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      允许边缘网关请求 <code class="font-mono">want_stream_headers=true</code> 时短期获取上游拉流头直拉 CDN。
                    </p>
                  </button>
                </div>
              </div>

              <!-- Strong security warning when stream_headers is selected -->
              <div
                v-if="pairForm.scope === 'stream_headers'"
                class="flex items-start gap-2.5 rounded-xl border border-rose-500/40 bg-rose-500/10 p-3 text-xs leading-relaxed text-rose-700 dark:border-rose-400/35 dark:bg-rose-500/15 dark:text-rose-200"
              >
                <ShieldAlert class="mt-0.5 h-4 w-4 shrink-0 text-rose-600 dark:text-rose-300" />
                <div>
                  <div class="font-semibold">高敏安全警告：已选择「授权上游拉流头」</div>
                  <p class="mt-0.5 text-[11px] opacity-95">
                    此节点可在内存中短暂保存网盘登录信息和播放来源。<b>仅在可信的加密连接、专用网络或局域网中使用。</b>注册后建议设置允许访问的来源地址（IP）。
                  </p>
                </div>
              </div>

              <div class="space-y-1">
                <label class="field-label mb-0">主控对外可达地址（可选）</label>
                <Input
                  v-model="pairForm.origin_url"
                  placeholder="例如 https://nas.example.com:5116 或 http://100.64.0.2:5116"
                />
                <p
                  v-if="originLoopbackWarning"
                  data-testid="edge-origin-loopback-warn"
                  class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
                >
                  当前地址包含 127.0.0.1 / localhost，外部边缘机无法回连本机回环；请改为公网域名、Tailscale 或局域网 IP。
                </p>
                <p v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  默认已预填当前浏览器访问基址；若边缘节点经公网或 VPN 回连，请填写边缘机可达的 HTTPS/IP 地址。
                </p>
              </div>

              <!-- Pairing Result -->
              <div
                v-if="pairResult"
                class="space-y-3 rounded-2xl border border-[hsl(var(--cinema-gold)/0.4)] bg-[hsl(var(--cinema-gold)/0.06)] p-3.5"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
                    <span>一次性配对凭据已就绪</span>
                    <span class="pill" :class="pairResult.scope === 'stream_headers' ? 'pill--warning' : 'pill--success'">
                      {{ pairResult.scope === 'stream_headers' ? '授权上游拉流头' : '仅 302 直链' }}
                    </span>
                  </div>
                  <span
                    class="pill tabular-nums"
                    :class="remainingSeconds > 0 ? 'pill--primary' : 'pill--danger'"
                  >
                    {{ remainingSeconds > 0 ? `剩余 ${countdownText}` : '已过期，请重新生成' }}
                  </span>
                </div>

                <div class="space-y-1">
                  <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>一键配对串（推荐直接复制）</span>
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                      @click="copyText(pairResult.pairing_token, 'pairing_token', 'Base64 配对串')"
                    >
                      <Check v-if="copiedKey === 'pairing_token'" class="h-3 w-3 text-emerald-500" />
                      <Copy v-else class="h-3 w-3" />
                      一键复制配对串
                    </button>
                  </div>
                  <pre class="max-h-24 overflow-auto break-all whitespace-pre-wrap rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.8)] p-2.5 font-mono text-[11px] text-[hsl(var(--foreground))]">{{ pairResult.pairing_token }}</pre>
                </div>

                <div class="grid gap-2 sm:grid-cols-2 text-[11px]">
                  <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.65)] px-2.5 py-2">
                    <div class="flex items-center justify-between text-[hsl(var(--muted-foreground))]">
                      <span>主站地址</span>
                      <button
                        type="button"
                        class="text-[hsl(var(--primary))] hover:underline cursor-pointer"
                        @click="copyText(pairResult.origin_url, 'origin_url', '主站地址')"
                      >
                        复制
                      </button>
                    </div>
                    <div class="mt-0.5 truncate font-mono text-[hsl(var(--foreground))]" :title="pairResult.origin_url">
                      {{ pairResult.origin_url }}
                    </div>
                  </div>
                  <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.65)] px-2.5 py-2">
                    <div class="flex items-center justify-between text-[hsl(var(--muted-foreground))]">
                      <span>一次性配对码</span>
                      <button
                        type="button"
                        class="text-[hsl(var(--primary))] hover:underline cursor-pointer"
                        @click="copyText(pairResult.pair_code, 'pair_code', '配对码')"
                      >
                        复制
                      </button>
                    </div>
                    <div class="mt-0.5 truncate font-mono text-[hsl(var(--foreground))]" :title="pairResult.pair_code">
                      {{ pairResult.pair_code }}
                    </div>
                  </div>
                </div>

                <!-- 30 秒首启自动配对部署命令生成器（默认折叠，一键展开复制） -->
                <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.7)] p-2.5 space-y-2.5">
                  <button
                    type="button"
                    class="flex w-full items-center justify-between gap-2 text-left text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer"
                    @click="showBootstrapSnippet = !showBootstrapSnippet"
                  >
                    <span class="inline-flex items-center gap-1.5">
                      <Terminal class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                      30 秒首启自动配对命令（Docker / Compose / 二进制）
                    </span>
                    <ChevronUp v-if="showBootstrapSnippet" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                    <ChevronDown v-else class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                  </button>

                  <div v-if="showBootstrapSnippet" class="space-y-2.5 pt-1">
                    <div class="grid gap-2 sm:grid-cols-2">
                      <div class="space-y-1">
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">节点备注名（STRMEDGE_NODE_NAME）</label>
                        <Input v-model="snippetOpts.nodeName" class="h-8 text-xs" placeholder="例如：香港边缘-01" />
                      </div>
                      <div class="space-y-1">
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">边缘节点镜像名（可自建或填私有仓地址）</label>
                        <Input
                          v-model="snippetOpts.image"
                          data-testid="edge-image-input"
                          class="h-8 text-xs font-mono"
                          placeholder="strmedge:latest（或自建镜像地址）"
                        />
                      </div>
                    </div>

                    <div class="grid gap-2 sm:grid-cols-3">
                      <div class="space-y-1 sm:col-span-1">
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">边缘回调 IP / 域名（可选）</label>
                        <Input
                          v-model="snippetOpts.edgeHost"
                          data-testid="edge-host-input"
                          class="h-8 text-xs font-mono"
                          placeholder="如 100.64.0.8"
                        />
                      </div>
                      <div class="space-y-1">
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">反代端口（默认 8097）</label>
                        <Input v-model.number="snippetOpts.proxyPort" type="number" min="1" max="65535" class="h-8 text-xs font-mono" />
                      </div>
                      <div class="space-y-1">
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">管理/回调端口（默认 8098）</label>
                        <Input v-model.number="snippetOpts.adminPort" type="number" min="1" max="65535" class="h-8 text-xs font-mono" />
                      </div>
                    </div>

                    <p
                      v-if="edgeWebhookPreview.error"
                      data-testid="edge-webhook-loopback-error"
                      class="rounded-lg border border-rose-500/40 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-700 dark:text-rose-300"
                    >
                      {{ edgeWebhookPreview.error }}
                    </p>
                    <p
                      v-else-if="edgeWebhookPreview.webhookUrl"
                      class="text-[11px] text-[hsl(var(--muted-foreground))]"
                    >
                      已自动拼装失效回调：<code class="font-mono text-[hsl(var(--foreground))]">{{ edgeWebhookPreview.webhookUrl }}</code>
                    </p>

                    <div class="flex flex-wrap items-center justify-between gap-2">
                      <div class="inline-flex rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] p-0.5 text-[11px]">
                        <button
                          type="button"
                          class="rounded-md px-2 py-0.5 transition cursor-pointer"
                          :class="snippetKind === 'compose' ? 'bg-[hsl(var(--background))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                          @click="snippetKind = 'compose'"
                        >
                          docker-compose.yml
                        </button>
                        <button
                          type="button"
                          class="rounded-md px-2 py-0.5 transition cursor-pointer"
                          :class="snippetKind === 'docker' ? 'bg-[hsl(var(--background))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                          @click="snippetKind = 'docker'"
                        >
                          docker run
                        </button>
                        <button
                          type="button"
                          class="rounded-md px-2 py-0.5 transition cursor-pointer"
                          :class="snippetKind === 'binary' ? 'bg-[hsl(var(--background))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                          @click="snippetKind = 'binary'"
                        >
                          二进制直接启动
                        </button>
                      </div>

                      <button
                        type="button"
                        class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                        @click="copyText(bootstrapSnippet, 'bootstrap_snippet', '部署命令')"
                      >
                        <Check v-if="copiedKey === 'bootstrap_snippet'" class="h-3 w-3 text-emerald-500" />
                        <Copy v-else class="h-3 w-3" />
                        复制部署命令
                      </button>
                    </div>

                    <div
                      v-if="snippetKind !== 'binary'"
                      class="space-y-1.5 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs leading-relaxed text-amber-800 dark:text-amber-200"
                    >
                      <div class="flex flex-wrap items-center justify-between gap-2">
                        <span class="inline-flex items-center gap-1.5 font-semibold">
                          <AlertTriangle class="h-3.5 w-3.5" />
                          首次启动前必做
                        </span>
                        <button
                          type="button"
                          class="inline-flex cursor-pointer items-center gap-1 font-medium hover:underline"
                          @click="copyText(dockerPrepCommand, 'docker_prep', '准备命令')"
                        >
                          <Check v-if="copiedKey === 'docker_prep'" class="h-3 w-3" />
                          <Copy v-else class="h-3 w-3" />
                          复制准备命令
                        </button>
                      </div>
                      <p>1. 在启动节点的目录里，以管理员身份运行以下命令。它会创建数据目录，让用户 10001 可以读写文件。跳过这步会报数据库权限错误 14。</p>
                      <pre class="overflow-x-auto rounded-md bg-amber-500/10 px-2 py-1.5 font-mono text-[11px]">{{ dockerPrepCommand }}</pre>
                      <p>2. 把下方的管理密码（<code class="break-all">STRMEDGE_ADMIN_TOKEN</code>）改成你自己的 16 位以上强密码，再启动节点。</p>
                    </div>

                    <pre
                      data-testid="edge-bootstrap-snippet"
                      class="max-h-44 overflow-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-2.5 font-mono text-[11px] leading-relaxed text-[hsl(var(--foreground))]"
                    >{{ bootstrapSnippet }}</pre>
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      配对码只能使用一次。配对成功后，节点会自动保存密钥，重启时无需保留配对码 <code class="font-mono">STRMEDGE_PAIR_TOKEN</code>。
                    </p>
                  </div>
                </div>

                <!-- 5s 握手自动变绿状态卡 -->
                <div
                  v-if="pairedNode"
                  data-testid="edge-handshake-success"
                  class="flex items-center justify-between gap-2 rounded-xl border border-emerald-500/45 bg-emerald-500/12 px-3 py-2.5 text-xs text-emerald-700 dark:text-emerald-300"
                >
                  <div class="flex items-center gap-2 font-semibold">
                    <Check class="h-4 w-4 shrink-0" />
                    <span>节点「{{ pairedNode.name || pairedNode.node_id }}」已自动连线成功！</span>
                  </div>
                  <Button size="sm" variant="outline" class="h-7 text-xs" @click="emit('close')">完成</Button>
                </div>
                <div
                  v-else-if="handshakePolling"
                  data-testid="edge-handshake-polling"
                  class="flex items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.6)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
                >
                  <Loader2 class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
                  <span>正在等待边缘节点完成首启握手（每 5 秒自动检测，最长 3 分钟）...</span>
                </div>
              </div>
            </template>

            <!-- 2. Create / Edit Mode -->
            <template v-else-if="currentMode === 'create' || currentMode === 'edit'">
              <div class="space-y-1">
                <label class="field-label mb-0">节点名称</label>
                <Input v-model="nodeForm.name" maxlength="128" placeholder="例如：香港 BGP 节点 01 / 家庭旁路由网关" />
              </div>

              <div class="space-y-2">
                <label class="field-label mb-0">授权范围</label>
                <div class="grid gap-2.5 sm:grid-cols-2">
                  <button
                    type="button"
                    class="rounded-xl border p-3 text-left transition cursor-pointer"
                    :class="
                      nodeForm.scope === 'redirect_only'
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]'
                        : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'
                    "
                    @click="nodeForm.scope = 'redirect_only'"
                  >
                    <div class="flex items-center justify-between gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>仅 302 直链</span>
                      <span class="pill pill--success">默认</span>
                    </div>
                    <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      仅返回直链与缓存有效期，流式网盘统一通过 <code class="font-mono">/dl2/</code> 回源代理。
                    </p>
                  </button>

                  <button
                    type="button"
                    class="rounded-xl border p-3 text-left transition cursor-pointer"
                    :class="
                      nodeForm.scope === 'stream_headers'
                        ? 'border-amber-500/70 bg-amber-500/10'
                        : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'
                    "
                    @click="nodeForm.scope = 'stream_headers'"
                  >
                    <div class="flex items-center justify-between gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>授权上游拉流头</span>
                      <span class="pill pill--warning">高敏</span>
                    </div>
                    <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      允许此节点在内存中短暂保存网盘登录信息和播放来源，以便直接从网盘读取视频。
                    </p>
                  </button>
                </div>
              </div>

              <!-- Strong security warning when stream_headers is selected -->
              <div
                v-if="nodeForm.scope === 'stream_headers'"
                class="flex items-start gap-2.5 rounded-xl border border-rose-500/40 bg-rose-500/10 p-3 text-xs leading-relaxed text-rose-700 dark:border-rose-400/35 dark:bg-rose-500/15 dark:text-rose-200"
              >
                <ShieldAlert class="mt-0.5 h-4 w-4 shrink-0 text-rose-600 dark:text-rose-300" />
                <div>
                  <div class="font-semibold">安全警告：授权上游拉流头</div>
                  <p class="mt-0.5 text-[11px] opacity-95">
                    仅限 HTTPS / VPN / 局域网受控链路使用，建议配合下方来源 IP 白名单锁死调用来源！严禁在公网明文 HTTP 环境下启用此授权。
                  </p>
                </div>
              </div>

              <!-- Per-node independent relay quota (only when stream_headers is selected) -->
              <div
                v-if="nodeForm.scope === 'stream_headers'"
                data-testid="edge-node-quota-section"
                class="space-y-3 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.25)] p-3"
              >
                <div class="grid gap-3 sm:grid-cols-2">
                  <div class="space-y-1">
                    <label class="field-label mb-0">该节点中转带宽上限（Mbps）</label>
                    <Input
                      v-model="nodeForm.max_proxy_mbps"
                      type="number"
                      min="0"
                      max="10000"
                      data-testid="edge-node-max-proxy-mbps"
                      placeholder="留空继承默认，填 0 暂停中转"
                    />
                    <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      只管这台边缘服务器自己的带宽，按它的实际宽带直接填（如 200M 机器填 180），填 0 表示暂停该节点中转。
                    </p>
                  </div>
                  <div class="space-y-1">
                    <label class="field-label mb-0">该节点最大同时中转路数</label>
                    <Input
                      v-model="nodeForm.max_proxy_streams"
                      type="number"
                      min="0"
                      max="64"
                      data-testid="edge-node-max-proxy-streams"
                      placeholder="留空继承默认，填 0 暂停中转"
                    />
                    <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      该节点最多同时中转几部影片，所有节点路数合计不超过授权上限。
                    </p>
                  </div>
                </div>
                <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                  两项同时留空时，该节点会自动沿用主服务器的本机中转带宽与路数上限；如需单独限制，请同时填写两项。
                </p>
                <p
                  v-if="showDisabledInheritedWarning"
                  role="status"
                  data-testid="edge-node-quota-disabled-warning"
                  class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200"
                >
                  主服务器当前本机中转上限为 0，留空会让该节点也暂停中转。如需让该节点独立中转，请同时填写带宽和路数（均大于 0）。
                </p>
                <p
                  v-if="nodeQuotaError"
                  role="alert"
                  data-testid="edge-node-quota-error"
                  class="text-[11px] font-medium text-amber-700 dark:text-amber-300"
                >
                  {{ nodeQuotaError }}
                </p>
              </div>

              <div class="space-y-1">
                <label class="field-label mb-0">来源 IP 白名单（可选）</label>
                <Input
                  v-model="nodeForm.allowed_cidrs"
                  maxlength="512"
                  placeholder="例如：203.0.113.10/32,10.0.0.0/8（留空不限制来源 IP）"
                />
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  多个 IP 或网段用英文逗号分隔；仅命中白名单的来源 IP 才允许调用 <code class="font-mono">/api/dl2/edge/resolve</code>。
                </p>
              </div>

              <div class="space-y-1">
                <label class="field-label mb-0">缓存失效回调地址（可选）</label>
                <Input
                  v-model="nodeForm.invalidate_webhook_url"
                  maxlength="512"
                  placeholder="例如：https://edge.example.com:8098/api/edge/invalidate"
                />
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  云盘文件删改、账号凭据失效或 302 策略变更时，主站将异步推送 HMAC 签名失效通知（出网严格执行逐跳 SSRF 校验）。
                </p>
              </div>

              <div class="grid gap-3 sm:grid-cols-2">
                <div class="space-y-1">
                  <label class="field-label mb-0">节点管理台地址（可选）</label>
                  <Input
                    v-model="nodeForm.admin_url"
                    maxlength="512"
                    placeholder="例如：http://192.168.1.100:8098"
                  />
                  <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    配置后在节点卡片显示「管理台」快捷外链按钮，不耦合节点内部配置。
                  </p>
                </div>
                <div class="space-y-1">
                  <label class="field-label mb-0">分组 / 区域标签（可选）</label>
                  <Input
                    v-model="nodeForm.group_name"
                    maxlength="64"
                    placeholder="例如：香港 BGP / 家庭局域网"
                  />
                  <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    便于多节点场景按区域或业务归类识别与分组清缓存。
                  </p>
                </div>
              </div>

              <div class="modal-inset flex items-center justify-between rounded-xl px-3.5 py-2.5">
                <div>
                  <div class="text-xs font-medium text-[hsl(var(--foreground))]">启用该边缘节点</div>
                  <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    停用后，该节点将无法获取播放链接，也不再接收缓存失效通知。
                  </p>
                </div>
                <ToggleSwitch v-model="nodeForm.enabled" />
              </div>

              <!-- 折叠式高级车队防风控护栏（默认折叠，个人用户零负担） -->
              <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.22)] p-3 space-y-3">
                <button
                  type="button"
                  class="flex w-full items-center justify-between gap-2 text-left text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer"
                  @click="showAdvancedGuardrails = !showAdvancedGuardrails"
                >
                  <span class="inline-flex items-center gap-1.5">
                    <SlidersHorizontal class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                    高级车队防风控护栏（网盘白名单 · 单节点每秒请求限流，默认留空不限）
                  </span>
                  <ChevronUp v-if="showAdvancedGuardrails" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                  <ChevronDown v-else class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                </button>

                <div v-if="showAdvancedGuardrails" class="space-y-3 pt-1">
                  <div class="space-y-1.5">
                    <div class="flex items-center justify-between gap-2">
                      <label class="field-label mb-0">允许解析的网盘白名单（留空 = 全部放行）</label>
                      <button
                        v-if="nodeForm.allowed_drives.trim()"
                        type="button"
                        class="text-[11px] text-[hsl(var(--primary))] hover:underline cursor-pointer"
                        @click="nodeForm.allowed_drives = ''"
                      >
                        清空不限
                      </button>
                    </div>
                    <div class="flex flex-wrap gap-1.5">
                      <button
                        v-for="item in visibleDriveWhitelistOptions"
                        :key="item.key"
                        type="button"
                        class="rounded-full border px-2.5 py-1 text-[11px] transition cursor-pointer"
                        :class="
                          isDriveAllowedSelected(item.key)
                            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] font-semibold text-[hsl(var(--foreground))]'
                            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                        "
                        @click="toggleAllowedDrive(item.key)"
                      >
                        {{ item.label }}
                      </button>
                    </div>
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      留空时可使用全部支持的网盘。勾选后，该节点只能获取所选网盘的播放链接。
                    </p>
                  </div>

                  <div class="space-y-1.5">
                    <label class="field-label mb-0">单节点每秒解析上限（0 = 不限）</label>
                    <div class="flex flex-wrap items-center gap-2">
                      <Input
                        v-model.number="nodeForm.max_resolve_qps"
                        type="number"
                        min="0"
                        max="10000"
                        class="w-32 font-mono text-xs"
                      />
                      <div class="flex flex-wrap gap-1.5 text-[11px]">
                        <button
                          v-for="preset in [0, 5, 20, 50]"
                          :key="preset"
                          type="button"
                          class="rounded-lg border px-2 py-1 transition cursor-pointer"
                          :class="
                            Number(nodeForm.max_resolve_qps) === preset
                              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-semibold text-[hsl(var(--foreground))]'
                              : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                          "
                          @click="nodeForm.max_resolve_qps = preset"
                        >
                          {{ preset === 0 ? '不限' : `每秒 ${preset} 次` }}
                        </button>
                      </div>
                    </div>
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      限制此节点每秒获取播放链接的次数，避免网盘限制账号。超过上限的请求会被拒绝，不影响连通性检查和在线状态更新。
                    </p>
                  </div>
                </div>
              </div>
            </template>

            <!-- 3. One-time Secret Display Mode -->
            <template v-else-if="currentMode === 'secret' && displayedSecret">
              <div class="flex items-start gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-800 dark:border-amber-400/35 dark:bg-amber-500/12 dark:text-amber-200">
                <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
                <div>
                  <div class="font-semibold">请立即妥善保存节点密钥</div>
                  <p class="mt-0.5 text-[11px] opacity-95">
                    主站仅加密存储密钥摘要与密文，明文 <code class="font-mono">node_secret</code> <b>仅在本次弹窗展示一次</b>。关闭后若遗失，可通过「轮换密钥」重新签发。
                  </p>
                </div>
              </div>

              <div
                v-if="displayedSecret.rotated && (displayedSecret.graceSeconds || 0) > 0"
                class="rounded-xl border border-emerald-500/35 bg-emerald-500/10 px-3 py-2.5 text-xs text-emerald-800 dark:text-emerald-200"
              >
                <div class="font-semibold">已开启 {{ displayedSecret.graceSeconds }} 秒双密钥平滑过渡窗口</div>
                <p class="mt-0.5 text-[11px] opacity-95">
                  在过渡期截止（<code class="font-mono">{{ displayedSecret.prevSecretExpiresAt || '-' }}</code>）前，旧密钥与上方新密钥均可正常鉴权播放；请在窗口内前往边缘节点管理台替换新密钥以实现零中断切换。
                </p>
              </div>

              <div class="space-y-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3.5 text-xs">
                <div>
                  <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>节点名称</span>
                  </div>
                  <div class="mt-0.5 font-semibold text-[hsl(var(--foreground))]">{{ displayedSecret.nodeName }}</div>
                </div>

                <div>
                  <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>节点 ID</span>
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                      @click="copyText(displayedSecret.nodeId, 'sec_node_id', '节点 ID')"
                    >
                      <Check v-if="copiedKey === 'sec_node_id'" class="h-3 w-3 text-emerald-500" />
                      <Copy v-else class="h-3 w-3" />
                      复制
                    </button>
                  </div>
                  <div class="mt-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs text-[hsl(var(--foreground))] select-all">
                    {{ displayedSecret.nodeId }}
                  </div>
                </div>

                <div>
                  <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>签名密钥</span>
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                      @click="copyText(displayedSecret.secret, 'sec_raw', '节点密钥')"
                    >
                      <Check v-if="copiedKey === 'sec_raw'" class="h-3 w-3 text-emerald-500" />
                      <Copy v-else class="h-3 w-3" />
                      复制密钥
                    </button>
                  </div>
                  <div class="mt-1 break-all rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-2 font-mono text-xs text-[hsl(var(--foreground))] select-all">
                    {{ displayedSecret.secret }}
                  </div>
                </div>
              </div>
            </template>

            <!-- 4. Rotate Secret Confirm Mode -->
            <template v-else-if="currentMode === 'rotate_confirm' && props.node">
              <div class="flex items-start gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3.5 text-xs leading-relaxed text-amber-800 dark:border-amber-400/35 dark:bg-amber-500/12 dark:text-amber-200">
                <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
                <div class="space-y-1">
                  <div class="font-semibold">确认轮换「{{ props.node.name }}」的 HMAC 密钥？</div>
                  <p class="text-[11px] opacity-95">
                    将生成全新 256-bit 密钥。为防旧密钥泄露时被顺藤摸瓜窃取新密钥，主站绝不在明文心跳里自动下发新密钥，建议多用户在线时开启双密钥过渡宽限期后平滑更新边缘端配置。
                  </p>
                </div>
              </div>

              <div class="space-y-2">
                <label class="field-label mb-0">旧密钥平滑过渡窗口</label>
                <div class="grid gap-2 sm:grid-cols-3">
                  <button
                    type="button"
                    class="rounded-xl border p-2.5 text-left transition cursor-pointer"
                    :class="rotateGraceSeconds === 300 ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'"
                    @click="rotateGraceSeconds = 300"
                  >
                    <div class="text-xs font-semibold text-[hsl(var(--foreground))]">平滑过渡 5 分钟</div>
                    <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">300s 双密钥并行（车队推荐）</div>
                  </button>
                  <button
                    type="button"
                    class="rounded-xl border p-2.5 text-left transition cursor-pointer"
                    :class="rotateGraceSeconds === 900 ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'"
                    @click="rotateGraceSeconds = 900"
                  >
                    <div class="text-xs font-semibold text-[hsl(var(--foreground))]">平滑过渡 15 分钟</div>
                    <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">900s 充裕窗口滚动替换</div>
                  </button>
                  <button
                    type="button"
                    class="rounded-xl border p-2.5 text-left transition cursor-pointer"
                    :class="rotateGraceSeconds === 0 ? 'border-rose-500/70 bg-rose-500/10' : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.35)]'"
                    @click="rotateGraceSeconds = 0"
                  >
                    <div class="text-xs font-semibold text-[hsl(var(--foreground))]">立即失效 (0s)</div>
                    <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">应急吊销泄露密钥</div>
                  </button>
                </div>
              </div>

              <div class="modal-inset rounded-xl px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]">
                节点标识：<code class="font-mono text-[hsl(var(--foreground))]">{{ props.node.node_id }}</code>
              </div>
            </template>

            <!-- 5. Delete Confirm Mode -->
            <template v-else-if="currentMode === 'delete' && props.node">
              <div class="flex items-start gap-2.5 rounded-xl border border-rose-500/40 bg-rose-500/10 p-3.5 text-xs leading-relaxed text-rose-700 dark:border-rose-400/35 dark:bg-rose-500/15 dark:text-rose-200">
                <ShieldAlert class="mt-0.5 h-4 w-4 shrink-0" />
                <div class="space-y-1">
                  <div class="font-semibold">确认吊销并彻底删除节点「{{ props.node.name }}」？</div>
                  <p class="text-[11px] opacity-95">
                    删除后，此节点的访问凭据将立即失效，无法再获取播放链接或接收缓存失效通知。
                  </p>
                </div>
              </div>
            </template>
          </div>

          <!-- Footer -->
          <div class="modal-footer relative z-10 flex items-center justify-end gap-2 px-4 py-3 sm:px-5">
            <template v-if="currentMode === 'pairing'">
              <Button variant="outline" size="sm" class="modal-btn rounded-xl" :disabled="submitting" @click="emit('close')">
                关闭
              </Button>
              <Button size="sm" class="rounded-xl" :disabled="submitting" @click="handleGeneratePairing">
                <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <RefreshCw v-else-if="pairResult" class="mr-1.5 h-3.5 w-3.5" />
                <Link2 v-else class="mr-1.5 h-3.5 w-3.5" />
                {{ pairResult ? '重新生成配对码' : '生成 10 分钟一次性配对码' }}
              </Button>
            </template>

            <template v-else-if="currentMode === 'create' || currentMode === 'edit'">
              <Button variant="outline" size="sm" class="modal-btn rounded-xl" :disabled="submitting" @click="emit('close')">
                取消
              </Button>
              <Button size="sm" class="rounded-xl" :disabled="submitting || Boolean(nodeQuotaError)" @click="handleSaveNode">
                <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                {{ currentMode === 'create' ? '创建并生成密钥' : '保存修改' }}
              </Button>
            </template>

            <template v-else-if="currentMode === 'secret'">
              <Button size="sm" class="rounded-xl" @click="emit('close')">
                我已保存密钥，关闭
              </Button>
            </template>

            <template v-else-if="currentMode === 'rotate_confirm'">
              <Button variant="outline" size="sm" class="modal-btn rounded-xl" :disabled="submitting" @click="emit('close')">
                取消
              </Button>
              <Button size="sm" class="rounded-xl" :disabled="submitting" @click="handleConfirmRotate">
                <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                确认轮换密钥
              </Button>
            </template>

            <template v-else-if="currentMode === 'delete'">
              <Button variant="outline" size="sm" class="modal-btn rounded-xl" :disabled="submitting" @click="emit('close')">
                取消
              </Button>
              <Button variant="destructive" size="sm" class="rounded-xl" :disabled="submitting" @click="handleConfirmDelete">
                <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                确认吊销删除
              </Button>
            </template>
          </div>
        </BaseModal>
</template>
