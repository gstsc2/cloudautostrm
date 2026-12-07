<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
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
  rotateEdgeNodeSecret,
  updateEdgeNode,
} from '@/api/edgeGateway'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type {
  EdgeGatewayNode,
  EdgeGatewayScope,
  EdgeNodeUpdatePayload,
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
  node?: EdgeGatewayNode | null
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
const showBootstrapSnippet = ref(false)
const snippetKind = ref<'docker' | 'compose' | 'binary'>('docker')
const snippetOpts = reactive({
  nodeName: 'strmedge-edge-01',
  webhookUrl: '',
})
const nowMs = ref(Date.now())
let countdownTimer: ReturnType<typeof setInterval> | null = null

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
  enabled: true,
})
const showAdvancedGuardrails = ref(false)
const rotateGraceSeconds = ref<number>(300)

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

function startCountdown() {
  stopCountdown()
  nowMs.value = Date.now()
  countdownTimer = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
}

onBeforeUnmount(() => {
  stopCountdown()
})

watch(
  () => [props.open, props.mode, props.node, props.initialSecret] as const,
  ([isOpen, nextMode, targetNode, initSecret]) => {
    copiedKey.value = null
    if (!isOpen) {
      stopCountdown()
      return
    }
    currentMode.value = nextMode
    if (nextMode === 'pairing') {
      pairForm.scope = 'redirect_only'
      pairForm.origin_url = ''
      pairResult.value = null
      showBootstrapSnippet.value = false
      snippetKind.value = 'docker'
      snippetOpts.nodeName = 'strmedge-edge-01'
      snippetOpts.webhookUrl = ''
      stopCountdown()
    } else if (nextMode === 'create') {
      nodeForm.name = ''
      nodeForm.scope = 'redirect_only'
      nodeForm.group_name = ''
      nodeForm.admin_url = ''
      nodeForm.allowed_cidrs = ''
      nodeForm.invalidate_webhook_url = ''
      nodeForm.allowed_drives = ''
      nodeForm.max_resolve_qps = 0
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
      nodeForm.enabled = Boolean(targetNode.enabled)
      showAdvancedGuardrails.value = Boolean(nodeForm.allowed_drives.trim() || nodeForm.max_resolve_qps > 0)
    } else if (nextMode === 'rotate_confirm') {
      rotateGraceSeconds.value = 300
    } else if (nextMode === 'secret') {
      displayedSecret.value = initSecret ? { ...initSecret } : null
    }
  },
  { immediate: true },
)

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

function shellQuote(val: string): string {
  return `'${val.replace(/'/g, `'\\''`)}'`
}

const bootstrapSnippet = computed(() => {
  if (!pairResult.value) return ''
  const token = pairResult.value.pairing_token
  const nodeName = snippetOpts.nodeName.trim() || 'strmedge-edge-01'
  const webhook = snippetOpts.webhookUrl.trim()

  if (snippetKind.value === 'docker') {
    const lines = [
      'docker run -d --name strmedge --restart unless-stopped \\',
      '  -p 8097:8097 -p 8098:8098 \\',
      '  -v ./strmedge-data:/data \\',
      '  -e STRMEDGE_DB=/data/strmedge.db \\',
      `  -e STRMEDGE_NODE_NAME=${shellQuote(nodeName)} \\`,
      `  -e STRMEDGE_PAIR_TOKEN=${shellQuote(token)} \\`,
    ]
    if (webhook) {
      lines.push(`  -e STRMEDGE_WEBHOOK_URL=${shellQuote(webhook)} \\`)
    }
    lines.push('  ghcr.io/strmedge/strmedge:v1.1.0')
    return lines.join('\n')
  }

  if (snippetKind.value === 'compose') {
    const lines = [
      'services:',
      '  strmedge:',
      '    image: ghcr.io/strmedge/strmedge:v1.1.0',
      '    container_name: strmedge',
      '    restart: unless-stopped',
      '    ports:',
      '      - "8097:8097"',
      '      - "8098:8098"',
      '    volumes:',
      '      - ./strmedge-data:/data',
      '    environment:',
      '      STRMEDGE_DB: /data/strmedge.db',
      `      STRMEDGE_NODE_NAME: ${JSON.stringify(nodeName)}`,
      `      STRMEDGE_PAIR_TOKEN: ${JSON.stringify(token)}`,
    ]
    if (webhook) {
      lines.push(`      STRMEDGE_WEBHOOK_URL: ${JSON.stringify(webhook)}`)
    }
    return lines.join('\n')
  }

  const envParts = [
    `STRMEDGE_NODE_NAME=${shellQuote(nodeName)}`,
    `STRMEDGE_PAIR_TOKEN=${shellQuote(token)}`,
  ]
  if (webhook) {
    envParts.push(`STRMEDGE_WEBHOOK_URL=${shellQuote(webhook)}`)
  }
  return `${envParts.join(' ')} \\\n  ./strmedge -db ./data/strmedge.db`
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
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(value)
    } else {
      const textarea = document.createElement('textarea')
      textarea.value = value
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      document.execCommand('copy')
      document.body.removeChild(textarea)
    }
    copiedKey.value = key
    toast.success(`已复制${label}`)
    setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = null
    }, 1800)
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

async function handleGeneratePairing() {
  submitting.value = true
  try {
    const trimmedOrigin = pairForm.origin_url.trim()
    const res = await createEdgePairing({
      scope: pairForm.scope,
      origin_url: trimmedOrigin ? trimmedOrigin : null,
    })
    pairResult.value = res
    startCountdown()
    toast.success('已生成 10 分钟一次性配对码')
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

  submitting.value = true
  try {
    if (currentMode.value === 'create') {
      const trimmedCidrs = nodeForm.allowed_cidrs.trim()
      const trimmedWebhook = nodeForm.invalidate_webhook_url.trim()
      const trimmedGroup = nodeForm.group_name.trim()
      const trimmedAdminUrl = nodeForm.admin_url.trim()
      const trimmedDrives = nodeForm.allowed_drives.trim()
      const qpsVal = Math.max(0, Math.min(10000, Math.floor(Number(nodeForm.max_resolve_qps || 0))))
      const created = await createEdgeNode({
        name: trimmedName,
        scope: nodeForm.scope,
        group_name: trimmedGroup ? trimmedGroup : null,
        admin_url: trimmedAdminUrl ? trimmedAdminUrl : null,
        allowed_cidrs: trimmedCidrs ? trimmedCidrs : null,
        invalidate_webhook_url: trimmedWebhook ? trimmedWebhook : null,
        allowed_drives: trimmedDrives ? trimmedDrives : null,
        max_resolve_qps: qpsVal,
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
      const payload: EdgeNodeUpdatePayload = {}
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

function handleOverlayClick() {
  if (submitting.value) return
  emit('close')
}

function handleDialogKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open && !submitting.value) {
    ev.preventDefault()
    emit('close')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      window.addEventListener('keydown', handleDialogKeydown)
    } else {
      window.removeEventListener('keydown', handleDialogKeydown)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleDialogKeydown)
})
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div
        v-if="props.open"
        role="dialog"
        aria-modal="true"
        class="modal-backdrop fixed inset-0 z-[80] flex items-end justify-center p-2 sm:items-center sm:p-5"
        @mousedown.self="handleOverlayClick"
      >
        <div class="modal-surface relative z-10 flex max-h-[91dvh] w-full max-w-[600px] flex-col overflow-hidden rounded-[24px] sm:max-h-[88dvh] sm:rounded-[28px]">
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
                生成 10 分钟有效的一次性配对串（Base64），供第三方边缘网关调用 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">POST /api/dl2/edge/register</code> 自动换取永久 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">node_id</code> 与 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">node_secret</code>，免手工拷贝密钥。
              </div>

              <div class="space-y-2">
                <label class="field-label mb-0">授权范围（Scope）</label>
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
                      仅下发 CDN 直链与 TTL；需 Cookie 的流式盘自动通过 <code class="font-mono">/dl2/</code> 回源，绝不暴露网盘凭据。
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
                  <div class="font-semibold">高敏安全警告：已选择「授权上游拉流头（stream_headers）」</div>
                  <p class="mt-0.5 text-[11px] opacity-95">
                    该级别允许主站向此节点内存短期返回网盘 Cookie / Referer 等上游请求头。<b>仅限 HTTPS / VPN / 局域网受控链路使用</b>，注册完成后强烈建议编辑节点配置来源 IP 白名单（<code class="font-mono">allowed_cidrs</code>）锁死调用来源！
                  </p>
                </div>
              </div>

              <div class="space-y-1">
                <label class="field-label mb-0">主站访问基址（origin_url，可选）</label>
                <Input
                  v-model="pairForm.origin_url"
                  placeholder="留空则由服务端按当前请求地址自动派生（如 https://nas.example.com:5116）"
                />
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  若通过内网端口管理但边缘节点从公网/VPN 回连，建议显式填写边缘节点可达的 HTTPS 基址。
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
                      {{ pairResult.scope === 'stream_headers' ? 'stream_headers' : 'redirect_only' }}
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
                    <span>Base64 一键配对串（pairing_token · 推荐直接复制）</span>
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
                      <span>主站地址 (origin_url)</span>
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
                      <span>一次性配对码 (pair_code)</span>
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
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">节点名称（STRMEDGE_NODE_NAME）</label>
                        <Input v-model="snippetOpts.nodeName" class="h-8 text-xs" placeholder="strmedge-edge-01" />
                      </div>
                      <div class="space-y-1">
                        <label class="text-[11px] text-[hsl(var(--muted-foreground))]">失效 Webhook（可选，STRMEDGE_WEBHOOK_URL）</label>
                        <Input
                          v-model="snippetOpts.webhookUrl"
                          class="h-8 text-xs"
                          placeholder="http://<节点IP>:8098/api/edge/invalidate"
                        />
                      </div>
                    </div>

                    <div class="flex flex-wrap items-center justify-between gap-2">
                      <div class="inline-flex rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] p-0.5 text-[11px]">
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
                          :class="snippetKind === 'compose' ? 'bg-[hsl(var(--background))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                          @click="snippetKind = 'compose'"
                        >
                          Compose
                        </button>
                        <button
                          type="button"
                          class="rounded-md px-2 py-0.5 transition cursor-pointer"
                          :class="snippetKind === 'binary' ? 'bg-[hsl(var(--background))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                          @click="snippetKind = 'binary'"
                        >
                          二进制首启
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

                    <pre class="max-h-40 overflow-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-2.5 font-mono text-[11px] leading-relaxed text-[hsl(var(--foreground))]">{{ bootstrapSnippet }}</pre>
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      <code class="font-mono">STRMEDGE_PAIR_TOKEN</code> 仅首启一次性消费（10 分钟有效），配对成功后自动持久化至边缘本地 SQLite，后续重启幂等跳过；建议首次启动后从编排环境变量中移除。
                    </p>
                  </div>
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
                <label class="field-label mb-0">授权范围（Scope）</label>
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
                      仅返回直链与 TTL，流式网盘统一通过 <code class="font-mono">/dl2/</code> 回源代理。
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
                      允许短期内存下发上游拉流请求头（Cookie/Referer），供边缘节点零拷贝直拉 CDN。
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
                  <div class="font-semibold">安全警告：授权上游拉流头（stream_headers）</div>
                  <p class="mt-0.5 text-[11px] opacity-95">
                    仅限 HTTPS / VPN / 局域网受控链路使用，建议配合下方来源 IP 白名单（<code class="font-mono">allowed_cidrs</code>）锁死调用来源！严禁在公网明文 HTTP 环境下启用此授权。
                  </p>
                </div>
              </div>

              <div class="space-y-1">
                <label class="field-label mb-0">来源 IP 白名单（allowed_cidrs，可选）</label>
                <Input
                  v-model="nodeForm.allowed_cidrs"
                  maxlength="512"
                  placeholder="例如：203.0.113.10/32,10.0.0.0/8（留空不限制来源 IP）"
                />
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  多个 CIDR 用英文逗号分隔；仅命中白名单的来源 IP 才允许调用 <code class="font-mono">/api/dl2/edge/resolve</code>。
                </p>
              </div>

              <div class="space-y-1">
                <label class="field-label mb-0">缓存失效 Webhook 地址（invalidate_webhook_url，可选）</label>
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
                  <label class="field-label mb-0">节点管理台地址（admin_url，可选）</label>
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
                  <label class="field-label mb-0">分组 / 区域标签（group_name，可选）</label>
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
                    停用后，该节点调用解析接口将立即被 403 拒绝且不再接收失效 Webhook。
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
                    高级车队防风控护栏（网盘白名单 · 单节点 QPS 限流，默认留空不限）
                  </span>
                  <ChevronUp v-if="showAdvancedGuardrails" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                  <ChevronDown v-else class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                </button>

                <div v-if="showAdvancedGuardrails" class="space-y-3 pt-1">
                  <div class="space-y-1.5">
                    <div class="flex items-center justify-between gap-2">
                      <label class="field-label mb-0">允许解析的网盘白名单（allowed_drives，留空 = 全部放行）</label>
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
                        v-for="item in DRIVE_WHITELIST_OPTIONS"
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
                      未选中任何网盘表示放行全部受支持网盘；勾选后仅允许解析对应网盘（其余返回 <code class="font-mono">403 EDGE_DRIVE_FORBIDDEN</code>）。
                    </p>
                  </div>

                  <div class="space-y-1.5">
                    <label class="field-label mb-0">单节点每秒解析上限（max_resolve_qps，0 = 不限）</label>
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
                          {{ preset === 0 ? '不限' : `${preset} QPS` }}
                        </button>
                      </div>
                    </div>
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      采用令牌桶限流保护主站网盘账号不被单台异常节点打爆风控，超限返回 <code class="font-mono">429 EDGE_RATE_LIMITED</code>（不影响 <code class="font-mono">__ping__</code> 与心跳）。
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
                  <div class="font-semibold">请立即妥善保存节点密钥（node_secret）</div>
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
                    <span>节点 ID（node_id / X-Edge-Node）</span>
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
                    <span>HMAC 密钥（node_secret）</span>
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
                <label class="field-label mb-0">旧密钥过渡策略（grace_seconds）</label>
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
                  <div class="font-semibold">确认吊销并永久删除节点「{{ props.node.name }}」？</div>
                  <p class="text-[11px] opacity-95">
                    删除后该节点的 HMAC 凭据将立即吊销，所有来自 <code class="font-mono">{{ props.node.node_id }}</code> 的解析请求都会返回 401，且主站将停止向其推送缓存失效 Webhook。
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
              <Button size="sm" class="rounded-xl" :disabled="submitting" @click="handleSaveNode">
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
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
