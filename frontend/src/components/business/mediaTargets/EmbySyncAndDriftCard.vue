<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  AlertTriangle,
  Check,
  Copy,
  GitCompare,
  Loader2,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Trash2,
  Webhook,
} from 'lucide-vue-next'
import {
  fetchEmbyDriftReport,
  fetchEmbyWebhookConfig,
  reconcileEmbyDrift,
  updateEmbyWebhookConfig,
  type EmbyDriftReport,
  type EmbyWebhookConfig,
} from '@/api/mediaTargets'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { copyToClipboard } from '@/lib/clipboard'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const webhookLoading = ref(false)
const webhookRefreshing = ref(false)
const webhookSaving = ref(false)
const webhookData = ref<EmbyWebhookConfig | null>(null)
const generatedPlainToken = ref('')

const form = reactive({
  enabled: false,
  mode: 'clean_cache_only' as 'clean_cache_only' | 'trash_drive',
  token: '',
  dry_run: false,
  debounce_seconds: 600,
  library_ids_text: '',
  path_mappings: [] as Array<{ emby_prefix: string; local_prefix: string }>,
})
const showGuide = ref(false)
const showRecentEvents = ref(false)

function addPathMappingRow() {
  form.path_mappings.push({ emby_prefix: '', local_prefix: '' })
}

function removePathMappingRow(idx: number) {
  form.path_mappings.splice(idx, 1)
}

const driftLoading = ref(false)
const driftActing = ref<'' | 'refresh_emby' | 'prune_stale_cache'>('')
const driftReport = ref<EmbyDriftReport | null>(null)

const hasPlainToken = computed(() => Boolean(generatedPlainToken.value || form.token.trim()))

const callbackUrl = computed(() => {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const plain = generatedPlainToken.value || form.token.trim()
  if (plain) return `${origin}/api/inbound/emby/${plain}`
  if (webhookData.value?.token_configured) {
    return `${origin}/api/inbound/emby/<已保存密钥，如需重新复制请点「随机生成」>`
  }
  return `${origin}/api/inbound/emby/<请先生成并保存密钥>`
})

function formatWebhookActionLabel(action: string): string {
  const map: Record<string, string> = {
    test_ok: '测试通知验证通过',
    ignored_disabled: '已收到但监听未启用',
    ignored: '已收到非删除事件',
    dry_run: '预演记录',
    cleaned: '已清理本地缓存与台账',
    trashed: '已联动移入回收站',
    skipped: '已安全跳过',
  }
  return map[action] || action
}

async function refreshWebhookStatus() {
  if (webhookRefreshing.value) return
  webhookRefreshing.value = true
  try {
    const cfg = await fetchEmbyWebhookConfig()
    webhookData.value = cfg
    if (cfg.last_event?.action === 'test_ok') {
      toast.success('已收到 Emby 测试通知，回调地址与密钥配置正确')
    } else if (cfg.last_event?.action === 'ignored_disabled') {
      toast.info('已收到 Emby 回调，请勾选右上角「启用监听」并保存')
    } else if (cfg.last_event) {
      toast.info(`已刷新，最近回调：${formatWebhookActionLabel(cfg.last_event.action)}`)
    } else {
      toast.info('暂未收到 Emby 回调，请先在 Emby 后台点「发送测试通知」后再刷新')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '刷新回调接收状态失败'))
  } finally {
    webhookRefreshing.value = false
  }
}

async function loadWebhook() {
  webhookLoading.value = true
  try {
    const cfg = await fetchEmbyWebhookConfig()
    webhookData.value = cfg
    form.enabled = Boolean(cfg.enabled)
    form.mode = cfg.mode === 'trash_drive' ? 'trash_drive' : 'clean_cache_only'
    form.token = ''
    form.dry_run = cfg.token_configured ? Boolean(cfg.dry_run) : false
    form.debounce_seconds = Number(cfg.debounce_seconds ?? 600)
    form.library_ids_text = (cfg.library_ids || []).join(', ')
    form.path_mappings = (cfg.path_mappings || []).map((m) => ({
      emby_prefix: String(m.emby_prefix || ''),
      local_prefix: String(m.local_prefix || ''),
    }))
  } catch {
    // 非阻断
  } finally {
    webhookLoading.value = false
  }
}

function generateRandomToken() {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789'
  let out = 'emby_'
  for (let i = 0; i < 24; i++) {
    out += chars[Math.floor(Math.random() * chars.length)]
  }
  form.token = out
  generatedPlainToken.value = out
  toast.info('已生成新 Token，点击「复制 URL」将自动保存并复制，也可手动保存配置')
}

async function copyCallbackUrl() {
  if (!hasPlainToken.value) {
    if (webhookData.value?.token_configured) {
      toast.info('安全策略不回显已保存的明文 Token；如需重新复制完整回调地址，请先点击「随机生成」')
    } else {
      toast.info('请先点击「随机生成」或输入自定义 Token 后再复制回调地址')
    }
    return
  }
  const needsSave = Boolean(form.token.trim())
  if (needsSave) {
    const saved = await saveWebhook({ silent: true })
    if (!saved) return
  }
  const ok = await copyToClipboard(callbackUrl.value)
  if (ok) {
    toast.success(needsSave ? '已保存并复制 Emby Webhook 回调地址' : '已复制 Emby Webhook 回调地址')
  } else {
    toast.error('复制失败，请手动复制')
  }
}

async function saveWebhook(opts?: { silent?: boolean }): Promise<boolean> {
  if (!canWrite.value || webhookSaving.value) return false
  webhookSaving.value = true
  try {
    const payload: Record<string, any> = {
      enabled: form.enabled,
      mode: form.mode,
      dry_run: form.dry_run,
      debounce_seconds: Math.max(0, Number(form.debounce_seconds) || 0),
      library_ids: form.library_ids_text
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      path_mappings: form.path_mappings
        .map((m) => ({ emby_prefix: m.emby_prefix.trim(), local_prefix: m.local_prefix.trim() }))
        .filter((m) => m.emby_prefix && m.local_prefix),
    }
    if (form.token.trim()) {
      payload.token = form.token.trim()
      generatedPlainToken.value = form.token.trim()
    }
    const res = await updateEmbyWebhookConfig(payload)
    webhookData.value = res.config
    form.token = ''
    if (!opts?.silent) {
      toast.success('Emby 删除联动 Webhook 配置已保存')
    }
    return true
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存 Emby Webhook 配置失败'))
    return false
  } finally {
    webhookSaving.value = false
  }
}

async function runDriftCheck() {
  if (driftLoading.value) return
  driftLoading.value = true
  try {
    driftReport.value = await fetchEmbyDriftReport(20)
    if (driftReport.value.ok) {
      toast.success(driftReport.value.message || 'Emby 差异核对完成')
    } else {
      toast.info(driftReport.value.message || 'Emby 差异核对存在部分异常')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, 'Emby 差异核对失败'))
  } finally {
    driftLoading.value = false
  }
}

async function runReconcile(action: 'refresh_emby' | 'prune_stale_cache') {
  if (!canWrite.value || driftActing.value) return
  driftActing.value = action
  try {
    const res = await reconcileEmbyDrift(action)
    if (res.ok) {
      toast.success(res.message)
      if (driftReport.value) {
        void runDriftCheck()
      }
    } else {
      toast.error(res.message || '对齐操作失败')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行对齐操作失败'))
  } finally {
    driftActing.value = ''
  }
}

onMounted(() => {
  void loadWebhook()
})
</script>

<template>
  <div class="grid gap-4 lg:grid-cols-2">
    <!-- 左卡：Emby 删除联动 Webhook（实时反向同步） -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xs space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-2">
        <div class="flex items-start gap-2.5">
          <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-emerald-500/12 text-emerald-600 dark:text-emerald-400">
            <Webhook class="h-4.5 w-4.5" />
          </div>
          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">Emby 删剧实时反向同步（Webhook）</h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              在 Emby 手动删除剧集/电影时实时通知本系统清理缓存与台账，或联动移入网盘回收站（不会彻底删除原文件）
            </p>
          </div>
        </div>
        <label class="inline-flex items-center gap-2 text-xs font-medium cursor-pointer">
          <input v-model="form.enabled" type="checkbox" class="rounded" :disabled="!canWrite" />
          启用监听
        </label>
      </div>

      <div v-if="webhookLoading" class="py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
        加载配置中...
      </div>

      <template v-else>
        <div class="grid gap-3 sm:grid-cols-2 text-xs">
          <label class="space-y-1 sm:col-span-2">
            <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">联动动作模式</span>
            <select
              v-model="form.mode"
              :disabled="!canWrite"
              class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="clean_cache_only">仅清理本地 STRM / 刮削索引 / 历史入库台账（安全推荐，不动网盘原文件）</option>
              <option value="trash_drive">联动移入网盘回收站 + 清理 STRM 与台账（需网盘支持回收站）</option>
            </select>
            <div
              v-if="form.mode === 'trash_drive'"
              class="mt-1.5 flex items-start gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] leading-relaxed text-amber-700 dark:text-amber-300"
            >
              <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                风险提示：已开启「联动移入网盘回收站」且默认直接生效，在 Emby 中删除条目时将把对应云盘文件移入回收站。建议先确认权限与去抖窗口，必要时可临时勾选下方预演模式验证。
              </span>
            </div>
          </label>

          <div class="space-y-1 sm:col-span-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                安全 Token {{ webhookData?.token_configured ? `（已配置：${webhookData.token}，留空保持不变）` : '（未配置）' }}
              </span>
              <button
                type="button"
                class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                :disabled="!canWrite"
                @click="generateRandomToken"
              >
                <Sparkles class="h-3 w-3" />
                随机生成
              </button>
            </div>
            <Input
              v-model="form.token"
              :disabled="!canWrite"
              class="h-8 rounded-xl font-mono text-xs"
              placeholder="点击右上角随机生成，或输入自定义密钥"
            />
          </div>

          <div class="space-y-1 sm:col-span-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">Emby 后台 Webhooks 回调地址</span>
              <button
                type="button"
                class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--primary))] hover:underline cursor-pointer disabled:opacity-50"
                :title="hasPlainToken ? '复制完整回调地址' : '当前未持有明文 Token，请先点击「随机生成」'"
                @click="copyCallbackUrl"
              >
                <Copy class="h-3 w-3" />
                复制 URL
              </button>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] px-3 py-2 font-mono text-[11px] break-all text-[hsl(var(--foreground))]">
              {{ callbackUrl }}
            </div>
            <p class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
              在 Emby 后台「插件 → Webhooks → 添加」填入上方地址；配合神医助手（StrmAssistant）勾选 <code>deep.delete</code>，或使用 Emby 原生 <code>library.deleted</code>。
            </p>
          </div>

          <!-- v3.3.0 WP-3: 白话 3 步配置指南 -->
          <div class="sm:col-span-2 rounded-xl border border-emerald-500/25 bg-emerald-500/5 px-3 py-2.5 text-[11px] space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <span class="font-semibold text-emerald-700 dark:text-emerald-300">
                Emby + 神医助手（StrmAssistant）三端删除 3 步配置指南
              </span>
              <button
                type="button"
                class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                @click="showGuide = !showGuide"
              >
                {{ showGuide ? '收起说明' : '展开 3 步说明' }}
              </button>
            </div>
            <ol v-if="showGuide" class="list-decimal space-y-1 pl-4 leading-relaxed text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">本页准备</strong>：点击上方「随机生成」并保存密钥；先选「仅清理本地」或开启「预演模式」试用，确认后再切换「联动移入网盘回收站」（仅移入回收站或软删目录，绝不物理强删）；若 Emby 与本容器的 STRM 挂载前缀不同，在下方填一条路径映射。</li>
              <li><strong class="text-[hsl(var(--foreground))]">Emby 填回调</strong>：进入 Emby 后台「插件 → Webhooks → 添加 Webhook」，粘贴上方回调地址，请求格式保持 JSON。</li>
              <li><strong class="text-[hsl(var(--foreground))]">勾选触发事件</strong>：若安装了神医助手（StrmAssistant），启用其「深度删除（<code>deep.delete</code>）」并向上述 Webhook 推送；未安装神医助手时，直接在 Emby Webhook 勾选原生「项目已删除（<code>library.deleted</code>）」即可。单集删除只清理对应单集，不会误删整剧。</li>
            </ol>
          </div>

          <!-- 路径映射（可选） -->
          <div class="sm:col-span-2 space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">路径映射（Emby 内挂载路径 → 本容器 STRM 目录，同路径可留空）</span>
              <button
                type="button"
                class="inline-flex items-center gap-0.5 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer disabled:opacity-50"
                :disabled="!canWrite"
                @click="addPathMappingRow"
              >
                <Plus class="h-3 w-3" /> 添加映射
              </button>
            </div>
            <div v-for="(row, idx) in form.path_mappings" :key="idx" class="flex items-center gap-1.5">
              <Input v-model="row.emby_prefix" :disabled="!canWrite" class="h-8 flex-1 font-mono text-xs" placeholder="Emby 路径前缀，如 /media/strm" />
              <span class="text-[hsl(var(--muted-foreground))]">→</span>
              <Input v-model="row.local_prefix" :disabled="!canWrite" class="h-8 flex-1 font-mono text-xs" placeholder="本容器路径，如 /strm" />
              <button
                type="button"
                class="icon-action h-7 w-7 shrink-0 text-red-500 hover:bg-red-500/10"
                :disabled="!canWrite"
                title="删除此映射"
                @click="removePathMappingRow(idx)"
              >
                <Trash2 class="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

          <label class="space-y-1">
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">同作品去抖窗口（秒）</span>
            <Input
              v-model.number="form.debounce_seconds"
              type="number"
              min="0"
              max="86400"
              :disabled="!canWrite"
              class="h-8 rounded-xl text-xs"
            />
          </label>

          <label class="space-y-1">
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">限定媒体库 ID（留空=全部）</span>
            <Input
              v-model="form.library_ids_text"
              :disabled="!canWrite"
              class="h-8 rounded-xl text-xs"
              placeholder="多个用逗号分隔"
            />
          </label>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
          <label class="inline-flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
            <input v-model="form.dry_run" type="checkbox" class="rounded" :disabled="!canWrite" />
            <span>预演模式（仅记录不真删）</span>
          </label>
          <Button size="sm" class="h-8 rounded-xl text-xs" :disabled="!canWrite || webhookSaving" @click="saveWebhook()">
            <Loader2 v-if="webhookSaving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Check v-else class="mr-1.5 h-3.5 w-3.5" />
            保存 Webhook 配置
          </Button>
        </div>

        <div
          data-testid="emby-webhook-status-box"
          class="rounded-xl border px-3 py-2.5 text-[11px] space-y-1.5"
          :class="
            webhookData?.last_event?.action === 'test_ok'
              ? 'border-emerald-500/40 bg-emerald-500/8 text-emerald-800 dark:text-emerald-200'
              : webhookData?.last_event?.action === 'ignored_disabled'
                ? 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200'
                : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] text-[hsl(var(--muted-foreground))]'
          "
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold text-[hsl(var(--foreground))]">
              <template v-if="webhookData?.last_event">
                最近回调：{{ formatWebhookActionLabel(webhookData.last_event.action) }}（{{ webhookData.last_event.event }}）
              </template>
              <template v-else>
                回调连通验证（暂未收到 Emby 通知）
              </template>
            </span>
            <div class="flex items-center gap-2">
              <span v-if="webhookData?.last_event?.at" class="text-[10.5px] opacity-80">{{ webhookData.last_event.at }}</span>
              <button
                v-if="(webhookData?.recent_events || []).length > 1"
                type="button"
                class="text-[hsl(var(--primary))] hover:underline cursor-pointer"
                @click="showRecentEvents = !showRecentEvents"
              >
                {{ showRecentEvents ? '收起历史' : `最近 ${webhookData?.recent_events?.length} 条` }}
              </button>
              <button
                type="button"
                data-testid="emby-webhook-refresh-status"
                class="inline-flex items-center gap-1 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-0.5 text-[10.5px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer disabled:opacity-50"
                :disabled="webhookRefreshing"
                @click="refreshWebhookStatus"
              >
                <Loader2 v-if="webhookRefreshing" class="h-3 w-3 animate-spin" />
                <RefreshCw v-else class="h-3 w-3" />
                刷新接收状态
              </button>
            </div>
          </div>
          <div v-if="webhookData?.last_event" class="break-words leading-relaxed">{{ webhookData.last_event.detail }}</div>
          <div v-else class="leading-relaxed">
            在 Emby 后台填好上方回调地址后，点击 Emby 里的「发送测试通知」（兼容表单和 JSON 格式），再点右侧「刷新接收状态」即可立刻确认是否连通。
          </div>
          <div v-if="showRecentEvents && webhookData?.recent_events?.length" class="mt-1.5 space-y-1 border-t border-[hsl(var(--border)/0.6)] pt-1.5">
            <div v-for="(ev, eIdx) in webhookData.recent_events" :key="`${ev.at}-${eIdx}`" class="flex flex-wrap items-center justify-between gap-1 text-[10.5px]">
              <span class="font-medium text-[hsl(var(--foreground))]">[{{ ev.event }}] {{ formatWebhookActionLabel(ev.action) }}</span>
              <span class="opacity-75">{{ ev.at }}</span>
              <div class="w-full break-words opacity-90">{{ ev.detail }}</div>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 右卡：Emby 反向漂移对账（不配 Webhook 也能一键核对对齐） -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xs flex flex-col justify-between space-y-4">
      <div class="space-y-3">
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div class="flex items-start gap-2.5">
            <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-sky-500/12 text-sky-600 dark:text-sky-400">
              <GitCompare class="h-4.5 w-4.5" />
            </div>
            <div>
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">Emby 媒体库差异核对与一键对齐</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                无需配置回调通知也可随时核对「本地 STRM ↔ Emby 条目」差集，一键刷库或清理过期入库台账
              </p>
            </div>
          </div>
          <Button size="sm" variant="outline" class="h-8 rounded-xl text-xs" :disabled="driftLoading" @click="runDriftCheck">
            <Loader2 v-if="driftLoading" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <RefreshCw v-else class="mr-1.5 h-3.5 w-3.5" />
            立即核对差异
          </Button>
        </div>

        <div v-if="driftReport" class="space-y-3">
          <div class="grid grid-cols-3 gap-2 text-center">
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.28)] px-2.5 py-2">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">本地 STRM</div>
              <div class="mt-0.5 text-base font-bold text-[hsl(var(--foreground))]">{{ driftReport.local_strm_count }}</div>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-amber-500/8 px-2.5 py-2">
              <div class="text-[11px] text-amber-700 dark:text-amber-300">Emby 缺失</div>
              <div class="mt-0.5 text-base font-bold text-amber-700 dark:text-amber-300">{{ driftReport.strm_only_total }}</div>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-rose-500/8 px-2.5 py-2">
              <div class="text-[11px] text-rose-700 dark:text-rose-300">Emby 死条目</div>
              <div class="mt-0.5 text-base font-bold text-rose-700 dark:text-rose-300">{{ driftReport.emby_only_total }}</div>
            </div>
          </div>

          <p class="text-xs text-[hsl(var(--muted-foreground))]">{{ driftReport.message }}</p>

          <div
            v-if="driftReport.strm_only_samples.length || driftReport.emby_only_samples.length"
            class="max-h-36 overflow-y-auto rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-2.5 font-mono text-[11px] space-y-1"
          >
            <div v-for="p in driftReport.strm_only_samples.slice(0, 6)" :key="`s-${p}`" class="truncate text-amber-700 dark:text-amber-300" :title="p">
              [仅本地] {{ p }}
            </div>
            <div v-for="p in driftReport.emby_only_samples.slice(0, 6)" :key="`e-${p}`" class="truncate text-rose-700 dark:text-rose-300" :title="p">
              [死条目] {{ p }}
            </div>
          </div>
        </div>

        <div v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
          点击右上角「立即核对差异」，实时比对本地 STRM 与 Emby 媒体库是否存在漏扫或 404 死条目。
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.65)] pt-3">
        <Button
          size="sm"
          variant="outline"
          class="h-8 rounded-xl text-xs"
          :disabled="!canWrite || Boolean(driftActing)"
          @click="runReconcile('refresh_emby')"
        >
          <Loader2 v-if="driftActing === 'refresh_emby'" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <RefreshCw v-else class="mr-1.5 h-3.5 w-3.5" />
          一键刷新 Emby 补齐/清死条
        </Button>
        <Button
          size="sm"
          variant="outline"
          class="h-8 rounded-xl text-xs"
          :disabled="!canWrite || Boolean(driftActing)"
          @click="runReconcile('prune_stale_cache')"
        >
          <Loader2 v-if="driftActing === 'prune_stale_cache'" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Trash2 v-else class="mr-1.5 h-3.5 w-3.5" />
          清理过期台账与刮削索引
        </Button>
        <span class="ml-auto inline-flex items-center gap-1 text-[10.5px] text-[hsl(var(--muted-foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-emerald-500" />
          安全只清本地，不动网盘
        </span>
      </div>
    </div>
  </div>
</template>
