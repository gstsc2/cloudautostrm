<script setup lang="ts">
import { driveTypeLabel } from '@/utils/driveType'
import { computed, onMounted, reactive, ref } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import {
  Check,
  Copy,
  Globe,
  Inbox,
  Loader2,
  MessageSquare,
  Plus,
  RefreshCw,
  Save,
  Trash2,
  Tv,
  Webhook,
  X,
} from 'lucide-vue-next'
import {
  approveSubreq,
  createSubreq,
  deleteSubreq,
  fetchSubreqChannels,
  fetchSubreqRequests,
  fetchSubreqSettings,
  rejectSubreq,
  updateSubreqChannel,
  updateSubreqSettings,
  type SubreqChannel,
  type SubreqItem,
} from '@/api/extensionsHub'
import { fetchDriveAccounts } from '@/api/extensions'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { registerSettingsDirtyChecker } from '@/composables/useSettingsDirtyGuard'
import { useToast } from '@/composables/useToast'
import { DRIVE_ACCOUNT_READ, SUBREQ_WRITE } from '@/constants/permissions'
import { parseServerDate } from '@/lib/datetime'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(SUBREQ_WRITE))
const canReadDriveAccounts = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_READ))
const { toast } = useToast()
const { confirm: confirmDialog, prompt: promptDialog } = useConfirmDialog()

type DriveAccountBrief = {
  id: number
  name: string
  drive_type: string
  enabled?: boolean
  account_role?: string
  role?: string
}

type ChannelFields = {
  enabled: boolean
  auto_approve: boolean
  default_account: string
  webhook_secret: string
}

type ChannelDraft = ChannelFields & {
  channel: string
  saved: ChannelFields
  last_active_at: string | null
  saving: boolean
}

const CHANNEL_META: Record<string, { label: string; desc: string; supportsWebhook: boolean }> = {
  web: {
    label: 'Web 网页端',
    desc: '在系统内直接提交求片/追剧订阅请求',
    supportsWebhook: false,
  },
  telegram: {
    label: 'Telegram Bot',
    desc: '通过 Telegram 机器人指令（/req /求片）入站提交',
    supportsWebhook: true,
  },
  webhook: {
    label: '通用 Webhook',
    desc: '支持企业微信 / 钉钉 / 自定义脚本推送 JSON',
    supportsWebhook: true,
  },
  emby: {
    label: 'Emby 联动',
    desc: '接收 Emby / 媒体库外挂插件提交的订阅请求',
    supportsWebhook: true,
  },
}

const CHANNEL_ORDER = ['web', 'telegram', 'webhook', 'emby']

const loading = ref(false)
const savingGlobal = ref(false)
const globalEnabled = ref(true)

const accounts = ref<DriveAccountBrief[]>([])
const enabledAccounts = computed(() => accounts.value.filter((account) => !accountRestriction(account)))
const noEnabledAccounts = computed(() => canReadDriveAccounts.value && !enabledAccounts.value.length)
const noAccountsHint = '没有可用的网盘账号，请先添加或启用主号或独立账号。'
const channelDrafts = ref<ChannelDraft[]>([])

const statusFilter = ref<'all' | 'pending' | 'approved' | 'rejected'>('all')
const channelFilter = ref<string>('all')
const requests = ref<SubreqItem[]>([])
const totalRequests = ref(0)
const loadingRequests = ref(false)
const busyRequestId = ref<number | null>(null)

const showCreateBox = ref(false)
const creating = ref(false)
const requestDefaults = reactive({
  title: '',
  media_type: 'tv' as 'movie' | 'tv',
  year: '' as string,
  season: '' as string,
  channel: 'web',
  requested_account: '',
  shareurl: '',
})
const createForm = reactive({ ...requestDefaults })

function changedFields<T extends object>(draft: T, saved: T) {
  const changes: Partial<T> = {}
  for (const key in saved) {
    if (draft[key] !== saved[key]) changes[key] = draft[key]
  }
  return changes
}

const hasRequestDraft = computed(() => Object.keys(changedFields(createForm, requestDefaults)).length > 0)

function isChannelDirty(draft: ChannelDraft) {
  return Object.keys(changedFields(draft, draft.saved)).length > 0
}

registerSettingsDirtyChecker(() => hasRequestDraft.value || channelDrafts.value.some(isChannelDirty))

const pendingCount = computed(() => requests.value.filter((r) => r.status === 'pending').length)
const approvedCount = computed(() => requests.value.filter((r) => r.status === 'approved').length)
const rejectedCount = computed(() => requests.value.filter((r) => r.status === 'rejected').length)

function accountRestriction(account: DriveAccountBrief) {
  const role = String(account.account_role || account.role || '').trim().toLowerCase()
  if (role === 'sub_player' || role === 'playback_only') return '仅用于播放子号，不可用于求片转存，请改选'
  if (role === 'cas_backup') return '仅用于备份，不可用于求片转存，请改选'
  if (role && role !== 'standalone' && role !== 'master') return '不可用于求片转存，请改选'
  return account.enabled === false ? '已禁用，请改选其他账号' : ''
}

function accountWarning(name: string) {
  if (!name.trim() || !canReadDriveAccounts.value) return ''
  const account = accounts.value.find((item) => item.name === name.trim())
  if (!account) return '不可用，请改选其他账号'
  return accountRestriction(account)
}

const requestAccountWarning = computed(() => {
  if (noEnabledAccounts.value) return noAccountsHint
  const requested = createForm.requested_account.trim()
  // 留空时服务端继承已保存的通道配置，未保存的改动尚未生效。
  const channel = channelDrafts.value.find((draft) => draft.channel === (createForm.channel || 'web'))
  const warning = accountWarning(requested || channel?.saved.default_account || '')
  return warning ? `${requested ? '所选账号' : '通道默认账号'}${warning}。` : ''
})

function formatTime(raw?: string | null): string {
  const dt = parseServerDate(raw)
  if (!dt) return '-'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`
}

function parseWebhookSecret(configJson?: string | null): string {
  if (!configJson) return ''
  try {
    const obj = JSON.parse(configJson)
    if (obj && typeof obj === 'object') {
      return String((obj as Record<string, unknown>).webhook_secret || '')
    }
  } catch {
    return ''
  }
  return ''
}

function channelMeta(ch: string) {
  return CHANNEL_META[ch] || { label: ch, desc: '自定义订阅请求通道', supportsWebhook: true }
}

function channelIcon(ch: string) {
  if (ch === 'web') return Globe
  if (ch === 'telegram') return MessageSquare
  if (ch === 'emby') return Tv
  return Webhook
}

function statusBadgeClass(st: string): string {
  if (st === 'approved') return 'bg-emerald-500/15 text-emerald-500 border-emerald-500/30'
  if (st === 'rejected') return 'bg-red-500/15 text-red-500 border-red-500/30'
  return 'bg-amber-500/15 text-amber-500 border-amber-500/30'
}

function statusLabel(st: string): string {
  if (st === 'approved') return '已通过'
  if (st === 'rejected') return '已拒绝'
  return '待审批'
}

function webhookUrlFor(channel: string): string {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  return `${origin}/api/subreq/webhook/${channel}`
}

async function copyWebhookUrl(channel: string) {
  const ok = await copyToClipboard(webhookUrlFor(channel))
  if (ok) {
    toast.success(`已复制 ${channel} Webhook 地址`)
  } else {
    toast.info(webhookUrlFor(channel))
  }
}

function channelFields(row: SubreqChannel): ChannelFields {
  return {
    enabled: Boolean(row.enabled),
    auto_approve: Boolean(row.auto_approve),
    default_account: row.default_account || '',
    webhook_secret: parseWebhookSecret(row.config_json),
  }
}

function hydrateChannels(rows: SubreqChannel[], beforeRefresh: Set<ChannelFields>) {
  const byName = new Map(rows.map((r) => [r.channel, r]))
  const previous = new Map(channelDrafts.value.map(draft => [draft.channel, draft]))
  const next: ChannelDraft[] = []
  for (const channel of new Set([...CHANNEL_ORDER, ...byName.keys(), ...previous.keys()])) {
    const row = byName.get(channel)
    const draft = previous.get(channel)
    // 保存会替换 saved，刷新前取到的旧配置不能覆盖刚保存的结果。
    if (draft && (draft.saving || !beforeRefresh.has(draft.saved))) {
      next.push(draft)
      continue
    }
    if (!row) {
      if (draft && isChannelDirty(draft)) next.push(draft)
      continue
    }
    const saved = channelFields(row)
    const last_active_at = row.last_active_at || null
    if (draft) {
      const edits = changedFields(draft, draft.saved)
      Object.assign(draft, saved, edits, { saved, last_active_at })
      next.push(draft)
    } else {
      next.push({ channel, ...saved, saved, last_active_at, saving: false })
    }
  }
  channelDrafts.value = next
}

async function loadAll(manual = false) {
  if (loading.value) return
  loading.value = true
  const beforeRefresh = new Set(channelDrafts.value.map(draft => draft.saved))
  try {
    const [cfg, channels, driveList] = await Promise.all([
      fetchSubreqSettings(),
      fetchSubreqChannels(),
      canReadDriveAccounts.value ? fetchDriveAccounts().catch(() => []) : Promise.resolve([]),
    ])
    globalEnabled.value = Boolean(cfg.enabled)
    hydrateChannels(channels, beforeRefresh)
    accounts.value = Array.isArray(driveList) ? (driveList as DriveAccountBrief[]) : []
    await loadRequests(manual)
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载订阅请求配置失败'))
  } finally {
    loading.value = false
  }
}

async function loadRequests(manual = false) {
  loadingRequests.value = true
  try {
    const st = statusFilter.value === 'all' ? undefined : statusFilter.value
    const ch = channelFilter.value === 'all' ? undefined : channelFilter.value
    const data = await fetchSubreqRequests(st, ch, 1, 100)
    requests.value = data.items || []
    totalRequests.value = Number(data.total || 0)
    if (manual) toast.success('已刷新')
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载订阅请求列表失败'))
  } finally {
    loadingRequests.value = false
  }
}

async function handleToggleGlobal(nextVal: boolean) {
  if (!canWrite.value || savingGlobal.value) return
  savingGlobal.value = true
  const prev = globalEnabled.value
  globalEnabled.value = nextVal
  try {
    const updated = await updateSubreqSettings({ enabled: nextVal })
    globalEnabled.value = Boolean(updated.enabled)
    toast.success(globalEnabled.value ? '已开启订阅请求总开关' : '已关闭订阅请求总开关')
  } catch (e) {
    globalEnabled.value = prev
    toast.error(extractErrorMessage(e, '更新总开关失败'))
  } finally {
    savingGlobal.value = false
  }
}

async function saveChannel(draft: ChannelDraft) {
  if (!canWrite.value || draft.saving) return
  const warning = accountWarning(draft.default_account)
  if (warning) {
    toast.info(`默认网盘账号${warning}。`)
    return
  }
  draft.saving = true
  try {
    const payload: {
      enabled: boolean
      auto_approve: boolean
      default_account: string
      config?: Record<string, unknown>
    } = {
      enabled: draft.enabled,
      auto_approve: draft.auto_approve,
      default_account: draft.default_account.trim(),
    }
    if (channelMeta(draft.channel).supportsWebhook && draft.webhook_secret.trim()) {
      payload.config = { webhook_secret: draft.webhook_secret.trim() }
    }
    const updated = await updateSubreqChannel(draft.channel, payload)
    draft.saved = channelFields(updated)
    Object.assign(draft, draft.saved)
    draft.last_active_at = updated.last_active_at || null
    toast.success(`已保存「${channelMeta(draft.channel).label}」配置`)
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存通道配置失败'))
  } finally {
    draft.saving = false
  }
}

async function cancelRequest() {
  if (hasRequestDraft.value && !await confirmDialog({
    title: '放弃这次求片？',
    description: '已填写的求片内容将被清空。',
    confirmText: '放弃求片',
    cancelText: '继续填写',
    variant: 'destructive',
  })) return
  Object.assign(createForm, requestDefaults)
  showCreateBox.value = false
}

async function handleCreateSubmit() {
  if (!canWrite.value || creating.value) return
  if (requestAccountWarning.value) {
    toast.info(requestAccountWarning.value)
    return
  }
  const title = createForm.title.trim()
  if (!title) {
    toast.info('请输入片名 / 剧名')
    return
  }
  creating.value = true
  try {
    const yearNum = createForm.year.trim() ? Number(createForm.year.trim()) : null
    const seasonNum = createForm.season.trim() ? Number(createForm.season.trim()) : null
    if (seasonNum !== null && (!Number.isSafeInteger(seasonNum) || seasonNum < 0 || seasonNum > 99)) {
      toast.info('季号请填写 0 到 99 之间的整数，特别篇填 0')
      return
    }
    const created = await createSubreq({
      channel: createForm.channel || 'web',
      title,
      media_type: createForm.media_type,
      year: yearNum && Number.isFinite(yearNum) ? yearNum : null,
      season: seasonNum,
      requested_account: createForm.requested_account.trim() || null,
      shareurl: createForm.shareurl.trim() || null,
    })
    toast.success(
      created.status === 'approved'
        ? `已提交并自动通过：${created.title}${created.linked_task_id ? `（已建任务 #${created.linked_task_id}）` : ''}`
        : `已提交订阅请求：${created.title}`,
    )
    requestDefaults.media_type = createForm.media_type
    requestDefaults.requested_account = createForm.requested_account
    Object.assign(createForm, requestDefaults)
    showCreateBox.value = false
    await loadRequests()
  } catch (e) {
    toast.error(extractErrorMessage(e, '提交订阅请求失败'))
  } finally {
    creating.value = false
  }
}

async function handleApprove(item: SubreqItem) {
  if (!canWrite.value || busyRequestId.value !== null) return
  busyRequestId.value = item.id
  try {
    const updated = await approveSubreq(item.id, { create_task: true })
    if (updated.status === 'approved') {
      toast.success(updated.linked_task_id ? `已通过「${item.title}」，并关联了追剧任务` : `已通过「${item.title}」`)
    } else if (updated.status === 'pending') {
      toast.info(`「${item.title}」仍待审批。${updated.reject_reason?.trim() || '请检查网盘账号和分享链接后重试。'}`)
    } else {
      toast.error(updated.reject_reason?.trim() || `「${item.title}」未通过审批，请查看最新状态。`)
    }
    await loadRequests()
  } catch (e) {
    toast.error(extractErrorMessage(e, '审批通过失败'))
  } finally {
    busyRequestId.value = null
  }
}

async function handleReject(item: SubreqItem) {
  if (!canWrite.value || busyRequestId.value !== null) return
  const reason = await promptDialog({
    title: `拒绝求片「${item.title}」`,
    description: '可填写拒绝原因（留空将使用默认说明），提交后状态会标记为已拒绝。',
    defaultValue: '暂不收录',
    placeholder: '例如：暂不收录 / 已有更高画质版本',
    confirmText: '确认拒绝',
    variant: 'destructive',
  })
  if (reason === null) return
  busyRequestId.value = item.id
  try {
    await rejectSubreq(item.id, reason.trim() || '管理员已拒绝')
    toast.success(`已拒绝「${item.title}」`)
    await loadRequests()
  } catch (e) {
    toast.error(extractErrorMessage(e, '拒绝请求失败'))
  } finally {
    busyRequestId.value = null
  }
}

async function handleDelete(item: SubreqItem) {
  if (!canWrite.value || busyRequestId.value !== null) return
  const ok = await confirmDialog({
    title: `确认删除求片请求「${item.title}」？`,
    description: `将彻底删除求片记录 #${item.id}，不影响已创建的追剧任务。`,
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  busyRequestId.value = item.id
  try {
    await deleteSubreq(item.id)
    toast.success(`已删除「${item.title}」`)
    await loadRequests()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除请求失败'))
  } finally {
    busyRequestId.value = null
  }
}

defineExpose({ refresh: () => loadAll() })
onMounted(loadAll)
</script>

<template>
  <div class="space-y-5">
    <!-- 1. 总开关与概览 -->
    <SettingCard
      title="订阅请求总开关"
      description="统一控制 Web、Telegram、Webhook 与 Emby 等通道的求片接收与审批流转"
      :icon="Inbox"
    >
      <div class="flex flex-wrap items-center justify-between gap-4">
        <div class="space-y-1">
          <div class="flex items-center gap-3">
            <span class="text-sm font-medium text-[hsl(var(--foreground))]">启用订阅请求功能</span>
            <ToggleSwitch
              :model-value="globalEnabled"
              :disabled="!canWrite || savingGlobal || loading"
              @update:model-value="handleToggleGlobal"
            />
            <span
              class="rounded-full px-2 py-0.5 text-[11px] font-medium"
              :class="globalEnabled ? 'bg-emerald-500/15 text-emerald-500' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
            >
              {{ globalEnabled ? '已启用' : '已暂停接收' }}
            </span>
          </div>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            关闭后所有通道的新提交与入站 Webhook 均会被拦截（不影响历史请求审批与既有追剧任务）。
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span class="rounded-full border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-amber-500">
            待审 {{ pendingCount }}
          </span>
          <span class="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 text-emerald-500">
            已通过 {{ approvedCount }}
          </span>
          <span class="rounded-full border border-red-500/30 bg-red-500/10 px-2.5 py-1 text-red-500">
            已拒绝 {{ rejectedCount }}
          </span>
          <Button variant="outline" size="sm" :disabled="loading" @click="loadAll(true)">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
            刷新
          </Button>
        </div>
      </div>
    </SettingCard>

    <!-- 2. 通道配置卡片（web / telegram / webhook / emby） -->
    <SettingCard
      title="入站通道配置"
      description="按通道独立配置启用状态、自动审批、默认转存网盘账号与入站 Webhook 密钥"
      :icon="Webhook"
    >
      <div v-if="loading && !channelDrafts.length" class="flex items-center justify-center py-8 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="mr-2 h-4 w-4 animate-spin" />
        加载通道配置中...
      </div>
      <div v-else class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div
          v-for="draft in channelDrafts"
          :key="draft.channel"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.55)] p-4 space-y-3"
        >
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center gap-2.5 min-w-0">
              <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
                <component :is="channelIcon(draft.channel)" class="h-4 w-4" />
              </div>
              <div class="min-w-0">
                <div class="flex items-center gap-1.5">
                  <span class="font-medium text-sm text-[hsl(var(--foreground))]">{{ channelMeta(draft.channel).label }}</span>
                  <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ draft.channel }}
                  </span>
                </div>
                <p class="truncate text-xs text-[hsl(var(--muted-foreground))]">{{ channelMeta(draft.channel).desc }}</p>
              </div>
            </div>
            <ToggleSwitch v-model="draft.enabled" :disabled="!canWrite || draft.saving" />
          </div>

          <div class="grid grid-cols-1 gap-2.5 pt-1 text-xs">
            <label class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.7)] px-3 py-2">
              <div>
                <div class="font-medium text-[hsl(var(--foreground))]">自动审批并创建任务</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">开启后收到请求立即通过并自动生成追剧任务</div>
              </div>
              <ToggleSwitch v-model="draft.auto_approve" :disabled="!canWrite || draft.saving" />
            </label>

            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">默认网盘账号</label>
              <select
                v-model="draft.default_account"
                :disabled="!canWrite || draft.saving"
                class="h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
              >
                <option value="">不指定（使用系统默认账号）</option>
                <option v-if="accountWarning(draft.default_account)" :value="draft.default_account" disabled>
                  {{ draft.default_account }}（{{ accountWarning(draft.default_account) }}）
                </option>
                <option v-for="acc in enabledAccounts" :key="acc.id" :value="acc.name">
                  {{ acc.name }}（{{ driveTypeLabel(acc.drive_type) }}）
                </option>
              </select>
              <p v-if="accountWarning(draft.default_account)" class="text-xs text-amber-600 dark:text-amber-400">
                默认网盘账号{{ accountWarning(draft.default_account) }}。
              </p>
            </div>

            <div v-if="channelMeta(draft.channel).supportsWebhook" class="space-y-1">
              <div class="flex items-center justify-between">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">Webhook 密钥（X-Subreq-Secret）</label>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--primary))] hover:underline"
                  @click="copyWebhookUrl(draft.channel)"
                >
                  <Copy class="h-3 w-3" />
                  复制入站地址
                </button>
              </div>
              <Input
                v-model="draft.webhook_secret"
                type="password"
                autocomplete="off"
                placeholder="留空或保持 *** 不修改原密钥"
                :disabled="!canWrite || draft.saving"
                class="h-9 text-xs"
              />
            </div>
          </div>

          <div class="flex items-center justify-between pt-1">
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
              {{ isChannelDirty(draft) ? '有修改未保存' : '最近活跃：' + formatTime(draft.last_active_at) }}
            </span>
            <Button size="sm" :disabled="!canWrite || draft.saving || !!accountWarning(draft.default_account)" @click="saveChannel(draft)">
              <Loader2 v-if="draft.saving" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Save v-else class="mr-1 h-3.5 w-3.5" />
              保存通道
            </Button>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 3. 订阅请求列表与审批 -->
    <SettingCard
      title="订阅请求队列"
      description="筛选待审 / 已通过 / 已拒绝请求，支持一键通过（自动建追剧任务）、拒绝或删除"
      :icon="Inbox"
    >
      <div class="space-y-4">
        <!-- Filter & Action Toolbar -->
        <div class="flex flex-wrap items-center gap-2">
          <div class="inline-flex flex-wrap rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] p-0.5 text-xs">
            <button
              v-for="tab in [
                { key: 'all', label: '全部' },
                { key: 'pending', label: '待审' },
                { key: 'approved', label: '已通过' },
                { key: 'rejected', label: '已拒绝' },
              ]"
              :key="tab.key"
              type="button"
              class="rounded-md px-3 py-1.5 font-medium transition-colors"
              :class="statusFilter === tab.key
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="statusFilter = tab.key as typeof statusFilter; loadRequests()"
            >
              {{ tab.label }}
            </button>
          </div>

          <select
            v-model="channelFilter"
            class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
            @change="loadRequests()"
          >
            <option value="all">全部通道</option>
            <option v-for="c in CHANNEL_ORDER" :key="c" :value="c">{{ channelMeta(c).label }}</option>
          </select>

          <div class="flex-1" />

          <Button v-if="canWrite" size="sm" variant="outline" @click="showCreateBox = !showCreateBox">
            <Plus class="mr-1 h-3.5 w-3.5" />
            新建求片
          </Button>
          <Button size="sm" variant="outline" :disabled="loadingRequests" @click="loadRequests(true)">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loadingRequests }" />
            刷新列表
          </Button>
        </div>

        <!-- Quick Create Form -->
        <p v-if="!loading && noEnabledAccounts" class="text-xs text-amber-600 dark:text-amber-400">{{ noAccountsHint }}</p>
        <div
          v-if="showCreateBox"
          class="rounded-xl border border-[hsl(var(--primary)/0.3)] bg-[hsl(var(--primary)/0.04)] p-4 space-y-3"
        >
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">手动提交订阅请求</span>
            <button type="button" class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="showCreateBox = false">
              <X class="h-4 w-4" />
            </button>
          </div>
          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
            <Input v-model="createForm.title" placeholder="作品名称（必填，如：庆余年）" class="h-9 text-xs" />
            <select
              v-model="createForm.media_type"
              class="h-9 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="tv">剧集 / 综艺</option>
              <option value="movie">电影</option>
            </select>
            <select
              v-model="createForm.requested_account"
              :disabled="noEnabledAccounts"
              class="h-9 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="">默认账号</option>
              <option v-for="acc in enabledAccounts" :key="acc.id" :value="acc.name">{{ acc.name }}（{{ driveTypeLabel(acc.drive_type) }}）</option>
            </select>
            <Input v-model="createForm.year" placeholder="年份（可选，如 2025）" class="h-9 text-xs" />
            <Input v-model="createForm.season" placeholder="季号（可选，特别篇填 0）" class="h-9 text-xs" />
            <Input v-model="createForm.shareurl" placeholder="网盘分享链接（可选，留空自动搜源）" class="h-9 text-xs" />
          </div>
          <div v-if="!noEnabledAccounts && requestAccountWarning" class="text-xs text-amber-600 dark:text-amber-400">
            {{ requestAccountWarning }}
          </div>
          <div class="flex justify-end gap-2">
            <Button size="sm" variant="outline" :disabled="creating" @click="cancelRequest">取消</Button>
            <Button size="sm" :disabled="creating || loading || !!requestAccountWarning" @click="handleCreateSubmit">
              <Loader2 v-if="creating" class="mr-1 h-3.5 w-3.5 animate-spin" />
              提交请求
            </Button>
          </div>
        </div>

        <!-- Request Table -->
        <div class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]">
          <table class="mp-table w-full text-left text-xs">
            <thead>
              <tr class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))]">
                <th class="px-3 py-2.5 font-medium">作品</th>
                <th class="px-3 py-2.5 font-medium">通道 / 提交人</th>
                <th class="px-3 py-2.5 font-medium">目标账号</th>
                <th class="px-3 py-2.5 font-medium">状态</th>
                <th class="px-3 py-2.5 font-medium">关联任务</th>
                <th class="px-3 py-2.5 font-medium">提交时间</th>
                <th class="px-3 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="loadingRequests && !requests.length">
                <td colspan="7" class="px-3 py-10 text-center text-[hsl(var(--muted-foreground))]">
                  <Loader2 class="mr-1.5 inline h-4 w-4 animate-spin" />
                  加载中...
                </td>
              </tr>
              <tr v-else-if="!requests.length">
                <td colspan="7" class="px-3 py-10 text-center text-[hsl(var(--muted-foreground))]">
                  当前筛选条件下暂无订阅请求
                </td>
              </tr>
              <tr
                v-for="item in requests"
                :key="item.id"
                class="border-b border-[hsl(var(--border)/0.6)] last:border-b-0 hover:bg-[hsl(var(--muted)/0.25)]"
              >
                <td class="px-3 py-2.5">
                  <div class="font-medium text-[hsl(var(--foreground))]">
                    {{ item.title }}
                    <span v-if="item.year" class="ml-1 text-[11px] text-[hsl(var(--muted-foreground))]">({{ item.year }})</span>
                    <span v-if="item.season != null" class="ml-1 rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px]">S{{ String(item.season).padStart(2, '0') }}</span>
                  </div>
                  <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                    #{{ item.id }} · {{ item.media_type === 'movie' ? '电影' : '剧集' }}
                    <span v-if="item.tmdb_id"> · TMDB {{ item.tmdb_id }}</span>
                  </div>
                  <div v-if="item.reject_reason" class="mt-0.5 text-[11px] text-red-500">
                    拒绝原因：{{ item.reject_reason }}
                  </div>
                </td>
                <td class="px-3 py-2.5">
                  <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px]">{{ item.channel }}</span>
                  <div v-if="item.external_username" class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                    {{ item.external_username }}
                  </div>
                </td>
                <td class="px-3 py-2.5 text-[hsl(var(--foreground))]">
                  {{ item.requested_account || '默认' }}
                </td>
                <td class="px-3 py-2.5">
                  <span
                    class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium"
                    :class="statusBadgeClass(item.status)"
                  >
                    {{ statusLabel(item.status) }}
                    <span v-if="item.auto_approved" class="ml-1 text-[10px] opacity-80">(自动)</span>
                  </span>
                </td>
                <td class="px-3 py-2.5 font-mono text-[11px]">
                  <span v-if="item.linked_task_id" class="text-emerald-500">任务 #{{ item.linked_task_id }}</span>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">-</span>
                </td>
                <td class="px-3 py-2.5 whitespace-nowrap text-[hsl(var(--muted-foreground))]">
                  {{ formatTime(item.created_at) }}
                </td>
                <td class="px-3 py-2.5 text-right whitespace-nowrap">
                  <div class="inline-flex items-center gap-1">
                    <Button
                      v-if="canWrite && item.status === 'pending'"
                      size="sm"
                      variant="outline"
                      class="h-7 px-2 text-xs text-emerald-500 hover:bg-emerald-500/10"
                      :disabled="busyRequestId === item.id"
                      @click="handleApprove(item)"
                    >
                      <Check class="mr-0.5 h-3.5 w-3.5" />
                      通过
                    </Button>
                    <Button
                      v-if="canWrite && item.status === 'pending'"
                      size="sm"
                      variant="outline"
                      class="h-7 px-2 text-xs text-amber-500 hover:bg-amber-500/10"
                      :disabled="busyRequestId === item.id"
                      @click="handleReject(item)"
                    >
                      <X class="mr-0.5 h-3.5 w-3.5" />
                      拒绝
                    </Button>
                    <Button
                      v-if="canWrite"
                      size="sm"
                      variant="ghost"
                      class="h-7 px-2 text-xs text-red-500 hover:bg-red-500/10"
                      :disabled="busyRequestId === item.id"
                      title="删除记录"
                      @click="handleDelete(item)"
                    >
                      <Trash2 class="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="text-right text-[11px] text-[hsl(var(--muted-foreground))]">
          共 {{ totalRequests }} 条订阅请求
        </div>
      </div>
    </SettingCard>
  </div>
</template>
