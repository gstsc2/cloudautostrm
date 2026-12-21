<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { AlertTriangle, Bot, CheckCircle2, FileText, Globe, History, LogOut, MessageSquareCode, Radio, RefreshCw, Send, Shield, Users } from 'lucide-vue-next'
import {
  fetchTelegramBotConfig,
  fetchTelegramBotStatus,
  fetchTelegramCaptures,
  fetchTelegramLogs,
  fetchTelegramUserDialogs,
  fetchTelegramUserMonitorConfig,
  fetchTelegramUserMonitorStatus,
  logoutTelegramUserMonitor,
  resolveTelegramUserMonitorChat,
  retryTelegramCapture,
  saveTelegramBotConfig,
  saveTelegramUserMonitorConfig,
  scanTelegramRecentMessages,
  sendTelegramUserAuthCode,
  testTelegramBot,
  testTelegramExtract,
  verifyTelegramUserAuthCode,
  type TelegramBotStatus,
  type TelegramBotTestResult,
  type TelegramCaptureItem,
  type TelegramChatItem,
  type TelegramLogItem,
  type TelegramUserMonitorStatus,
} from '@/api/magnetTelegram'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE } from '@/constants/permissions'
import { formatTime } from '@/lib/monitorOrganize'
import { getDriveTypeLabel } from '@/utils/driveType'
import { useAuthStore } from '@/stores/auth'

type TabKey = 'bot' | 'monitor' | 'captures'
type CapturesSubTab = 'captures' | 'logs'

const props = withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canReadNotify = computed(() => auth.permissions.includes(NOTIFY_READ))
const canReadTask = computed(() => auth.permissions.includes(TASK_READ))
const canWriteBot = computed(() => auth.permissions.includes(NOTIFY_WRITE))
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const activeProxySummary = computed(
  () => botStatus.value?.proxy_summary || monitorStatus.value?.proxy_summary || '直连（沿用容器/宿主机网络，兼容透明代理）',
)
const activeProxySource = computed(() => botStatus.value?.proxy_source || monitorStatus.value?.proxy_source || 'direct')
const isUsingGlobalProxy = computed(() => activeProxySource.value === 'outbound_proxy' || activeProxySource.value === 'env_proxy')

function resolveInitialTab(qTab: unknown): TabKey {
  const s = String(qTab || '')
  if (s === 'monitor' && canReadTask.value) return 'monitor'
  if ((s === 'captures' || s === 'logs') && canReadTask.value) return 'captures'
  if (canReadNotify.value) return 'bot'
  if (canReadTask.value) return 'monitor'
  return 'bot'
}

const activeTab = ref<TabKey>(resolveInitialTab(route.query.tab))
const capturesSubTab = ref<CapturesSubTab>(String(route.query.tab || '') === 'logs' ? 'logs' : 'captures')

function openLogsSub() {
  if (!canReadTask.value) return
  activeTab.value = 'captures'
  capturesSubTab.value = 'logs'
}

watch(
  () => route.query.tab,
  (val) => {
    const s = String(val || '')
    if (!s) return
    activeTab.value = resolveInitialTab(s)
    if (s === 'logs') capturesSubTab.value = 'logs'
    else if (s === 'captures') capturesSubTab.value = 'captures'
  },
)
const loading = ref(false)
const botStatus = ref<TelegramBotStatus | null>(null)
const monitorStatus = ref<TelegramUserMonitorStatus | null>(null)
const captures = ref<TelegramCaptureItem[]>([])
const captureSources: Record<string, string> = {
  user_monitor: '账号监控', user_monitor_scan: '近期消息扫描', bot: '机器人', bot_update: '机器人消息',
  manual: '手动添加', retry: '手动重试',
}
const captureStates: Record<string, string> = {
  saving: '转存中', submitted: '已提交', queued: '排队中', queue_busy: '队列繁忙', preview: '预览',
  duplicate: '已重复', skipped: '已跳过', failed: '失败', success: '成功', ok: '成功', saved: '已转存',
}
const tgLogs = ref<TelegramLogItem[]>([])
const botTestResult = ref<TelegramBotTestResult | null>(null)

const failedLogCount = computed(() => tgLogs.value.filter((l) => l.status === 'failed').length)
const telegramRailItems = computed<SettingsSubRailItem[]>(() => {
  const items: SettingsSubRailItem[] = []
  if (canReadNotify.value) {
    items.push({
      key: 'bot',
      label: 'Telegram 机器人',
      description: 'Bot 私聊搜片与群组链接捕获',
      icon: Bot,
      dot: botStatus.value?.enabled ? (botStatus.value?.last_error ? 'error' : botStatus.value?.healthy ? 'ok' : 'warn') : 'idle',
    })
  }
  if (canReadTask.value) {
    items.push(
      {
        key: 'monitor',
        label: '账号群组监控（MTProto）',
        description: '个人号实时监听公开/私密频道',
        icon: Users,
        dot: monitorStatus.value?.connected ? 'ok' : monitorStatus.value?.logged_in ? 'warn' : 'idle',
      },
      {
        key: 'captures',
        label: '捕获与诊断日志',
        description: '链接提取测试、捕获流水与日志',
        icon: History,
        badge: failedLogCount.value > 0 ? String(failedLogCount.value) : undefined,
        dot: failedLogCount.value > 0 ? 'error' : undefined,
      },
    )
  }
  return items
})

function formatLogAction(action: string): string {
  const map: Record<string, string> = {
    bot_test: '连接测试',
    bot_poll: '后台轮询',
    bot_connect: '初始化连接',
    bot_config: '保存配置',
    bot_update: '消息处理',
  }
  return map[action] || action || '事件'
}

const botForm = reactive({
  enabled: true,
  token: '',
  user_id: '',
  api_host: 'https://api.telegram.org',
  auto_save_enabled: true,
  allowedChatsText: '',
  includeKwText: '',
  excludeKwText: '',
  offline_account_name: '',
  offline_savepath: '/离线下载',
  share_savepath: '/转存目录',
  auto_execute_share: true,
  reply_in_chat: true,
})

const monForm = reactive({
  enabled: false,
  logged_in: false,
  telethon_available: true,
  api_id: '',
  api_hash: '',
  phone: '',
  monitored_chats: [] as TelegramChatItem[],
  includeKwText: '',
  excludeKwText: '',
  offline_account_name: '',
  offline_savepath: '/离线下载',
  share_savepath: '/转存目录',
  auto_execute_share: true,
})

const authStep = reactive({
  sessionId: '',
  code: '',
  password: '',
  needs2fa: false,
  sending: false,
  verifying: false,
})

const dialogs = ref<TelegramChatItem[]>([])
const loadingDialogs = ref(false)
const scanningRecent = ref(false)
const savingBot = ref(false)
const testingBot = ref(false)
const savingMon = ref(false)

const testText = ref('')
const testResult = ref<{ matched_links: number; processed: number; skipped_reason?: string; results: TelegramCaptureItem[] } | null>(null)

async function loadTelegram(config: 'both' | 'bot' | 'monitor' | 'none' = 'none') {
  loading.value = true
  try {
    const [bCfg, bSt, mCfg, mSt, caps, logs] = await Promise.all([
      canReadNotify.value && (config === 'both' || config === 'bot') ? fetchTelegramBotConfig() : null,
      canReadNotify.value ? fetchTelegramBotStatus() : Promise.resolve(null),
      canReadTask.value && (config === 'both' || config === 'monitor') ? fetchTelegramUserMonitorConfig() : null,
      canReadTask.value ? fetchTelegramUserMonitorStatus() : Promise.resolve(null),
      canReadTask.value ? fetchTelegramCaptures(100) : Promise.resolve([] as TelegramCaptureItem[]),
      canReadTask.value ? fetchTelegramLogs(80).catch(() => [] as TelegramLogItem[]) : Promise.resolve([] as TelegramLogItem[]),
    ])
    botStatus.value = bSt
    monitorStatus.value = mSt
    if (mSt) {
      monForm.logged_in = mSt.logged_in
      monForm.telethon_available = mSt.telethon_available
    }
    captures.value = caps
    tgLogs.value = logs

    if (bCfg) {
      botForm.enabled = bCfg.enabled
      botForm.token = bCfg.token || ''
      botForm.user_id = bCfg.user_id || ''
      botForm.api_host = bCfg.api_host || 'https://api.telegram.org'
      botForm.auto_save_enabled = bCfg.auto_save_enabled
      botForm.allowedChatsText = (bCfg.allowed_chat_ids || []).join(', ')
      botForm.includeKwText = (bCfg.include_keywords || []).join(', ')
      botForm.excludeKwText = (bCfg.exclude_keywords || []).join(', ')
      botForm.offline_account_name = bCfg.offline_account_name || ''
      botForm.offline_savepath = bCfg.offline_savepath || '/离线下载'
      botForm.share_savepath = bCfg.share_savepath || '/转存目录'
      botForm.auto_execute_share = bCfg.auto_execute_share
      botForm.reply_in_chat = bCfg.reply_in_chat
    }

    if (mCfg) {
      monForm.enabled = mCfg.enabled
      monForm.api_id = mCfg.api_id || ''
      monForm.api_hash = mCfg.api_hash || ''
      monForm.phone = mCfg.phone || ''
      monForm.monitored_chats = mCfg.monitored_chats || []
      monForm.includeKwText = (mCfg.include_keywords || []).join(', ')
      monForm.excludeKwText = (mCfg.exclude_keywords || []).join(', ')
      monForm.offline_account_name = mCfg.offline_account_name || ''
      monForm.offline_savepath = mCfg.offline_savepath || '/离线下载'
      monForm.share_savepath = mCfg.share_savepath || '/转存目录'
      monForm.auto_execute_share = mCfg.auto_execute_share
    }
  } catch {
    toast.error(config === 'none' ? '刷新 Telegram 状态失败' : '加载 Telegram 配置失败')
  } finally {
    loading.value = false
  }
}

function splitList(text: string): string[] {
  return text
    .split(/[\r\n,;，；]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

async function handleSaveBot() {
  savingBot.value = true
  try {
    await saveTelegramBotConfig({
      enabled: botForm.enabled,
      token: botForm.token,
      user_id: botForm.user_id,
      api_host: botForm.api_host,
      auto_save_enabled: botForm.auto_save_enabled,
      allowed_chat_ids: splitList(botForm.allowedChatsText),
      include_keywords: splitList(botForm.includeKwText),
      exclude_keywords: splitList(botForm.excludeKwText),
      offline_account_name: botForm.offline_account_name,
      offline_savepath: botForm.offline_savepath,
      share_savepath: botForm.share_savepath,
      auto_execute_share: botForm.auto_execute_share,
      reply_in_chat: botForm.reply_in_chat,
    })
    toast.success('Telegram 机器人配置已保存并立即重载轮询')
    botTestResult.value = null
    await loadTelegram('bot')
  } catch {
    // 全局提示
  } finally {
    savingBot.value = false
  }
}

async function handleTestBot() {
  testingBot.value = true
  try {
    const res = await testTelegramBot()
    botTestResult.value = res
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
    await loadTelegram()
  } catch (err: any) {
    const msg = err?.response?.data?.message || err?.message || '测试请求失败'
    botTestResult.value = { ok: false, step: 'request', message: msg }
    toast.error(msg)
  } finally {
    testingBot.value = false
  }
}

async function handleSendCode() {
  authStep.sending = true
  try {
    const res = await sendTelegramUserAuthCode({
      api_id: monForm.api_id.trim(),
      api_hash: monForm.api_hash.trim(),
      phone: monForm.phone.trim(),
    })
    authStep.sessionId = res.session_id
    authStep.needs2fa = false
    toast.success(res.message)
  } catch {
    // 全局提示
  } finally {
    authStep.sending = false
  }
}

async function handleVerifyCode() {
  if (!authStep.sessionId) return
  authStep.verifying = true
  try {
    const res = await verifyTelegramUserAuthCode({
      session_id: authStep.sessionId,
      code: authStep.code.trim(),
      password: authStep.password.trim(),
    })
    if (res.needs_2fa) {
      authStep.needs2fa = true
      toast.info(res.message)
      return
    }
    if (res.ok) {
      authStep.sessionId = ''
      authStep.code = ''
      authStep.password = ''
      authStep.needs2fa = false
      toast.success(res.message)
      await loadTelegram()
    }
  } catch {
    // 全局提示
  } finally {
    authStep.verifying = false
  }
}

async function handleLogoutUser() {
  const ok = await confirmDialog({
    title: '确认退出 Telegram 个人账号监控',
    description: '将退出当前登录状态并清除加密保存的会话，之后需重新短信验证登录。',
    confirmText: '确认退出',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    const res = await logoutTelegramUserMonitor()
    toast.success(res.message)
    dialogs.value = []
    await loadTelegram()
  } catch {
    // 全局提示
  }
}

async function handleLoadDialogs() {
  loadingDialogs.value = true
  try {
    dialogs.value = await fetchTelegramUserDialogs(120)
    toast.success(`已拉取 ${dialogs.value.length} 个群组与频道`)
  } catch {
    // 全局提示
  } finally {
    loadingDialogs.value = false
  }
}

const chatRef = ref('')
const autoJoin = ref(true)
const resolvingChat = ref(false)
const canResolveChat = computed(() =>
  canWriteTask.value && monForm.logged_in && Boolean(chatRef.value.trim()) && !resolvingChat.value && !savingMon.value,
)

async function handleResolveChat() {
  if (!canResolveChat.value) return
  resolvingChat.value = true
  try {
    const res = await resolveTelegramUserMonitorChat({
      chat_ref: chatRef.value.trim(),
      auto_join: autoJoin.value,
      add_to_monitor: true,
    })
    monForm.monitored_chats = res.monitored_chats
    chatRef.value = ''
    if (res.warning) toast.info(res.warning)
    else toast.success(res.message)
    monitorStatus.value = await fetchTelegramUserMonitorStatus()
  } catch {
    // 请求错误由全局提示，解析失败时保留输入。
  } finally {
    resolvingChat.value = false
  }
}

function isChatMonitored(chatId: string): boolean {
  return monForm.monitored_chats.some((c) => c.id === chatId && c.enabled !== false)
}

function toggleMonitorChat(chat: TelegramChatItem) {
  const idx = monForm.monitored_chats.findIndex((c) => c.id === chat.id)
  if (idx >= 0) {
    monForm.monitored_chats.splice(idx, 1)
  } else {
    monForm.monitored_chats.push({
      id: chat.id,
      title: chat.title,
      username: chat.username,
      type: chat.type,
      enabled: true,
    })
  }
}

async function handleSaveMonitor() {
  savingMon.value = true
  try {
    await saveTelegramUserMonitorConfig({
      enabled: monForm.enabled,
      api_id: monForm.api_id.trim(),
      api_hash: monForm.api_hash.trim(),
      phone: monForm.phone.trim(),
      monitored_chats: monForm.monitored_chats,
      include_keywords: splitList(monForm.includeKwText),
      exclude_keywords: splitList(monForm.excludeKwText),
      offline_account_name: monForm.offline_account_name.trim(),
      offline_savepath: monForm.offline_savepath.trim() || '/离线下载',
      share_savepath: monForm.share_savepath.trim() || '/转存目录',
      auto_execute_share: monForm.auto_execute_share,
    })
    toast.success('账号群组监控配置已保存并热重载')
    await loadTelegram('monitor')
  } catch {
    // 全局提示
  } finally {
    savingMon.value = false
  }
}

async function handleScanRecent(dryRun: boolean) {
  scanningRecent.value = true
  try {
    const res = await scanTelegramRecentMessages(20, dryRun)
    toast.success(
      `扫描 ${res.scanned_chats} 个群组共 ${res.scanned_messages} 条消息：命中 ${res.matched_links} 条链接，${dryRun ? '预演' : `自动执行 ${res.processed} 条`}`,
    )
    if (!dryRun) await loadTelegram()
  } catch {
    // 全局提示
  } finally {
    scanningRecent.value = false
  }
}

async function handleTestExtract(dryRun: boolean) {
  if (!testText.value.trim()) return
  try {
    testResult.value = await testTelegramExtract(testText.value, dryRun)
    if (!dryRun) {
      toast.success(`已执行 ${testResult.value.processed} 条链接`)
      await loadTelegram()
    }
  } catch {
    // 全局提示
  }
}

async function handleRetryCapture(id: string) {
  try {
    const res = await retryTelegramCapture(id)
    toast.success(`重试完成：${res.message}`)
    await loadTelegram()
  } catch {
    // 全局提示
  }
}

onMounted(() => void loadTelegram('both'))
</script>

<template>
  <div :class="props.embedded ? 'space-y-4' : 'min-h-full'">
    <PageHeader
      v-if="!props.embedded"
      title="Telegram 机器人与群组监控"
      subtitle="支持 Bot 私聊/进群秒抓磁力与网盘分享链接，以及个人账号（MTProto）实时监听任意公开/私密资源频道自动转存与 115 离线"
      :icon="Bot"
    >
      <template #actions>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadTelegram()">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新状态
        </Button>
      </template>
    </PageHeader>

    <div v-else class="flex flex-wrap items-center justify-between gap-2">
      <select v-model="activeTab" aria-label="Telegram 功能" class="max-w-full rounded-xl border bg-[hsl(var(--card))] px-3 py-2 text-xs">
        <option v-for="item in telegramRailItems" :key="item.key" :value="item.key">
          {{ item.label }}{{ item.badge ? '（' + item.badge + '）' : '' }}
        </option>
      </select>
      <Button size="sm" variant="outline" :disabled="loading" @click="loadTelegram()">
        <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新状态
      </Button>
    </div>

    <div :class="props.embedded ? 'space-y-4' : 'px-4 py-6 sm:px-6'">
      <div :class="props.embedded ? 'space-y-4' : 'mx-auto max-w-[1680px]'">
        <component :is="!props.embedded ? PageFrame : 'div'" :class="props.embedded ? 'space-y-4' : 'space-y-5'">
          <component
            :is="!props.embedded ? SettingsSubRail : 'div'"
            v-bind="
              !props.embedded
                ? { items: telegramRailItems, modelValue: activeTab, topDivider: false, ariaLabel: 'Telegram 导航' }
                : { class: 'space-y-4' }
            "
            @update:model-value="!props.embedded && (activeTab = $event as TabKey)"
          >
            <div class="space-y-5">
    <!-- 统一网络出口提示栏（Bot / MTProto / 通知统一复用设置 → 出站代理） -->
    <div
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3.5 py-2.5 text-xs"
      :class="
        isUsingGlobalProxy
          ? 'border-emerald-500/30 bg-emerald-500/8 text-emerald-800 dark:text-emerald-200'
          : 'border-sky-500/30 bg-sky-500/8 text-sky-800 dark:text-sky-200'
      "
    >
      <div class="flex items-center gap-2">
        <Globe class="h-4 w-4 shrink-0" />
        <span>
          <strong>Telegram 统一网络出口：</strong>{{ activeProxySummary }}（在「系统设置 → 网络与外观」开启「启用出站代理」后，机器人、个人号监控与通知均自动复用；如已配宿主机透明代理，保持直连即可）
        </span>
      </div>
      <button
        type="button"
        class="shrink-0 font-medium underline underline-offset-2 hover:opacity-80 cursor-pointer"
        @click="router.push('/settings?section=system&sub=network')"
      >
        去「系统设置 → 网络与外观」配置
      </button>
    </div>

    <!-- 顶部状态摘要（v2.39.13: 修复报错文本字体不协调与横向溢出跨卡遮挡） -->
    <div class="grid gap-3 sm:grid-cols-3">
      <div class="min-w-0 overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 text-xs space-y-1.5">
        <div class="flex items-center justify-between gap-2">
          <span class="font-semibold flex items-center gap-1.5 truncate"><Bot class="h-4 w-4 shrink-0 text-primary" />Telegram 机器人</span>
          <span
            class="shrink-0"
            :class="
              !botStatus?.enabled
                ? 'text-[hsl(var(--muted-foreground))]'
                : botStatus?.last_error
                  ? 'text-rose-600 dark:text-rose-400 font-medium'
                  : botStatus?.healthy
                    ? 'text-emerald-500 font-medium'
                    : 'text-amber-600 dark:text-amber-400 font-medium'
            "
          >
            {{
              !botStatus?.enabled
                ? '未启用'
                : botStatus?.last_error
                  ? '连接异常'
                  : botStatus?.healthy
                    ? '运行中'
                    : '待连接'
            }}
          </span>
        </div>
        <div class="text-[11px] text-[hsl(var(--muted-foreground))] break-words">
          出口：{{ botStatus?.proxy_summary || '—' }} · 最近轮询：{{ botStatus?.last_polled_at ? formatTime(botStatus.last_polled_at) : '—' }}
        </div>
        <button
          v-if="botStatus?.last_error"
          type="button"
          class="mt-1 flex w-full min-w-0 items-start gap-1.5 rounded-lg border border-rose-500/20 bg-rose-500/8 px-2.5 py-1.5 text-left text-[11.5px] leading-snug font-normal text-rose-700 transition hover:bg-rose-500/14 dark:text-rose-300 cursor-pointer"
          :title="botStatus.last_error_hint || botStatus.last_error"
          @click="openLogsSub"
        >
          <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-500" />
          <span class="min-w-0 flex-1 break-words line-clamp-2">{{ botStatus.last_error_hint || botStatus.last_error }}</span>
        </button>
      </div>

      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 text-xs space-y-1">
        <div class="flex items-center justify-between">
          <span class="font-semibold flex items-center gap-1.5"><Radio class="h-4 w-4 text-sky-500" />个人账号监控（MTProto）</span>
          <span :class="monitorStatus?.connected ? 'text-emerald-500 font-medium' : 'text-[hsl(var(--muted-foreground))]'">
            {{ monitorStatus?.connected ? '已连线监听' : monitorStatus?.logged_in ? '已登录待机' : '未登录' }}
          </span>
        </div>
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
          监控群组：{{ monitorStatus?.monitored_count ?? 0 }} 个 · 实时捕获：{{ monitorStatus?.captured_count ?? 0 }} 条
        </div>
      </div>

      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 text-xs space-y-1">
        <div class="flex items-center justify-between">
          <span class="font-semibold flex items-center gap-1.5"><History class="h-4 w-4 text-amber-500" />资源捕获记录</span>
          <span class="font-mono font-medium">{{ captures.length }} 条</span>
        </div>
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
          磁力自动送 115 离线（含广告过滤），网盘链接自动转存
        </div>
      </div>
    </div>

    <!-- Tab 1: Bot -->
    <div v-if="activeTab === 'bot'" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 space-y-4 text-xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="font-semibold text-sm">机器人连接与自动转存配置</div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            将 @BotFather 创建的机器人接入私聊或指定群组：私聊可发片名/链接直接搜片追剧、触发 AI 助手，群组可按白名单与关键词自动捕获网盘分享链或磁力。
          </p>
        </div>
        <div class="flex items-center gap-4">
          <label class="inline-flex items-center gap-2">启用机器人 <ToggleSwitch v-model="botForm.enabled" :disabled="!canWriteBot" /></label>
          <label class="inline-flex items-center gap-2">自动捕获链接 <ToggleSwitch v-model="botForm.auto_save_enabled" :disabled="!canWriteBot" /></label>
        </div>
      </div>

      <!-- 实时连接测试 / 轮询异常诊断提示 -->
      <div
        v-if="botTestResult"
        class="rounded-lg border px-3.5 py-2.5 text-xs space-y-1"
        :class="
          botTestResult.ok
            ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
            : 'border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300'
        "
      >
        <div class="flex flex-wrap items-center justify-between gap-2 font-medium">
          <span>{{ botTestResult.message }}</span>
          <button type="button" class="text-[11px] underline opacity-80 hover:opacity-100" @click="openLogsSub">
            查看完整日志
          </button>
        </div>
        <details v-if="botTestResult.raw_error" class="text-[11px] opacity-85">
          <summary class="cursor-pointer select-none">展开技术错误详情（已脱敏）</summary>
          <pre class="mt-1 whitespace-pre-wrap break-all font-mono text-[10px]">{{ botTestResult.raw_error }}</pre>
        </details>
      </div>
      <div
        v-else-if="botStatus?.last_error"
        class="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-700 dark:text-rose-300 space-y-1"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 font-medium">
          <span class="flex items-center gap-1.5">
            <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
            最近轮询失败：{{ botStatus.last_error_hint || botStatus.last_error }}
          </span>
          <button type="button" class="text-[11px] underline opacity-80 hover:opacity-100" @click="openLogsSub">
            查看运行日志
          </button>
        </div>
        <details class="text-[11px] opacity-85">
          <summary class="cursor-pointer select-none">展开技术错误详情（已脱敏）</summary>
          <pre class="mt-1 whitespace-pre-wrap break-all font-mono text-[10px]">{{ botStatus.last_error }}</pre>
        </details>
      </div>

      <div class="grid gap-3 md:grid-cols-2">
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">Bot Token（来自 @BotFather）</label>
          <Input v-model="botForm.token" type="password" placeholder="123456:ABC-DEF..." class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">管理员 Telegram User ID</label>
          <Input v-model="botForm.user_id" placeholder="如 123456789" class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">允许捕获的群组/频道 ID（逗号分隔，填 * 允许全部进群）</label>
          <Input v-model="botForm.allowedChatsText" placeholder="-1001234567890, @my_channel" class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">API Host（反代可选）</label>
          <Input v-model="botForm.api_host" placeholder="https://api.telegram.org" class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">115 磁力离线默认目录</label>
          <Input v-model="botForm.offline_savepath" placeholder="/离线下载" class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">网盘分享链接默认转存目录</label>
          <Input v-model="botForm.share_savepath" placeholder="/转存目录" class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">包含关键词（留空不限，逗号分隔）</label>
          <Input v-model="botForm.includeKwText" placeholder="4K, 2160p, 杜比" class="text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">排除关键词（逗号分隔）</label>
          <Input v-model="botForm.excludeKwText" placeholder="广告, 抢先版, 宣传" class="text-xs" />
        </div>
        <div class="space-y-1 md:col-span-2">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">指定 115 离线账号名（留空自动）</label>
          <Input v-model="botForm.offline_account_name" placeholder="留空自动选启用中的 115 账号" class="text-xs" />
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-4 pt-2">
        <label class="inline-flex items-center gap-2"><ToggleSwitch v-model="botForm.auto_execute_share" :disabled="!canWriteBot" />捕获网盘链接后立即执行转存</label>
        <label class="inline-flex items-center gap-2"><ToggleSwitch v-model="botForm.reply_in_chat" :disabled="!canWriteBot" />在群组/私聊回复执行结果</label>
        <div class="ml-auto flex gap-2">
          <Button size="sm" variant="outline" :disabled="!canWriteBot || testingBot" @click="handleTestBot">
            <Send class="mr-1 h-3.5 w-3.5" />发送测试消息
          </Button>
          <Button size="sm" :disabled="!canWriteBot || savingBot" @click="handleSaveBot">保存 Bot 配置</Button>
        </div>
      </div>
    </div>

    <!-- Tab 2: MTProto User Monitor -->
    <div v-else-if="activeTab === 'monitor'" class="space-y-4 text-xs">
      <div
        v-if="monitorStatus?.last_error"
        class="rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-xs text-rose-700 dark:text-rose-300"
      >
        <div class="font-medium flex items-center gap-1.5">
          <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
          个人账号监控异常：{{ monitorStatus.last_error }}
        </div>
      </div>
      <div id="tg-user-monitor" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="flex items-center gap-2 text-sm font-semibold">
              <Shield class="h-4 w-4 text-emerald-500" />
              Telegram 个人账号登录（API 密钥与会话静态加密保存）
            </div>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              与机器人不同，个人账号无需拉机器人进群即可直接监听你加入的任意公开/私密频道与资源群；前往 my.telegram.org 登录即可获取 api_id 与 api_hash。
            </p>
          </div>
          <div class="flex items-center gap-2">
            <span v-if="monForm.logged_in" class="inline-flex items-center gap-1 text-emerald-500 font-medium">
              <CheckCircle2 class="h-3.5 w-3.5" />已登录
            </span>
            <Button v-if="monForm.logged_in" size="sm" variant="outline" :disabled="!canWriteTask" @click="handleLogoutUser">
              <LogOut class="mr-1 h-3.5 w-3.5" />退出登录
            </Button>
          </div>
        </div>

        <p v-if="!monForm.telethon_available" class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-amber-600 dark:text-amber-400">
          当前环境尚未安装 telethon 依赖；使用官方 Docker 镜像已自动内置。
        </p>

        <div class="grid gap-3 md:grid-cols-3">
          <Input v-model="monForm.api_id" placeholder="api_id（my.telegram.org 申请）" class="text-xs" />
          <Input v-model="monForm.api_hash" type="password" placeholder="api_hash（留空保持不变）" class="text-xs" />
          <Input v-model="monForm.phone" placeholder="手机号（含区号，如 +8613800138000）" class="text-xs" />
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <Button size="sm" :disabled="!canWriteTask || authStep.sending" @click="handleSendCode">
            {{ authStep.sending ? '发送中...' : '1. 发送登录验证码' }}
          </Button>
          <template v-if="authStep.sessionId">
            <Input v-model="authStep.code" placeholder="输入 Telegram 收到的验证码" class="max-w-[200px] text-xs" />
            <Input
              v-if="authStep.needs2fa"
              v-model="authStep.password"
              type="password"
              placeholder="输入两步验证（2FA）密码"
              class="max-w-[200px] text-xs"
            />
            <Button size="sm" variant="default" :disabled="!canWriteTask || authStep.verifying" @click="handleVerifyCode">
              {{ authStep.verifying ? '校验中...' : '2. 验证并登录' }}
            </Button>
          </template>
        </div>
      </div>

      <!-- 群组选择与监控规则 -->
      <div id="tg-user-monitor-rules" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="text-sm font-semibold">监听群组/频道与自动转存规则</div>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              点击「拉取我的群组与频道」勾选需要监控的资源频道，匹配到网盘分享链接或磁力后按下方关键词规则自动落盘转存或提交 115 离线。
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-3">
            <label class="inline-flex items-center gap-2">开启后台实时监听 <ToggleSwitch v-model="monForm.enabled" :disabled="!canWriteTask" /></label>
            <Button size="sm" variant="outline" :disabled="!monForm.logged_in || loadingDialogs" @click="handleLoadDialogs">
              拉取我的群组与频道
            </Button>
          </div>
        </div>

        <form class="flex flex-wrap items-center gap-3" @submit.prevent="handleResolveChat">
          <Input
            v-model="chatRef"
            class="min-w-0 basis-full md:flex-1"
            aria-label="群组或频道链接"
            placeholder="粘贴群链接（https://t.me/xxx、t.me/+邀请码）、@username 或 -100 群 ID"
            maxlength="256"
            autocomplete="off"
            :disabled="!canWriteTask || resolvingChat"
          />
          <label class="inline-flex items-center gap-2 text-xs">
            <input v-model="autoJoin" type="checkbox" class="accent-[#E5B869]" :disabled="!canWriteTask || resolvingChat" />
            未入群自动加入
          </label>
          <Button type="submit" size="sm" :disabled="!canResolveChat">{{ resolvingChat ? '解析中…' : '一键解析并添加' }}</Button>
        </form>

        <div v-if="dialogs.length" class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3 max-h-60 overflow-y-auto rounded-lg border border-[hsl(var(--border))]/70 p-2.5">
          <button
            v-for="d in dialogs"
            :key="d.id"
            type="button"
            class="flex items-center justify-between rounded-lg border px-2.5 py-2 text-left transition"
            :class="isChatMonitored(d.id) ? 'border-primary bg-primary/10' : 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted))]/40'"
            :disabled="!canWriteTask || resolvingChat"
            @click="toggleMonitorChat(d)"
          >
            <div class="min-w-0">
              <div class="font-medium truncate">{{ d.title }}</div>
              <div class="text-[10px] text-[hsl(var(--muted-foreground))] font-mono">{{ d.type }} · {{ d.id }}</div>
            </div>
            <span class="text-[10px] font-semibold" :class="isChatMonitored(d.id) ? 'text-primary' : 'text-[hsl(var(--muted-foreground))]'">
              {{ isChatMonitored(d.id) ? '已监控' : '选择' }}
            </span>
          </button>
        </div>

        <div v-if="monForm.monitored_chats.length" class="flex flex-wrap gap-1.5">
          <span class="text-[11px] text-[hsl(var(--muted-foreground))] self-center">当前监控中：</span>
          <span
            v-for="c in monForm.monitored_chats"
            :key="c.id"
            class="inline-flex items-center gap-1 rounded-full border border-primary/40 bg-primary/10 px-2.5 py-0.5 text-[11px]"
          >
            {{ c.title }}
            <button type="button" class="hover:text-destructive" :disabled="!canWriteTask || resolvingChat" @click="toggleMonitorChat(c)">×</button>
          </span>
        </div>

        <div class="grid gap-3 md:grid-cols-2">
          <Input v-model="monForm.includeKwText" placeholder="包含关键词（逗号分隔，留空不限）" class="text-xs" />
          <Input v-model="monForm.excludeKwText" placeholder="排除关键词（逗号分隔）" class="text-xs" />
          <Input v-model="monForm.offline_savepath" placeholder="115 离线目录（默认 /离线下载）" class="text-xs" />
          <Input v-model="monForm.share_savepath" placeholder="网盘转存目录（默认 /转存目录）" class="text-xs" />
        </div>

        <div class="flex flex-wrap items-center gap-2 pt-1">
          <Button size="sm" :disabled="!canWriteTask || savingMon || resolvingChat" @click="handleSaveMonitor">保存监控配置并生效</Button>
          <Button size="sm" variant="outline" :disabled="!canWriteTask || !monForm.logged_in || scanningRecent" @click="handleScanRecent(true)">
            预演扫描最近 20 条
          </Button>
          <Button size="sm" variant="secondary" :disabled="!canWriteTask || !monForm.logged_in || scanningRecent" @click="handleScanRecent(false)">
            立即拉取最近 20 条并转存
          </Button>
        </div>
      </div>
    </div>

    <!-- Tab 3: Captures & Diagnostic Logs（单页平铺消除第四层嵌套 Tab） -->
    <div v-else class="space-y-4 text-xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">
          支持直接粘贴频道帖子测试链接提取与转存规则，下方实时查看资源捕获记录与诊断日志。
        </div>
        <button
          type="button"
          class="text-xs font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
          @click="router.push('/logs?module=telegram')"
        >
          前往统一日志中心查看全部 →
        </button>
      </div>

      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <MessageSquareCode class="h-4 w-4 text-primary" />
          消息链接提取与规则测试（粘贴任意 Telegram 频道帖子即可测试）
        </div>
        <textarea
          v-model="testText"
          rows="3"
          placeholder="粘贴包含 magnet:? 或 115/夸克/天翼/阿里/123 网盘分享链接与提取码的帖子..."
          class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 text-xs"
        />
        <div class="flex gap-2">
          <Button size="sm" variant="outline" :disabled="!canWriteTask" @click="handleTestExtract(true)">仅测试提取（预演）</Button>
          <Button size="sm" :disabled="!canWriteTask" @click="handleTestExtract(false)">立即提交转存/离线</Button>
        </div>
        <div v-if="testResult" class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-2.5 space-y-1">
          <div>命中 {{ testResult.matched_links }} 条链接 <span v-if="testResult.skipped_reason" class="text-amber-500">（{{ testResult.skipped_reason }}）</span></div>
          <div v-for="r in testResult.results" :key="r.url" class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
            [{{ getDriveTypeLabel(r.drive_type) }}] {{ r.title }} → {{ r.message }}
          </div>
        </div>
      </div>

      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden">
        <div v-if="!captures.length" class="py-12 text-center text-[hsl(var(--muted-foreground))]">暂无 Telegram 资源捕获记录</div>
        <table v-else class="w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/50 text-left text-[11px] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2">时间</th>
              <th class="px-3 py-2">来源</th>
              <th class="px-3 py-2">资源</th>
              <th class="px-3 py-2">状态</th>
              <th class="px-3 py-2 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border))]/60">
            <tr v-for="c in captures" :key="c.id">
              <td class="px-3 py-2 whitespace-nowrap text-[11px] text-[hsl(var(--muted-foreground))]">{{ formatTime(c.created_at) }}</td>
              <td class="px-3 py-2">
                <div class="font-medium">{{ c.chat_title }}</div>
                <div class="text-[10px] text-[hsl(var(--muted-foreground))]">{{ captureSources[c.source] || '其他来源' }}</div>
              </td>
              <td class="px-3 py-2">
                <div class="font-medium">[{{ getDriveTypeLabel(c.drive_type) }}] {{ c.title }}</div>
                <div class="text-[10px] font-mono text-[hsl(var(--muted-foreground))] truncate max-w-[320px]">{{ c.url }}</div>
              </td>
              <td class="px-3 py-2">
                <span class="font-medium" :class="c.status === 'failed' ? 'text-destructive' : 'text-emerald-600 dark:text-emerald-400'">
                  {{ captureStates[c.status] || '状态未知' }}
                </span>
                <div class="text-[10px] text-[hsl(var(--muted-foreground))]">{{ c.message }}</div>
              </td>
              <td class="px-3 py-2 text-right">
                <Button size="sm" variant="outline" :disabled="!canWriteTask" @click="handleRetryCapture(c.id)">重试</Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Runtime & Diagnostic Logs -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-4 py-3">
          <div class="flex items-center gap-2 font-semibold text-sm">
            <FileText class="h-4 w-4 text-primary" />
            <span>Telegram 运行与诊断日志（最近 {{ tgLogs.length }} 条，已自动脱敏 Bot Token）</span>
          </div>
          <Button size="sm" variant="outline" :disabled="loading" @click="loadTelegram()">
            <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
            刷新日志
          </Button>
        </div>

        <div v-if="!tgLogs.length" class="py-12 text-center text-[hsl(var(--muted-foreground))]">
          暂无运行日志；点击「保存 Bot 配置」或「发送测试消息」后会在此记录详细连接与排查结果。
        </div>
        <div v-else class="divide-y divide-[hsl(var(--border))]/60">
          <div v-for="log in tgLogs" :key="log.id" class="px-4 py-3 space-y-1">
            <div class="flex flex-wrap items-center gap-2">
              <span
                class="rounded px-1.5 py-0.5 text-[10px] font-semibold"
                :class="
                  log.status === 'failed'
                    ? 'bg-rose-500/15 text-rose-600 dark:text-rose-400'
                    : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400'
                "
              >
                {{ log.status === 'failed' ? '失败' : '正常' }}
              </span>
              <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--foreground))]">
                {{ formatLogAction(log.action) }}
              </span>
              <span class="text-[11px] text-[hsl(var(--muted-foreground))] font-mono">
                {{ log.created_at ? formatTime(log.created_at) : '—' }}
              </span>
            </div>
            <div class="text-xs text-[hsl(var(--foreground))] leading-relaxed">{{ log.summary }}</div>
            <div
              v-if="log.error_message && log.error_message !== log.summary"
              class="rounded bg-[hsl(var(--muted))]/50 px-2.5 py-1.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))] break-all"
            >
              {{ log.error_message }}
            </div>
          </div>
        </div>
      </div>
    </div>
            </div>
          </component>
        </component>
      </div>
    </div>
  </div>
</template>
