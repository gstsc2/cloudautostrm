<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  AlertTriangle,
  BookOpen,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  KeyRound,
  Link2,
  Network,
  Pencil,
  Plus,
  RefreshCw,
  ShieldCheck,
  ShieldAlert,
  Trash2,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { fetchEdgeNodes, updateEdgeNode } from '@/api/edgeGateway'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { EdgeGatewayNode } from '@/types/edgeGateway'
import EdgeNodeDialog, { type EdgeDialogMode } from './EdgeNodeDialog.vue'
import { useDl302Context } from './useDl302State'

const { canWrite } = useDl302Context()
const { toast } = useToast()

const loading = ref(false)
const nodes = ref<EdgeGatewayNode[]>([])
const togglingIds = reactive<Record<string, boolean>>({})
const copiedNodeId = ref<string | null>(null)
const showProtocolGuide = ref(false)

const dialogState = reactive<{
  open: boolean
  mode: EdgeDialogMode
  node: EdgeGatewayNode | null
}>({
  open: false,
  mode: 'pairing',
  node: null,
})

const enabledCount = computed(() => nodes.value.filter((n) => n.enabled).length)
const streamHeadersCount = computed(() => nodes.value.filter((n) => n.scope === 'stream_headers').length)
const webhookCount = computed(() => nodes.value.filter((n) => Boolean(n.invalidate_webhook_url)).length)

function formatTs(raw: string | null | undefined): string {
  const dt = parseServerDate(raw)
  return dt ? dt.toLocaleString('zh-CN', { hour12: false }) : ''
}

function hasSecretIssue(node: EdgeGatewayNode): boolean {
  if (!node.has_secret) return true
  return node.secret_status === 'corrupted' || node.secret_status === 'empty'
}

async function loadNodes() {
  loading.value = true
  try {
    nodes.value = await fetchEdgeNodes()
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载边缘网关节点失败'))
  } finally {
    loading.value = false
  }
}

function openDialog(mode: EdgeDialogMode, node: EdgeGatewayNode | null = null) {
  dialogState.mode = mode
  dialogState.node = node
  dialogState.open = true
}

async function handleToggleEnabled(node: EdgeGatewayNode, nextEnabled: boolean) {
  if (!canWrite.value || togglingIds[node.node_id]) return
  togglingIds[node.node_id] = true
  try {
    const updated = await updateEdgeNode(node.node_id, { enabled: nextEnabled })
    const idx = nodes.value.findIndex((item) => item.node_id === node.node_id)
    if (idx >= 0) {
      nodes.value[idx] = updated
    } else {
      await loadNodes()
    }
    toast.success(`节点「${node.name}」已${nextEnabled ? '启用' : '停用'}`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '切换节点状态失败'))
  } finally {
    togglingIds[node.node_id] = false
  }
}

async function copyNodeId(nodeId: string) {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(nodeId)
    }
    copiedNodeId.value = nodeId
    toast.success('已复制节点 ID')
    setTimeout(() => {
      if (copiedNodeId.value === nodeId) copiedNodeId.value = null
    }, 1800)
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

onMounted(() => {
  void loadNodes()
})
</script>

<template>
  <div class="space-y-5">
    <!-- 1. 协议概览与一键配对入口 -->
    <SettingCard
      title="外部边缘网关（External Edge Protocol v1）"
      description="完全中立、文档公开的 HTTP / HMAC-SHA256 / Webhook 开放接入协议：任何第三方 Go / Rust / Nginx 边缘网关均可按协议文档配对接入 /api/dl2/edge/resolve 与缓存失效推送。"
      :icon="Network"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="loading" @click="loadNodes">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
            刷新
          </Button>
          <Button
            v-if="canWrite"
            variant="outline"
            size="sm"
            class="h-8 text-xs"
            @click="openDialog('create')"
          >
            <Plus class="mr-1 h-3.5 w-3.5" />
            手动创建节点
          </Button>
          <Button
            v-if="canWrite"
            size="sm"
            class="h-8 text-xs"
            @click="openDialog('pairing')"
          >
            <Link2 class="mr-1 h-3.5 w-3.5" />
            新增边缘节点（一键配对）
          </Button>
        </div>
      </template>

      <div class="space-y-3">
        <div class="grid gap-2.5 sm:grid-cols-4">
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已注册节点</div>
            <div class="mt-0.5 text-lg font-bold tabular-nums text-[hsl(var(--foreground))]">{{ nodes.length }}</div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">运行启用中</div>
            <div class="mt-0.5 text-lg font-bold tabular-nums text-emerald-600 dark:text-emerald-400">{{ enabledCount }}</div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已配失效 Webhook</div>
            <div class="mt-0.5 text-lg font-bold tabular-nums text-[hsl(var(--foreground))]">{{ webhookCount }}</div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">授权拉流头节点</div>
            <div
              class="mt-0.5 text-lg font-bold tabular-nums"
              :class="streamHeadersCount > 0 ? 'text-amber-600 dark:text-amber-400' : 'text-[hsl(var(--foreground))]'"
            >
              {{ streamHeadersCount }}
            </div>
          </div>
        </div>

        <div class="flex flex-wrap items-start justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          <div class="space-y-1">
            <div>
              <span class="font-semibold text-[hsl(var(--foreground))]">权限隔离边界：</span>
              默认 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">redirect_only</code> 仅下发 302 直链与有效期，流式网盘自动走 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">/dl2/</code> 回源；仅显式授权 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">stream_headers</code> 且仅限 HTTPS / VPN / 局域网受控链路时才允许短期内存下发上游拉流头。
            </div>
            <div class="text-[11px]">
              协议接口：<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">POST /api/dl2/edge/resolve</code> · 公开规范文档：<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">docs/EXTERNAL_EDGE_PROTOCOL_V1.md</code>
            </div>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 2. 已注册边缘节点列表 -->
    <SettingCard
      title="已注册边缘节点"
      description="管理节点授权级别、来源 IP 白名单、失效推送 Webhook、密钥轮换与立即吊销。"
      :icon="ShieldCheck"
    >
      <div v-if="loading && nodes.length === 0" class="space-y-3">
        <Skeleton v-for="i in 2" :key="i" class="h-32 w-full rounded-xl" />
      </div>

      <div
        v-else-if="nodes.length === 0"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-10 text-center space-y-3"
      >
        <div class="text-sm font-medium text-[hsl(var(--foreground))]">暂未接入任何外部边缘网关节点</div>
        <p class="mx-auto max-w-md text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          内置 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">/dl2/</code> 与 8097 透明反代无需此项即可完整工作；如需挂载外部独立边缘网关节点，点击下方按钮生成 10 分钟一次性配对串即可。
        </p>
        <div v-if="canWrite" class="flex flex-wrap items-center justify-center gap-2 pt-1">
          <Button size="sm" @click="openDialog('pairing')">
            <Link2 class="mr-1.5 h-3.5 w-3.5" />
            新增边缘节点（一键配对）
          </Button>
          <Button variant="outline" size="sm" @click="openDialog('create')">
            <Plus class="mr-1.5 h-3.5 w-3.5" />
            手动创建节点
          </Button>
        </div>
      </div>

      <div v-else class="grid gap-3.5 lg:grid-cols-2">
        <div
          v-for="node in nodes"
          :key="node.node_id"
          class="flex flex-col gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm transition-colors hover:border-[hsl(var(--cinema-gold)/0.45)]"
        >
          <!-- Card Header -->
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0 space-y-1.5">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ node.name }}</span>
                <span class="pill" :class="node.enabled ? 'pill--success' : 'pill--muted'">
                  {{ node.enabled ? '已启用' : '已停用' }}
                </span>
                <span
                  class="pill"
                  :class="node.scope === 'stream_headers' ? 'pill--warning' : 'pill--info'"
                >
                  <ShieldAlert v-if="node.scope === 'stream_headers'" class="h-3 w-3" />
                  {{ node.scope === 'stream_headers' ? '授权上游拉流头' : '仅 302 直链' }}
                </span>
                <span v-if="hasSecretIssue(node)" class="pill pill--danger">
                  <AlertTriangle class="h-3 w-3" />
                  密钥不可用（请轮换）
                </span>
              </div>

              <div class="flex items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span>ID:</span>
                <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] text-[hsl(var(--foreground))]">
                  {{ node.node_id }}
                </code>
                <button
                  type="button"
                  class="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[11px] text-[hsl(var(--primary))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                  title="复制 node_id"
                  @click="copyNodeId(node.node_id)"
                >
                  <Check v-if="copiedNodeId === node.node_id" class="h-3 w-3 text-emerald-500" />
                  <Copy v-else class="h-3 w-3" />
                </button>
              </div>
            </div>

            <div v-if="canWrite" class="flex shrink-0 items-center gap-1.5" title="快速启用/停用">
              <ToggleSwitch
                :model-value="node.enabled"
                :disabled="Boolean(togglingIds[node.node_id])"
                @update:model-value="handleToggleEnabled(node, $event)"
              />
            </div>
          </div>

          <!-- Metadata Details -->
          <div class="space-y-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5 text-xs">
            <div class="flex items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">来源 IP 白名单</span>
              <span class="truncate text-right font-mono text-[11px] text-[hsl(var(--foreground))]" :title="node.allowed_cidrs || '不限制'">
                {{ node.allowed_cidrs || '不限制' }}
              </span>
            </div>
            <div class="flex items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">失效 Webhook</span>
              <span class="truncate text-right font-mono text-[11px] text-[hsl(var(--foreground))]" :title="node.invalidate_webhook_url || '未配置'">
                {{ node.invalidate_webhook_url || '未配置' }}
              </span>
            </div>
            <div class="flex items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">最近心跳 / IP</span>
              <span class="truncate text-right text-[11px] text-[hsl(var(--foreground))]">
                <template v-if="node.last_seen_at">
                  {{ formatTs(node.last_seen_at) }}
                  <template v-if="node.last_ip"> · <code class="font-mono">{{ node.last_ip }}</code></template>
                </template>
                <template v-else>从未连接</template>
              </span>
            </div>
          </div>

          <!-- Actions -->
          <div v-if="canWrite" class="mt-auto flex flex-wrap items-center justify-end gap-1.5 border-t border-[hsl(var(--border)/0.75)] pt-2.5">
            <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" @click="openDialog('edit', node)">
              <Pencil class="mr-1 h-3 w-3" />
              编辑
            </Button>
            <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" @click="openDialog('rotate_confirm', node)">
              <KeyRound class="mr-1 h-3 w-3" />
              轮换密钥
            </Button>
            <Button
              variant="outline"
              size="sm"
              class="h-7 px-2.5 text-xs text-rose-600 hover:text-rose-700 dark:text-rose-400 dark:hover:text-rose-300"
              @click="openDialog('delete', node)"
            >
              <Trash2 class="mr-1 h-3 w-3" />
              吊销
            </Button>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 3. 可折叠接入协议速查（无 Tab 套 Tab） -->
    <SettingCard
      title="协议签名与接入速查（External Edge Protocol v1）"
      description="供第三方 Go / Rust / Nginx 网关开发者对照 HMAC-SHA256 签名格式、防重放窗口与 Failover 约定；完整开放规范见 docs/EXTERNAL_EDGE_PROTOCOL_V1.md。"
      :icon="BookOpen"
    >
      <template #actions>
        <Button variant="outline" size="sm" class="h-8 text-xs" @click="showProtocolGuide = !showProtocolGuide">
          <ChevronUp v-if="showProtocolGuide" class="mr-1 h-3.5 w-3.5" />
          <ChevronDown v-else class="mr-1 h-3.5 w-3.5" />
          {{ showProtocolGuide ? '收起详情' : '展开速查' }}
        </Button>
      </template>

      <div v-if="showProtocolGuide" class="space-y-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
        <div class="grid gap-3 md:grid-cols-2">
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1.5">
            <div class="font-semibold text-[hsl(var(--foreground))]">HMAC-SHA256 签名请求头</div>
            <ul class="space-y-1 font-mono text-[11px]">
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Node</span>: edge_xxxxxxxxxxxxxxxxxxxxxxxx</li>
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Ts</span>: Unix 秒级时间戳（允许 ±60s）</li>
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Nonce</span>: 16–64 位随机串（120s 防重放）</li>
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Sig</span>: hex(HMAC-SHA256(secret, canonical))</li>
            </ul>
          </div>

          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1.5">
            <div class="font-semibold text-[hsl(var(--foreground))]">Canonical String 规范串</div>
            <pre class="overflow-x-auto rounded-lg bg-[hsl(var(--background))] p-2 font-mono text-[11px] text-[hsl(var(--foreground))]">{METHOD}\n{PATH}\n{X-Edge-Ts}\n{X-Edge-Nonce}\n{sha256_hex(raw_body)}</pre>
            <p class="text-[11px]">
              出站失效 Webhook 使用同一套签名算法与请求头，网关侧可按节点密钥反向验签防伪造。
            </p>
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1">
          <div class="font-semibold text-[hsl(var(--foreground))]">Failover 重试与多盘调度</div>
          <p class="text-[11px]">
            当边缘网关拉取主站返回的直链遭遇上游 <code class="font-mono">403/410/429/5xx</code> 且响应 <code class="font-mono">failover_available=true</code> 时，可携带 <code class="font-mono">"nocache": true</code> 与 <code class="font-mono">"exclude_account_ids": [account_id]</code> 再次调用 <code class="font-mono">POST /api/dl2/edge/resolve</code>，自动切换同网盘备用账号或 CAS 备源。
          </p>
        </div>
      </div>
      <div v-else class="text-xs text-[hsl(var(--muted-foreground))]">
        包含配对交换（<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">/api/dl2/edge/register</code>）、解析鉴权签名（<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">X-Edge-*</code>）与 Failover 参数说明，点击右上角「展开速查」查看。
      </div>
    </SettingCard>

    <!-- Centered .modal-surface Dialog -->
    <EdgeNodeDialog
      :open="dialogState.open"
      :mode="dialogState.mode"
      :node="dialogState.node"
      @close="dialogState.open = false"
      @saved="loadNodes"
    />
  </div>
</template>
