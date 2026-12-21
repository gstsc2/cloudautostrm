<script setup lang="ts">
import { fetchRiskAlertsConfig, updateRiskAlertsConfig, type RiskAlertsConfig } from '@/api/notifications'
import BaseModal from '@/components/ui/BaseModal.vue'
import { ref, computed, watch, onMounted, onBeforeUnmount, reactive } from 'vue'
import { createReusableTemplate } from '@vueuse/core'
import { copyToClipboard } from '@/lib/clipboard'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import {
  AlertTriangle,
  Bell,
  Send,
  Loader2,
  Check,
  Settings2,
  Eye,
  EyeOff,
  X,
  ChevronDown,
  ChevronUp,
  Copy,
  RefreshCw,
  Sparkles,
} from 'lucide-vue-next'
import WebPushCard from '@/components/business/settings/WebPushCard.vue'
import { useToast } from '@/composables/useToast'
import { NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useNotificationsQuery } from '@/hooks/queries/extensions'
import { useUpdateNotificationConfigMutation, useTestNotificationMutation } from '@/hooks/mutations/notifications'
import {
  fetchNotificationTemplates,
  saveNotificationTemplates,
  type NotifyTemplatesConfig,
} from '@/api/opsCenter'
import {
  fetchWecomAgentConfig,
  updateWecomAgentConfig,
  testWecomAgentSend,
  fetchWecomAgentMenu,
  syncWecomAgentMenu,
  deleteWecomAgentMenu,
  type WecomAgentConfig,
  type WecomMenuResponse,
} from '@/api/aiAgent'

const { toast } = useToast()
const auth = useAuthStore()
const canReadNotify = computed(() => auth.permissions.includes(NOTIFY_READ))
const canWriteNotify = computed(() => auth.permissions.includes(NOTIFY_WRITE))
const canReadTask = computed(() => auth.permissions.includes(TASK_READ))
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))

// ─── Queries & Mutations ───────────────────────────────────────────
const { data: notifData, isLoading, refetch: refetchNotif } = useNotificationsQuery(() => canReadNotify.value)
const updateMutation = useUpdateNotificationConfigMutation()
const testMutation = useTestNotificationMutation()

// ─── Local State ───────────────────────────────────────────────────
const configData = ref<Record<string, any>>({})
const editingChannel = ref<string | null>(null)
const editingChannelEnableOnSave = ref(true)
const testingChannel = ref<string | null>(null)
const revealedFields = ref<Record<string, boolean>>({})
const notifyTemplates = ref<NotifyTemplatesConfig | null>(null)
const savingTemplates = ref(false)
const showMoreChannels = ref(false)

// ─── 企业微信应用统一配置（单向推送通知 + 双向 AI 对话回调收发合一） ───
const wecomAgentLoading = ref(false)
const wecomAgentSaving = ref(false)
const wecomAgentTesting = ref(false)
const wecomAgentData = ref<WecomAgentConfig | null>(null)
const wecomMenuLoading = ref(false)
const wecomMenuSyncing = ref(false)
const wecomMenuDeleting = ref(false)
const wecomMenuData = ref<WecomMenuResponse | null>(null)
const wecomMenuCustomOpen = ref(false)
const wecomMenuJson = ref('')
const wecomAgentForm = reactive({
  notify_enabled: false,
  enabled: false,
  corp_id: '',
  agent_id: '',
  corp_secret: '',
  token: '',
  encoding_aes_key: '',
  api_origin: 'https://qyapi.weixin.qq.com',
  allowed_users_text: '',
  allow_all_users: false,
  default_touser: '',
  auto_save_links: true,
})

const wecomCallbackPath = computed(() => wecomAgentData.value?.callback_path || '/api/inbound/wecom')
const wecomCallbackExampleUrl = computed(() => {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  return `${origin}${wecomCallbackPath.value}`
})

const wecomWhitelistEmptyWarn = computed(
  () => wecomAgentForm.enabled && !wecomAgentForm.allow_all_users && !wecomAgentForm.allowed_users_text.trim(),
)

const wecomCallbackStatusLabel = computed(() => {
  const st = wecomAgentData.value?.last_callback?.status || ''
  const map: Record<string, { text: string; cls: string }> = {
    verified: { text: 'URL 校验通过', cls: 'text-emerald-600 dark:text-emerald-400' },
    replied: { text: '已收到并回复', cls: 'text-emerald-600 dark:text-emerald-400' },
    queued: { text: '已接收处理中', cls: 'text-sky-600 dark:text-sky-400' },
    forbidden_user: { text: '被白名单拦截', cls: 'text-amber-600 dark:text-amber-400' },
    disabled: { text: '双向开关未开', cls: 'text-amber-600 dark:text-amber-400' },
    signature_failed: { text: '签名校验失败', cls: 'text-rose-600 dark:text-rose-400' },
    decrypt_failed: { text: 'AES 解密失败', cls: 'text-rose-600 dark:text-rose-400' },
    reply_failed: { text: 'AI 处理或回推失败', cls: 'text-rose-600 dark:text-rose-400' },
    not_configured: { text: '凭据不完整', cls: 'text-rose-600 dark:text-rose-400' },
  }
  return map[st] || { text: st || '未知状态', cls: 'text-[hsl(var(--muted-foreground))]' }
})

async function addUserToWecomWhitelist(userId: string) {
  const clean = String(userId || '').trim()
  if (!clean) return
  const existing = wecomAgentForm.allowed_users_text
    .split(/[\r\n,;，；]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!existing.some((u) => u.toLowerCase() === clean.toLowerCase())) {
    existing.push(clean)
  }
  wecomAgentForm.allowed_users_text = existing.join(', ')
  const ok = await handleSaveWecomUnified({ keepOpen: true, silentSuccessToast: true })
  if (ok) {
    toast.success(`已将 ${clean} 加入白名单并自动保存生效`)
  }
}

async function loadWecomAgentConfig() {
  wecomAgentLoading.value = true
  try {
    const d = await fetchWecomAgentConfig()
    wecomAgentData.value = d
    const hasSavedWecom = Boolean(
      hasValue(configData.value.QYWX_AM) || (d && d.corp_id && d.agent_id && d.has_corp_secret),
    )
    // 首次未配置时弹窗内默认勾选启用单向推送，避免保存后忘记开启
    wecomAgentForm.notify_enabled = hasSavedWecom ? isChannelEnabled('wecom_app') : true
    wecomAgentForm.enabled = Boolean(d.enabled)
    wecomAgentForm.corp_id = d.corp_id || ''
    wecomAgentForm.agent_id = d.agent_id || ''
    wecomAgentForm.corp_secret = ''
    wecomAgentForm.token = ''
    wecomAgentForm.encoding_aes_key = ''
    wecomAgentForm.api_origin = d.api_origin || 'https://qyapi.weixin.qq.com'
    wecomAgentForm.allowed_users_text = (d.allowed_users || []).join(', ')
    wecomAgentForm.allow_all_users = Boolean(d.allow_all_users)
    wecomAgentForm.default_touser = d.default_touser || ''
    wecomAgentForm.auto_save_links = d.auto_save_links ?? true
  } catch {
    // 无权限或未初始化时静默降级
  } finally {
    wecomAgentLoading.value = false
  }
}

async function copyWecomCallbackUrl(mode: 'full' | 'path') {
  const text = mode === 'path' ? wecomCallbackPath.value : wecomCallbackExampleUrl.value
  const ok = await copyToClipboard(text)
  if (ok) {
    toast.success(mode === 'path' ? `已复制回调路径：${text}` : `已复制回调地址：${text}`)
  } else {
    toast.error('复制失败，请手动选中复制')
  }
}

async function handleSaveWecomUnified(options?: { keepOpen?: boolean; silentSuccessToast?: boolean }): Promise<boolean> {
  wecomAgentSaving.value = true
  try {
    const hasCompleteCreds = Boolean(
      wecomAgentForm.corp_id.trim() &&
      wecomAgentForm.agent_id.trim() &&
      (wecomAgentForm.corp_secret.trim() || wecomAgentData.value?.has_corp_secret),
    )
    const wasConfigured = Boolean(
      hasValue(configData.value.QYWX_AM) ||
      (wecomAgentData.value && wecomAgentData.value.corp_id && wecomAgentData.value.agent_id && wecomAgentData.value.has_corp_secret),
    )
    const effectiveNotifyEnabled = !wasConfigured && hasCompleteCreds ? true : wecomAgentForm.notify_enabled
    wecomAgentForm.notify_enabled = effectiveNotifyEnabled
    const payload: Parameters<typeof updateWecomAgentConfig>[0] = {
      enabled: wecomAgentForm.enabled,
      corp_id: wecomAgentForm.corp_id.trim(),
      agent_id: wecomAgentForm.agent_id.trim(),
      api_origin: wecomAgentForm.api_origin.trim() || 'https://qyapi.weixin.qq.com',
      allowed_users: wecomAgentForm.allowed_users_text,
      allow_all_users: wecomAgentForm.allow_all_users,
      default_touser: wecomAgentForm.default_touser.trim(),
      auto_save_links: wecomAgentForm.auto_save_links,
      sync_notify: true,
      notify_enabled: effectiveNotifyEnabled,
    }
    if (wecomAgentForm.corp_secret.trim()) payload.corp_secret = wecomAgentForm.corp_secret.trim()
    if (wecomAgentForm.token.trim()) payload.token = wecomAgentForm.token.trim()
    if (wecomAgentForm.encoding_aes_key.trim()) payload.encoding_aes_key = wecomAgentForm.encoding_aes_key.trim()
    const saved = await updateWecomAgentConfig(payload)
    wecomAgentData.value = saved
    wecomAgentForm.corp_secret = ''
    wecomAgentForm.token = ''
    wecomAgentForm.encoding_aes_key = ''
    await refetchNotif()
    if (!options?.silentSuccessToast) {
      if (wecomWhitelistEmptyWarn.value) {
        toast.info('已保存，但双向 AI 白名单为空且未允许全员，发消息会被拦截')
      } else {
        toast.success('企业微信应用配置已保存（推送与双向 AI 已同步）')
      }
    }
    if (!options?.keepOpen) {
      closeChannelEditor()
    }
    return true
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '保存企业微信应用配置失败')
    return false
  } finally {
    wecomAgentSaving.value = false
  }
}

async function handleSaveAndTestWecomUnified() {
  const ok = await handleSaveWecomUnified({ keepOpen: true, silentSuccessToast: true })
  if (!ok) return
  await handleTestWecomAgent()
}

async function handleTestWecomAgent() {
  wecomAgentTesting.value = true
  try {
    const res = await testWecomAgentSend(wecomAgentForm.default_touser.trim() || undefined)
    if (res.ok) toast.success(res.message || '企业微信应用测试消息已发送')
    else toast.error(res.message || '发送失败')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '测试发送失败')
  } finally {
    wecomAgentTesting.value = false
  }
}

async function loadWecomMenu() {
  wecomMenuLoading.value = true
  try {
    const res = await fetchWecomAgentMenu()
    wecomMenuData.value = res
    const source =
      (res.remote_buttons && res.remote_buttons.length > 0
        ? res.remote_buttons
        : res.local_synced_buttons && res.local_synced_buttons.length > 0
          ? res.local_synced_buttons
          : res.default_buttons) || []
    wecomMenuJson.value = JSON.stringify(source, null, 2)
  } catch {
    // 忽略加载异常
  } finally {
    wecomMenuLoading.value = false
  }
}

async function handleSyncWecomMenu(useCustom: boolean) {
  wecomMenuSyncing.value = true
  try {
    let buttons: Array<Record<string, any>> | undefined
    if (useCustom && wecomMenuJson.value.trim()) {
      const parsed = JSON.parse(wecomMenuJson.value)
      if (!Array.isArray(parsed) || parsed.length === 0) {
        toast.error('自定义菜单必须是包含 1~3 个一级菜单对象的 JSON 数组')
        return
      }
      buttons = parsed
    }
    const res = await syncWecomAgentMenu(buttons)
    toast.success(res.message || '自定义菜单已同步至企业微信')
    await loadWecomMenu()
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '同步自定义菜单失败')
  } finally {
    wecomMenuSyncing.value = false
  }
}

async function handleDeleteWecomMenu() {
  wecomMenuDeleting.value = true
  try {
    const res = await deleteWecomAgentMenu()
    toast.success(res.message || '已清空企业微信自定义菜单')
    await loadWecomMenu()
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '清空自定义菜单失败')
  } finally {
    wecomMenuDeleting.value = false
  }
}

const riskConfig = ref<RiskAlertsConfig | null>(null)
const riskBusy = ref(false)
const riskController = new AbortController()
const riskFields = [
  { key: 'ip_conflict_window_seconds', label: '115 出口冲突统计时长（秒）', min: 1, max: 3600 },
  { key: 'ip_conflict_threshold', label: '115 冲突次数', min: 1, max: 1000 },
  { key: 'surge_window_seconds', label: '123 网盘拦截统计时长（秒）', min: 1, max: 3600 },
  { key: 'surge_threshold', label: '123 网盘拦截次数', min: 1, max: 1000 },
  { key: 'failure_window_seconds', label: '起播统计时长（秒）', min: 1, max: 3600 },
  { key: 'failure_min_samples', label: '最少起播次数', min: 1, max: 10000 },
  { key: 'failure_rate_pct', label: '起播失败率（%）', min: 0, max: 100 },
  { key: 'cooldown_seconds', label: '重复告警间隔（秒）', min: 0, max: 86400 },
] as const

async function loadRiskConfig() {
  if (!canReadNotify.value || riskBusy.value) return
  riskBusy.value = true
  try {
    riskConfig.value = await fetchRiskAlertsConfig(riskController.signal)
  } catch {
    riskConfig.value = null
  } finally {
    riskBusy.value = false
  }
}

async function saveRiskConfig() {
  if (!canWriteNotify.value || !riskConfig.value || riskBusy.value) return
  const draft = { ...riskConfig.value }
  for (const { key, label, min, max } of riskFields) {
    const n = draft[key]
    if (!Number.isFinite(n) || n < min || n > max || (key === 'failure_rate_pct' ? n <= 0 : !Number.isInteger(n))) {
      if (key === 'failure_rate_pct') return toast.info('起播失败率须大于 0 且不超过 100%')
      return toast.info(`请检查${label}，范围为 ${min} 至 ${max}`)
    }
  }
  riskBusy.value = true
  try {
    riskConfig.value = await updateRiskAlertsConfig(draft, riskController.signal)
    if (!riskController.signal.aborted) toast.success('告警设置已保存')
  } catch {
    if (!riskController.signal.aborted) toast.error('保存告警设置失败，请稍后重试')
  } finally {
    riskBusy.value = false
  }
}

onBeforeUnmount(() => riskController.abort())

async function loadNotifyTemplates() {
  try {
    notifyTemplates.value = await fetchNotificationTemplates()
  } catch {
    // 忽略未初始化场景
  }
}

async function handleSaveTemplates() {
  if (!notifyTemplates.value) return
  savingTemplates.value = true
  try {
    notifyTemplates.value = await saveNotificationTemplates(notifyTemplates.value)
    toast.success('通知模板与静默策略已保存')
  } catch {
    toast.error('保存通知模板失败')
  } finally {
    savingTemplates.value = false
  }
}

onMounted(() => {
  if (canReadNotify.value) {
    if (props.mode !== 'channels') void loadNotifyTemplates()
    void loadRiskConfig()
  }
  if (canReadTask.value) {
    void loadWecomAgentConfig()
  }
})

const [DefineEventPills, EventPills] = createReusableTemplate<{ channelId: string }>()
const eventCategories = {
  subscription: '订阅追剧',
  transfer: '资源转存',
  organize: '整理入库',
  strm_sync: '同步与STRM',
  health: '媒体库巡检',
  risk_alert: '风控告警',
  system: '系统与插件',
}
const allCategories = Object.keys(eventCategories)
let routeTimer: ReturnType<typeof setTimeout> | undefined
const fieldDraft = ref<Record<string, string>>({})
const routesDisabled = computed(() => !canWriteNotify.value || !notifData.value || updateMutation.isPending.value)

function selectedCategories(channelId: string): string[] {
  const list = configData.value.__channel_event_routes?.[channelId]
  return Array.isArray(list) ? list : allCategories
}

function changeCategory(channelId: string, key?: string) {
  if (routesDisabled.value) return
  const routes = { ...configData.value.__channel_event_routes }
  const current = selectedCategories(channelId)
  const next = key ? allCategories.filter(k => current.includes(k) !== (k === key)) : allCategories
  if (next.length === allCategories.length) delete routes[channelId]
  else routes[channelId] = next
  configData.value.__channel_event_routes = routes
  clearTimeout(routeTimer)
  routeTimer = setTimeout(() => void saveConfig(true), 350)
}

onBeforeUnmount(() => {
  if (routeTimer) void saveConfig(true)
})

// Sync remote data → local state
watch(
  () => notifData.value,
  (val) => {
    if (val) {
      const merged: Record<string, any> = { ...(val.default_config || {}), ...(val.config || {}) }
      // Deep-copy the channel-enabled map: the spread above only clones the top level,
      // so the nested map would otherwise stay a reference into the (readonly) query cache
      // and in-place writes to it would silently no-op.
      const rawEnabled = merged.__channel_enabled
      merged.__channel_enabled =
        rawEnabled && typeof rawEnabled === 'object' && !Array.isArray(rawEnabled) ? { ...rawEnabled } : {}
      if (routeTimer) merged.__channel_event_routes = configData.value.__channel_event_routes
      configData.value = { ...merged, ...fieldDraft.value }
    }
  },
  { immediate: true },
)

// ─── Channel Definitions ───────────────────────────────────────────
interface ChannelField {
  key: string
  label: string
  type: 'text' | 'password' | 'number' | 'switch' | 'textarea'
  placeholder?: string
  rows?: number
}

interface ChannelDef {
  id: string
  title: string
  summary: string
  usageNote?: string
  featured?: boolean
  required_keys: string[]
  fields: ChannelField[]
}

const channels: ChannelDef[] = [
  {
    id: 'telegram',
    title: 'Telegram',
    summary: 'Bot 推送与双向指令（网络出口复用「设置 → 出站代理」）',
    usageNote: '适合海外或已配透明代理/出站代理的环境；同时支持机器人控制台交互与 AI 智能体对话。',
    featured: true,
    required_keys: ['TG_BOT_TOKEN', 'TG_USER_ID'],
    fields: [
      { key: 'TG_BOT_TOKEN', label: 'Bot Token', type: 'password' },
      { key: 'TG_USER_ID', label: 'Chat ID', type: 'text' },
      { key: 'TG_API_HOST', label: 'API Host（代理统一走「设置 → 出站代理」）', type: 'text', placeholder: 'https://api.telegram.org' },
    ],
  },
  {
    id: 'wecom_bot',
    title: '企业微信机器人',
    summary: '最简单 · 群内单向推送（免公网、免可信 IP）',
    usageNote: '【与企业微信应用的区别】群机器人只需在企微群右键「添加群机器人」复制 key（UUID）或完整 Webhook URL 即可，无需公网域名和可信 IP；但仅支持单向发群通知，不能接收回复或对话。',
    featured: true,
    required_keys: ['QYWX_KEY'],
    fields: [
      { key: 'QYWX_KEY', label: 'Webhook Key / URL', type: 'password', placeholder: '支持直接填 key（UUID）或完整 Webhook URL' },
    ],
  },
  {
    id: 'wecom_app',
    title: '企业微信应用（推送 + 双向 AI）',
    summary: '一份凭据收发合一：微信私聊推送通知 + 接收消息调用 AI 智能体/发链接转存',
    usageNote: '【与企业微信机器人的区别】群机器人仅能往企微群发单向通知；自建应用填一次 CorpID/AgentID/Secret 即可同时用于「单向私聊推送（微信插件直收）」和「双向 AI 对话与自动转存（回调地址 /api/inbound/wecom）」。',
    featured: true,
    required_keys: ['QYWX_AM'],
    fields: [],
  },
  {
    id: 'bark',
    title: 'Bark',
    summary: 'iOS / macOS 极速推送（安装 Bark App 复制设备码即可）',
    usageNote: '苹果设备推荐：无需公网与代理，直接填 Bark App 提供的设备码或完整推送 URL。',
    featured: true,
    required_keys: ['BARK_PUSH'],
    fields: [
      { key: 'BARK_PUSH', label: 'Bark URL / 设备码', type: 'text', placeholder: 'https://api.day.app/xxx' },
      { key: 'BARK_GROUP', label: '分组', type: 'text', placeholder: 'cloudautostrm' },
      { key: 'BARK_SOUND', label: '提示音', type: 'text', placeholder: 'minuet' },
      { key: 'BARK_ICON', label: '图标 URL', type: 'text' },
      { key: 'BARK_LEVEL', label: '通知等级', type: 'text', placeholder: 'active / timeSensitive / passive' },
    ],
  },
  {
    id: 'feishu',
    title: '飞书机器人',
    summary: '飞书群单向通知（免公网，填自定义机器人 Key 或 URL）',
    featured: true,
    required_keys: ['FSKEY'],
    fields: [
      { key: 'FSKEY', label: 'Webhook Key / URL', type: 'password', placeholder: '支持直接填 key 或完整 Webhook URL' },
    ],
  },
  {
    id: 'dingding',
    title: '钉钉机器人',
    summary: '钉钉群单向通知（需填 Token 与加签 Secret）',
    featured: true,
    required_keys: ['DD_BOT_TOKEN', 'DD_BOT_SECRET'],
    fields: [
      { key: 'DD_BOT_TOKEN', label: 'Token', type: 'password' },
      { key: 'DD_BOT_SECRET', label: 'Secret', type: 'password' },
    ],
  },
  {
    id: 'smtp',
    title: 'SMTP 邮件',
    summary: '通过 QQ/163/自建邮箱发送邮件通知',
    required_keys: ['SMTP_SERVER', 'SMTP_EMAIL', 'SMTP_PASSWORD'],
    fields: [
      { key: 'SMTP_SERVER', label: 'SMTP 服务器', type: 'text', placeholder: 'smtp.example.com:465' },
      { key: 'SMTP_SSL', label: 'SSL', type: 'switch' },
      { key: 'SMTP_EMAIL', label: '邮箱', type: 'text' },
      { key: 'SMTP_PASSWORD', label: '密码', type: 'password' },
      { key: 'SMTP_NAME', label: '发件人名称', type: 'text' },
      { key: 'SMTP_EMAIL_TO', label: '收件人', type: 'text', placeholder: '多个用逗号分隔' },
    ],
  },
  {
    id: 'pushplus',
    title: 'PushPlus',
    summary: '第三方微信公众号推送服务（填 Token 即可）',
    required_keys: ['PUSH_PLUS_TOKEN'],
    fields: [
      { key: 'PUSH_PLUS_TOKEN', label: 'Token', type: 'password' },
      { key: 'PUSH_PLUS_USER', label: '群组编码', type: 'text', placeholder: '可选' },
      { key: 'PUSH_PLUS_TEMPLATE', label: '模板', type: 'text', placeholder: 'html / txt / markdown' },
      { key: 'PUSH_PLUS_CHANNEL', label: '渠道', type: 'text', placeholder: 'wechat / webhook / cp / mail' },
    ],
  },
  {
    id: 'serverj',
    title: 'Server酱',
    summary: '微信/多端聚合推送（填 SendKey）',
    required_keys: ['PUSH_KEY'],
    fields: [
      { key: 'PUSH_KEY', label: 'SendKey', type: 'password' },
    ],
  },
  {
    id: 'pushdeer',
    title: 'PushDeer',
    summary: '开源无 App/轻应用推送（支持自建服务）',
    required_keys: ['DEER_KEY'],
    fields: [
      { key: 'DEER_KEY', label: 'Key', type: 'password' },
      { key: 'DEER_URL', label: 'URL', type: 'text', placeholder: 'https://api2.pushdeer.com/message/push' },
    ],
  },
  {
    id: 'gotify',
    title: 'Gotify',
    summary: '自托管实时推送服务端',
    required_keys: ['GOTIFY_URL', 'GOTIFY_TOKEN'],
    fields: [
      { key: 'GOTIFY_URL', label: 'URL', type: 'text', placeholder: 'https://push.example.de:8080' },
      { key: 'GOTIFY_TOKEN', label: 'Token', type: 'password' },
      { key: 'GOTIFY_PRIORITY', label: '优先级', type: 'number' },
    ],
  },
  {
    id: 'ntfy',
    title: 'Ntfy',
    summary: '轻量级 Pub-Sub 手机/桌面推送（支持自建）',
    required_keys: ['NTFY_TOPIC'],
    fields: [
      { key: 'NTFY_URL', label: 'URL', type: 'text', placeholder: 'https://ntfy.sh' },
      { key: 'NTFY_TOPIC', label: 'Topic', type: 'text' },
      { key: 'NTFY_PRIORITY', label: '优先级', type: 'text', placeholder: '3' },
      { key: 'NTFY_TOKEN', label: 'Token', type: 'password' },
    ],
  },
  {
    id: 'wxpusher',
    title: 'WxPusher',
    summary: '微信实时消息推送平台',
    required_keys: ['WXPUSHER_APP_TOKEN'],
    fields: [
      { key: 'WXPUSHER_APP_TOKEN', label: 'App Token', type: 'password' },
      { key: 'WXPUSHER_TOPIC_IDS', label: 'Topic IDs', type: 'text', placeholder: '多个用 ; 分隔' },
      { key: 'WXPUSHER_UIDS', label: 'UIDs', type: 'text', placeholder: '多个用 ; 分隔' },
    ],
  },
  {
    id: 'webhook',
    title: '自定义 Webhook',
    summary: '向任意自建 HTTP 接口自定义发送 JSON/表单',
    required_keys: ['WEBHOOK_URL', 'WEBHOOK_METHOD'],
    fields: [
      { key: 'WEBHOOK_URL', label: 'URL', type: 'text', placeholder: '支持 $title / $content 替换' },
      { key: 'WEBHOOK_METHOD', label: '方法', type: 'text', placeholder: 'POST / GET' },
      { key: 'WEBHOOK_HEADERS', label: 'Headers', type: 'textarea', rows: 2, placeholder: 'JSON 字符串' },
      { key: 'WEBHOOK_BODY', label: 'Body', type: 'textarea', rows: 3, placeholder: '支持 $title / $content' },
      { key: 'WEBHOOK_CONTENT_TYPE', label: 'Content-Type', type: 'text', placeholder: 'application/json' },
    ],
  },
  {
    id: 'gocqhttp',
    title: 'go-cqhttp',
    summary: 'QQ 机器人私聊/群聊推送接口',
    required_keys: ['GOBOT_URL', 'GOBOT_QQ'],
    fields: [
      { key: 'GOBOT_URL', label: 'URL', type: 'text', placeholder: 'http://127.0.0.1/send_private_msg' },
      { key: 'GOBOT_QQ', label: 'QQ', type: 'text' },
      { key: 'GOBOT_TOKEN', label: 'Token', type: 'password' },
    ],
  },
  {
    id: 'pushme',
    title: 'PushMe',
    summary: '安卓轻量极速消息推送',
    required_keys: ['PUSHME_KEY'],
    fields: [
      { key: 'PUSHME_KEY', label: 'Key', type: 'password' },
      { key: 'PUSHME_URL', label: 'URL', type: 'text' },
    ],
  },
  {
    id: 'weplus',
    title: '微加机器人',
    summary: '微加第三方微信机器人推送',
    required_keys: ['WE_PLUS_BOT_TOKEN'],
    fields: [
      { key: 'WE_PLUS_BOT_TOKEN', label: 'Token', type: 'password' },
      { key: 'WE_PLUS_BOT_RECEIVER', label: 'Receiver', type: 'text' },
      { key: 'WE_PLUS_BOT_VERSION', label: 'Version', type: 'text', placeholder: 'pro' },
    ],
  },
  {
    id: 'dodo',
    title: 'DoDo 机器人',
    summary: 'DoDo 社区频道机器人推送',
    required_keys: ['DODO_BOTTOKEN', 'DODO_BOTID', 'DODO_SOURCEID'],
    fields: [
      { key: 'DODO_BOTTOKEN', label: 'Bot Token', type: 'password' },
      { key: 'DODO_BOTID', label: 'Bot ID', type: 'text' },
      { key: 'DODO_LANDSOURCEID', label: 'Land Source ID', type: 'text' },
      { key: 'DODO_SOURCEID', label: 'Source ID', type: 'text' },
    ],
  },
]

// ─── Computed Helpers ──────────────────────────────────────────────
function hasValue(value: any): boolean {
  if (typeof value === 'boolean') return value
  if (typeof value === 'number') return !Number.isNaN(value) && value !== 0
  return String(value ?? '').trim() !== ''
}

function isChannelEnabled(channelId: string): boolean {
  const map = configData.value.__channel_enabled
  if (!map || typeof map !== 'object') return false
  return map[channelId] === true
}

function isChannelConfigured(channel: ChannelDef): boolean {
  if (channel.id === 'wecom_app') {
    const hasAm = hasValue(configData.value.QYWX_AM)
    const d = wecomAgentData.value
    const hasUnified = Boolean(d && d.corp_id && d.agent_id && d.has_corp_secret)
    return hasAm || hasUnified
  }
  return channel.required_keys.every((k) => hasValue(configData.value[k]))
}

function toggleChannel(channelId: string) {
  // Rebuild the map and the top-level object instead of mutating shared/readonly refs in place,
  // otherwise the toggled value never changes and the request payload stays the same.
  const map = { ...(configData.value.__channel_enabled || {}) }
  map[channelId] = !map[channelId]
  configData.value = { ...configData.value, __channel_enabled: map }
  if (channelId === 'wecom_app') {
    wecomAgentForm.notify_enabled = Boolean(map.wecom_app)
  }
  saveConfig()
}

function openChannelEditor(channelId: string) {
  revealedFields.value = {}
  editingChannel.value = channelId
  const def = channels.find((c) => c.id === channelId)
  // 首次配置弹窗内默认开启，已配置过的沿用当前开关状态
  editingChannelEnableOnSave.value = def && !isChannelConfigured(def) ? true : isChannelEnabled(channelId)
  if (channelId === 'wecom_app') {
    void loadWecomAgentConfig()
    void loadWecomMenu()
  }
}

function closeChannelEditor() {
  for (const key of Object.keys(fieldDraft.value)) {
    configData.value[key] = notifData.value?.config?.[key] ?? notifData.value?.default_config?.[key]
  }
  fieldDraft.value = {}
  editingChannel.value = null
  revealedFields.value = {}
}

const editingChannelDef = computed(() => channels.find((c) => c.id === editingChannel.value) || null)

function isRevealed(key: string): boolean {
  return revealedFields.value[key] === true
}

function toggleReveal(key: string) {
  revealedFields.value = { ...revealedFields.value, [key]: !revealedFields.value[key] }
}

function fieldInputType(field: ChannelField): string {
  if (field.type === 'password') return isRevealed(field.key) ? 'text' : 'password'
  return field.type
}

function getFieldValue(key: string): string {
  const val = configData.value[key]
  if (val === undefined || val === null) return ''
  return String(val)
}

function setFieldValue(key: string, value: string) {
  fieldDraft.value[key] = value
  configData.value[key] = value
}

// ─── Actions ──────────────────────────────────────────────────────
async function saveConfig(routesOnly = false): Promise<boolean> {
  clearTimeout(routeTimer)
  routeTimer = undefined
  if (routesOnly && !canWriteNotify.value) return false
  try {
    // Send a plain deep clone so no reactive/readonly proxy leaks into the request payload
    // Category autosave must never submit credentials still being edited.
    const source = routesOnly
      ? { ...notifData.value?.config, __channel_event_routes: configData.value.__channel_event_routes }
      : configData.value
    const payload = JSON.parse(JSON.stringify(source))
    const res: any = await updateMutation.mutateAsync(payload)
    const autoEvents: string[] = Array.isArray(res?.auto_enabled_events) ? res.auto_enabled_events : []
    if (autoEvents.length > 0) {
      toast.success(`配置已保存，已自动启用 ${autoEvents.length} 个关键事件通知`)
      void loadNotifyTemplates()
    } else {
      toast.success('配置已保存')
    }
    return true
  } catch (e: any) {
    if (routesOnly) configData.value.__channel_event_routes = notifData.value?.config?.__channel_event_routes
    toast.error(e?.response?.data?.message || '保存失败')
    return false
  }
}

function applyEditingChannelEnableState() {
  const def = editingChannelDef.value
  if (!def || def.id === 'wecom_app') return
  const map = { ...(configData.value.__channel_enabled || {}) }
  if (isChannelConfigured(def)) {
    map[def.id] = Boolean(editingChannelEnableOnSave.value)
  }
  configData.value = { ...configData.value, __channel_enabled: map }
}

async function saveChannelEditor() {
  applyEditingChannelEnableState()
  const ok = await saveConfig()
  if (ok) closeChannelEditor()
}

async function saveAndTestChannelEditor() {
  const def = editingChannelDef.value
  if (!def) return
  if (!isChannelConfigured(def)) {
    toast.error('请先填写完整必填凭据后再测试发送')
    return
  }
  applyEditingChannelEnableState()
  const ok = await saveConfig()
  if (!ok) return
  await testChannel(def.id)
}

async function testChannel(channelId: string) {
  testingChannel.value = channelId
  try {
    const result = await testMutation.mutateAsync({
      title: '测试通知',
      content: '这是一条来自 cloudautostrm 的测试消息。',
      channels: [channelId],
    })
    const channelResult = result.results.find((r) => r.channel === channelId)
    if (channelResult?.ok) {
      toast.success(`${getChannelTitle(channelId)} 测试发送成功`)
    } else {
      toast.error(`测试失败: ${channelResult?.error || '未知错误'}`)
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '测试发送失败')
  } finally {
    testingChannel.value = null
  }
}

function getChannelTitle(id: string): string {
  return channels.find((c) => c.id === id)?.title || id
}

const testingEventKey = ref<string | null>(null)

async function testEventTemplate(eventKey: string) {
  testingEventKey.value = eventKey
  try {
    const result = await testMutation.mutateAsync({
      title: '',
      content: '',
      event_key: eventKey,
    })
    if (result.ok) {
      toast.success(result.message || '事件测试通知已发送')
    } else {
      toast.error(result.message || '事件测试发送失败')
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '事件模板测试发送失败')
  } finally {
    testingEventKey.value = null
  }
}

// Summary & 分组（常用 6 渠道 + 已配置/已启用的其他渠道置顶，其余未配置小众渠道默认折叠）
const primaryChannels = computed(() =>
  channels.filter((c) => c.featured || isChannelConfigured(c) || isChannelEnabled(c.id)),
)
const secondaryChannels = computed(() =>
  channels.filter((c) => !c.featured && !isChannelConfigured(c) && !isChannelEnabled(c.id)),
)

const summary = computed(() => {
  const configured = channels.filter((c) => isChannelConfigured(c)).length
  const enabled = channels.filter((c) => isChannelEnabled(c.id)).length
  return { total: channels.length, configured, enabled }
})

const props = withDefaults(
  defineProps<{
    /** channels: 仅渲染推送渠道与企微卡片（由外层 NotifyAndChannelsSection 统一管理顶栏与模板） */
    mode?: 'all' | 'channels'
  }>(),
  {
    mode: 'all',
  },
)

const activeSubTab = ref<'channels' | 'templates'>('channels')
</script>

<template>
  <div>
    <DefineEventPills v-slot="{ channelId }">
      <div class="flex flex-wrap items-center gap-1.5 text-[11px]" role="group" aria-label="通知类型" :data-channel="channelId">
        <button
          v-for="(label, key) in eventCategories" :key="key" type="button"
          class="rounded-full border px-2.5 py-1 transition disabled:cursor-not-allowed"
          :class="selectedCategories(channelId).includes(key)
            ? 'border-[hsl(var(--primary)/0.48)] bg-[hsl(var(--primary)/0.13)] text-[hsl(var(--foreground))] font-medium'
            : 'border-[hsl(var(--border))] bg-transparent text-[hsl(var(--muted-foreground)/0.75)] hover:text-[hsl(var(--foreground))]'"
          :disabled="routesDisabled" :aria-pressed="selectedCategories(channelId).includes(key)"
          @click="changeCategory(channelId, key)"
        >{{ label }}</button>
        <button
          v-if="selectedCategories(channelId).length < allCategories.length"
          type="button" class="ml-auto px-2 py-1 font-medium hover:underline"
          :disabled="routesDisabled" @click="changeCategory(channelId)"
        >全选</button>
        <span v-if="!selectedCategories(channelId).length" class="w-full text-[hsl(var(--muted-foreground))]">已暂停自动通知</span>
      </div>
    </DefineEventPills>

    <!-- Standalone section selector -->
    <div v-if="props.mode !== 'channels'" class="mb-4 flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-lg font-semibold text-[hsl(var(--foreground))]">🔔 通知与企微应用</h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">
          管理消息通知渠道与事件规则 ·
          <span class="text-[hsl(var(--foreground))]">{{ summary.enabled }}</span> 已启用 /
          <span class="text-[hsl(var(--foreground))]">{{ summary.configured }}</span> 已配置 /
          {{ summary.total }} 个渠道
        </p>
      </div>
      <select v-model="activeSubTab" aria-label="通知设置" class="rounded-xl border bg-[hsl(var(--card))] px-3 py-2 text-xs">
        <option value="channels">推送渠道与企微</option>
        <option value="templates">事件模板与浏览器推送</option>
      </select>
    </div>

    <template v-if="props.mode === 'channels' || activeSubTab === 'channels'">
    <section v-if="canReadNotify" class="mb-4 rounded-xl border bg-[hsl(var(--card))] p-4 text-xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 class="flex items-center gap-2 text-sm font-semibold"><Bell class="h-4 w-4 text-[#E5B869]" />风控与起播异常主动告警</h3>
        <label v-if="riskConfig" class="flex items-center gap-1.5">
          <input v-model="riskConfig.enabled" type="checkbox" :disabled="!canWriteNotify || riskBusy" />启用告警
        </label>
      </div>
      <p class="my-2 leading-relaxed text-[hsl(var(--muted-foreground))]">账号冻结、115 出口冲突、123 网盘频繁拦截或起播失败率过高时，通过已订阅「风控告警」的渠道通知。</p>
      <template v-if="riskConfig">
        <details class="rounded-lg bg-[hsl(var(--muted)/0.35)] px-3 py-2">
          <summary class="cursor-pointer font-medium">触发条件与重复提醒间隔</summary>
          <fieldset :disabled="!canWriteNotify || riskBusy" class="mt-3 grid grid-cols-2 gap-3 lg:grid-cols-4">
            <label v-for="field in riskFields" :key="field.key" class="flex flex-col justify-between gap-1">
              {{ field.label }}
              <input v-model.number="riskConfig[field.key]" type="number" :min="field.min" :max="field.max"
                :step="field.key === 'failure_rate_pct' ? 'any' : 1" required
                class="h-8 w-full rounded-lg border bg-[hsl(var(--background))] px-2 tabular-nums disabled:opacity-60" />
            </label>
          </fieldset>
        </details>
        <div class="mt-3 flex flex-wrap items-center justify-between gap-2">
          <label class="flex items-center gap-1.5">
            <input v-model="riskConfig.bypass_quiet_hours_for_critical" type="checkbox" :disabled="!canWriteNotify || riskBusy" />
            严重告警在静默时段也立即发送
          </label>
          <Button v-if="canWriteNotify" size="sm" class="h-8 text-xs" :disabled="riskBusy" @click="saveRiskConfig">保存告警设置</Button>
        </div>
      </template>
      <p v-else-if="riskBusy">正在读取告警设置…</p>
      <p v-else>暂时无法读取告警设置。<button type="button" class="underline" @click="loadRiskConfig">重试</button></p>
    </section>

    <!-- 选型速览提示（解决企微机器人 vs 企微应用混淆） -->
    <div class="mb-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-4 py-2.5 text-xs text-[hsl(var(--muted-foreground))] leading-relaxed">
      <strong class="text-[hsl(var(--foreground))]">怎么选？</strong>
      只收群推送选 <strong class="text-[hsl(var(--foreground))]">企业微信机器人 / 飞书 / Bark</strong>（最简单，免公网、免可信 IP）；
      要在微信里个人直收或双向给 AI 发消息/发链接转存，点下方 <strong class="text-[hsl(var(--foreground))]">企业微信应用（推送 + 双向 AI）</strong> 一处配齐（或选 <strong class="text-[hsl(var(--foreground))]">Telegram</strong>）。
    </div>

    <!-- Loading -->
    <div v-if="isLoading" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
      <Skeleton v-for="i in 6" :key="i" class="h-28 w-full rounded-lg" />
    </div>

    <!-- Primary Channel Grid -->
    <template v-else>
      <div class="mb-2 flex items-center justify-between">
        <h3 class="text-xs font-semibold uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
          常用与已配置渠道（{{ primaryChannels.length }}）
        </h3>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        <div
          v-for="channel in primaryChannels"
          :key="channel.id"
          class="flex flex-col rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden transition-shadow hover:shadow-sm"
        >
          <!-- Card Header -->
          <div class="flex items-start gap-3 px-4 py-3 flex-1">
            <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-md bg-[hsl(var(--muted))]">
              <Bell class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
            </div>
            <div class="flex-1 min-w-0">
              <div class="flex items-center gap-1.5 flex-wrap">
                <span class="text-sm font-medium text-[hsl(var(--foreground))]">{{ channel.title }}</span>
                <Badge
                  :variant="isChannelConfigured(channel) ? 'default' : 'secondary'"
                  class="text-[10px] px-1.5 py-0"
                >
                  {{ isChannelConfigured(channel) ? '已配置' : '未配置' }}
                </Badge>
                <Badge
                  v-if="isChannelEnabled(channel.id)"
                  variant="default"
                  class="text-[10px] px-1.5 py-0 bg-green-600"
                >
                  {{ channel.id === 'wecom_app' ? '推送已启' : '已启用' }}
                </Badge>
                <Badge
                  v-if="channel.id === 'wecom_app' && wecomAgentData?.enabled"
                  variant="default"
                  class="text-[10px] px-1.5 py-0 bg-indigo-600"
                >
                  双向 AI 已启
                </Badge>
              </div>
              <p class="mt-1 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                {{ channel.summary }}
              </p>
            </div>
            <!-- Toggle -->
            <button
              class="relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border-2 border-transparent transition-colors mt-0.5"
              :class="[
                isChannelEnabled(channel.id) ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]',
                (channel.id === 'wecom_app' ? canWriteTask : canWriteNotify) ? 'cursor-pointer' : 'cursor-not-allowed opacity-55',
              ]"
              :disabled="channel.id === 'wecom_app' ? !canWriteTask : !canWriteNotify"
              role="switch"
              :aria-checked="isChannelEnabled(channel.id)"
              @click.stop="toggleChannel(channel.id)"
            >
              <span
                class="pointer-events-none block h-4 w-4 rounded-full bg-white shadow-sm ring-0 transition-transform"
                :class="isChannelEnabled(channel.id) ? 'translate-x-4' : 'translate-x-0'"
              />
            </button>
          </div>

          <div class="px-4 pb-3"><EventPills :channel-id="channel.id" /></div>

          <!-- Action Bar -->
          <div class="flex items-center gap-1 border-t border-[hsl(var(--border))] px-3 py-1.5 bg-[hsl(var(--muted))]/30">
            <Button
              variant="ghost"
              size="sm"
              class="h-7 text-xs px-2"
              @click="openChannelEditor(channel.id)"
            >
              <Settings2 class="mr-1 h-3 w-3" />
              配置
            </Button>
            <Button
              variant="ghost"
              size="sm"
              class="h-7 text-xs px-2"
              :disabled="(channel.id === 'wecom_app' ? !canWriteTask : !canWriteNotify) || !isChannelConfigured(channel) || testingChannel === channel.id"
              @click="testChannel(channel.id)"
            >
              <Loader2 v-if="testingChannel === channel.id" class="mr-1 h-3 w-3 animate-spin" />
              <Send v-else class="mr-1 h-3 w-3" />
              测试
            </Button>
            <span
              v-if="channel.id === 'wecom_app' && wecomWhitelistEmptyWarn"
              class="ml-auto inline-flex items-center gap-1 text-[10px] font-medium text-amber-600 dark:text-amber-400"
              title="已开启双向 AI，但白名单为空且未允许全员，消息会被安全拦截"
            >
              <AlertTriangle class="h-3 w-3" />
              白名单为空
            </span>
          </div>
        </div>
      </div>

      <!-- Secondary (Collapsible) Channels -->
      <div v-if="secondaryChannels.length > 0" class="mt-4">
        <button
          type="button"
          class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] transition-colors"
          @click="showMoreChannels = !showMoreChannels"
        >
          <ChevronUp v-if="showMoreChannels" class="h-3.5 w-3.5" />
          <ChevronDown v-else class="h-3.5 w-3.5" />
          {{ showMoreChannels ? '收起更多渠道' : `展开更多通知渠道（${secondaryChannels.length} 个小众/自建渠道）` }}
        </button>

        <div v-if="showMoreChannels" class="mt-3 grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          <div
            v-for="channel in secondaryChannels"
            :key="channel.id"
            class="flex flex-col rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden transition-shadow hover:shadow-sm"
          >
            <div class="flex items-start gap-3 px-4 py-3 flex-1">
              <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-md bg-[hsl(var(--muted))]">
                <Bell class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
              </div>
              <div class="flex-1 min-w-0">
                <div class="flex items-center gap-1.5 flex-wrap">
                  <span class="text-sm font-medium text-[hsl(var(--foreground))]">{{ channel.title }}</span>
                  <Badge variant="secondary" class="text-[10px] px-1.5 py-0">未配置</Badge>
                </div>
                <p class="mt-1 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                  {{ channel.summary }}
                </p>
              </div>
              <button
                class="relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border-2 border-transparent transition-colors mt-0.5 bg-[hsl(var(--muted))]"
                :class="canWriteNotify ? 'cursor-pointer' : 'cursor-not-allowed opacity-55'"
                :disabled="!canWriteNotify"
                role="switch"
                :aria-checked="false"
                @click.stop="toggleChannel(channel.id)"
              >
                <span class="pointer-events-none block h-4 w-4 rounded-full bg-white shadow-sm ring-0 transition-transform translate-x-0" />
              </button>
            </div>
            <div class="flex items-center gap-1 border-t border-[hsl(var(--border))] px-3 py-1.5 bg-[hsl(var(--muted))]/30">
              <Button variant="ghost" size="sm" class="h-7 text-xs px-2" @click="openChannelEditor(channel.id)">
                <Settings2 class="mr-1 h-3 w-3" />
                配置
              </Button>
              <Button variant="ghost" size="sm" class="h-7 text-xs px-2" disabled>
                <Send class="mr-1 h-3 w-3" />
                测试
              </Button>
            </div>
          </div>
        </div>
      </div>
    </template>
    </template>

    <!-- Channel Config Modal（企业微信应用为收发合一统一面板，其它渠道通用字段渲染） -->
    <BaseModal
      :open="Boolean(editingChannelDef)"
      hide-header
      :width="editingChannelDef?.id === 'wecom_app' ? 'max-w-2xl' : 'max-w-lg'"
      z-class="z-[80]"
      @close="closeChannelEditor"
    >
      <template v-if="editingChannelDef">
          <!-- Header -->
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div class="flex items-center gap-2.5">
              <div class="flex h-8 w-8 items-center justify-center rounded-md bg-[hsl(var(--muted))]">
                <Sparkles v-if="editingChannelDef.id === 'wecom_app'" class="h-4 w-4 text-[hsl(var(--primary))]" />
                <Bell v-else class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
              </div>
              <div>
                <div class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ editingChannelDef.title }}</div>
                <div class="text-xs text-[hsl(var(--muted-foreground))]">
                  {{ editingChannelDef.id === 'wecom_app' ? '一份应用凭据同时用于「单向推送通知」与「双向 AI 接收消息回调」' : '渠道配置' }}
                </div>
              </div>
            </div>
            <Button variant="ghost" size="sm" class="h-7 w-7 p-0" @click="closeChannelEditor"><X class="h-4 w-4" /></Button>
          </div>

          <!-- Body: 企业微信应用统一面板 -->
          <div v-if="editingChannelDef.id === 'wecom_app'" class="flex-1 space-y-4 overflow-y-auto px-5 py-4">
            <EventPills :channel-id="editingChannelDef.id" />
            <div v-if="wecomAgentLoading" class="py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
              正在加载企业微信应用配置...
            </div>
            <template v-else>
              <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                {{ editingChannelDef.usageNote }}
              </div>

              <!-- 区块 1：基础凭据（推送 & 双向 AI 共用） -->
              <div class="space-y-3 rounded-xl border border-[hsl(var(--border))] p-3.5">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">1. 应用基础凭据（推送通知与双向 AI 共用，无需手拼 QYWX_AM）</div>
                <div class="grid gap-3 sm:grid-cols-2">
                  <div class="space-y-1">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">企业 ID（CorpID）</label>
                    <Input v-model="wecomAgentForm.corp_id" class="h-8 text-xs" placeholder="wwxxxxxxxxxxxxxxxx" />
                  </div>
                  <div class="space-y-1">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">自建应用 AgentId</label>
                    <Input v-model="wecomAgentForm.agent_id" class="h-8 text-xs" placeholder="1000002" />
                  </div>
                  <div class="space-y-1">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      应用 Secret {{ wecomAgentData?.has_corp_secret ? '（已配置，留空保持不变）' : '' }}
                    </label>
                    <Input v-model="wecomAgentForm.corp_secret" type="password" class="h-8 text-xs" placeholder="自建应用 Secret" />
                  </div>
                  <div class="space-y-1">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">默认推送/测试接收人 UserID</label>
                    <Input v-model="wecomAgentForm.default_touser" class="h-8 text-xs" placeholder="例如 ZhangSan 或 @all" />
                  </div>
                  <div class="space-y-1 sm:col-span-2">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      企业微信 API 代理地址（选填，用于转发通知解决动态 IP / 企业可信 IP 限制；留空则直连官方）
                    </label>
                    <Input v-model="wecomAgentForm.api_origin" class="h-8 text-xs" placeholder="https://qyapi.weixin.qq.com（或填写你的公网转发代理如 http://x.x.x.x:8080）" />
                  </div>
                </div>
                <label class="inline-flex items-center gap-2 pt-1 text-xs font-medium cursor-pointer text-[hsl(var(--foreground))]">
                  <input v-model="wecomAgentForm.notify_enabled" type="checkbox" class="rounded" />
                  启用「企业微信应用」单向系统通知推送（追剧更新 / 整理完成 / 告警私聊推送）
                </label>
              </div>

              <!-- 区块 2：双向 AI 对话与接收消息回调 -->
              <div class="space-y-3 rounded-xl border border-[hsl(var(--border))] p-3.5">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="text-xs font-semibold text-[hsl(var(--foreground))]">2. 双向 AI 对话与接收消息回调（可选）</div>
                  <div class="flex flex-wrap items-center gap-3 text-xs">
                    <label class="inline-flex items-center gap-1.5 cursor-pointer font-medium">
                      <input v-model="wecomAgentForm.enabled" type="checkbox" class="rounded" />
                      启用双向回调
                    </label>
                    <label class="inline-flex items-center gap-1.5 cursor-pointer text-[hsl(var(--muted-foreground))]">
                      <input v-model="wecomAgentForm.auto_save_links" type="checkbox" class="rounded" />
                      直发链接自动转存
                    </label>
                  </div>
                </div>

                <!-- 回调地址栏 -->
                <div class="rounded-lg border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] p-2.5 space-y-1.5">
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <span class="text-[11px] font-medium text-[hsl(var(--foreground))]">接收消息服务器回调地址（填到企微后台「接收消息 → 设置 API 接收 → URL」）</span>
                    <div class="flex items-center gap-1.5">
                      <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="copyWecomCallbackUrl('path')">
                        <Copy class="mr-1 h-3 w-3" /> 复制路径
                      </Button>
                      <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="copyWecomCallbackUrl('full')">
                        <Copy class="mr-1 h-3 w-3" /> 复制当前地址
                      </Button>
                    </div>
                  </div>
                  <div class="font-mono text-[11px] break-all rounded bg-[hsl(var(--background))] px-2 py-1.5 border border-[hsl(var(--border)/0.6)] text-[hsl(var(--foreground))]">
                    https://&lt;你的公网域名&gt;{{ wecomCallbackPath }}
                  </div>
                  <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    注意：该地址必须能被<strong>企业微信公网服务器</strong>访问（不能填 192.168.x.x 内网 IP），由公网反代转发到本容器的 <code>{{ wecomCallbackPath }}</code>；先在此保存 Token / EncodingAESKey，再去企微后台点保存验签。
                  </p>
                </div>

                <!-- 白名单为空高危提示 -->
                <div
                  v-if="wecomWhitelistEmptyWarn"
                  class="flex items-start gap-2 rounded-lg border border-amber-500/45 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
                >
                  <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
                  <div>
                    <strong>当前白名单为空且未允许所有企业成员：</strong>企业微信发来的消息会被安全拦截且不会回复！请在下方填入你的企微 UserID（企微后台「通讯录 → 成员账号」），或勾选「允许所有企业成员」。
                  </div>
                </div>

                <div class="grid gap-3 sm:grid-cols-2">
                  <div class="space-y-1">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      回调 Token {{ wecomAgentData?.has_token ? '（已配置，留空保持不变）' : '' }}
                    </label>
                    <Input v-model="wecomAgentForm.token" type="password" class="h-8 text-xs" placeholder="企微后台随机生成的 Token" />
                  </div>
                  <div class="space-y-1">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      EncodingAESKey（43 位）{{ wecomAgentData?.has_encoding_aes_key ? '（已配置，留空保持不变）' : '' }}
                    </label>
                    <Input v-model="wecomAgentForm.encoding_aes_key" type="password" class="h-8 text-xs" placeholder="企微后台随机生成的 43 位密钥" />
                  </div>
                  <div class="space-y-1 sm:col-span-2">
                    <label class="text-[11px] text-[hsl(var(--muted-foreground))]">允许对话的企微 UserID 白名单（大小写不敏感，多个用逗号分隔）</label>
                    <Input v-model="wecomAgentForm.allowed_users_text" class="h-8 text-xs" placeholder="例如 HuFangChao, LiSi（注意不是微信昵称，而是企微通讯录里的账号 ID）" />
                  </div>
                </div>

                <label class="inline-flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
                  <input v-model="wecomAgentForm.allow_all_users" type="checkbox" class="rounded" />
                  允许本企业所有成员对话（适合仅个人使用的自建企业，免维护白名单）
                </label>

                <!-- 最近一次回调诊断状态 -->
                <div class="rounded-lg border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-2.5 text-xs space-y-1.5">
                  <div class="flex items-center justify-between gap-2">
                    <span class="font-medium text-[hsl(var(--foreground))]">最近一次入站回调诊断</span>
                    <Button size="sm" variant="ghost" class="h-6 px-2 text-[11px]" @click="loadWecomAgentConfig">
                      <RefreshCw class="mr-1 h-3 w-3" /> 刷新诊断
                    </Button>
                  </div>
                  <template v-if="wecomAgentData?.last_callback">
                    <div class="flex flex-wrap items-center gap-2 text-[11px]">
                      <span class="font-semibold" :class="wecomCallbackStatusLabel.cls">{{ wecomCallbackStatusLabel.text }}</span>
                      <span class="font-mono text-[hsl(var(--muted-foreground))]">{{ wecomAgentData.last_callback.method }}</span>
                      <span v-if="wecomAgentData.last_callback.from_user" class="font-mono text-[hsl(var(--foreground))]">
                        UserID: {{ wecomAgentData.last_callback.from_user }}
                      </span>
                      <span class="text-[hsl(var(--muted-foreground))]">{{ wecomAgentData.last_callback.at }}</span>
                    </div>
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ wecomAgentData.last_callback.detail }}</p>
                    <Button
                      v-if="wecomAgentData.last_callback.status === 'forbidden_user' && wecomAgentData.last_callback.from_user"
                      size="sm"
                      variant="outline"
                      class="h-6 px-2 text-[11px]"
                      :disabled="wecomAgentSaving"
                      @click="addUserToWecomWhitelist(wecomAgentData.last_callback.from_user)"
                    >
                      + 加入白名单并自动保存（{{ wecomAgentData.last_callback.from_user }}）
                    </Button>
                  </template>
                  <p v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    容器启动以来尚未收到任何 <code>/api/inbound/wecom</code> 回调请求。如果企微发消息没反应，请先确认：① 企微后台已填写公网可访问的 <code>https://&lt;域名&gt;/api/inbound/wecom</code> 并保存通过；② 反代已正确转发到本容器；③ 白名单已填你的 UserID 或已勾选「允许所有企业成员」。
                  </p>
                </div>
              </div>

              <!-- 区块 3：应用底部自定义菜单 -->
              <div class="space-y-3 rounded-xl border border-[hsl(var(--border))] p-3.5">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div class="text-xs font-semibold text-[hsl(var(--foreground))]">3. 应用底部自定义菜单（微信内点菜单直调 AI）</div>
                    <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                      在企业微信应用底部生成 3 组快捷菜单（系统概览 / 追剧整理 / AI 助手），点击后自动触发回调由 AI 智能体回复结果。
                    </p>
                  </div>
                  <div class="flex flex-wrap items-center gap-1.5">
                    <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="!canWriteTask || wecomMenuSyncing" @click="handleSyncWecomMenu(false)">
                      <Loader2 v-if="wecomMenuSyncing" class="mr-1 h-3 w-3 animate-spin" />
                      一键同步默认菜单
                    </Button>
                    <Button size="sm" variant="ghost" class="h-7 px-2 text-xs" @click="wecomMenuCustomOpen = !wecomMenuCustomOpen">
                      {{ wecomMenuCustomOpen ? '收起 JSON' : '自定义 JSON' }}
                    </Button>
                    <Button size="sm" variant="ghost" class="h-7 px-2 text-xs text-rose-600 dark:text-rose-400" :disabled="!canWriteTask || wecomMenuDeleting" @click="handleDeleteWecomMenu">
                      清空菜单
                    </Button>
                  </div>
                </div>

                <div v-if="wecomMenuLoading" class="text-[11px] text-[hsl(var(--muted-foreground))]">正在读取企业微信线上菜单...</div>
                <div v-else class="space-y-2">
                  <div class="flex flex-wrap items-center gap-2 text-[11px]">
                    <span class="text-[hsl(var(--muted-foreground))]">菜单状态：</span>
                    <span v-if="wecomMenuData?.remote_buttons && wecomMenuData.remote_buttons.length > 0" class="text-emerald-600 dark:text-emerald-400 font-medium">
                      已配置 {{ wecomMenuData.remote_buttons.length }} 组一级菜单（{{ wecomMenuData.remote_buttons.map((b: any) => b.name).join(' / ') }}）
                    </span>
                    <template v-else-if="wecomMenuData?.remote_unsupported">
                      <span
                        v-if="wecomMenuData?.local_synced_buttons && wecomMenuData.local_synced_buttons.length > 0"
                        class="text-emerald-600 dark:text-emerald-400 font-medium"
                      >
                        已下发 {{ wecomMenuData.local_synced_buttons.length }} 组一级菜单（{{ wecomMenuData.local_synced_buttons.map((b: any) => b.name).join(' / ') }}）
                      </span>
                      <span class="text-[hsl(var(--muted-foreground))]">
                        {{
                          wecomMenuData?.local_synced_buttons && wecomMenuData.local_synced_buttons.length > 0
                            ? '· 当前代理仅支持下发，不支持回查线上菜单'
                            : (wecomMenuData.remote_note || '当前代理未转发 /cgi-bin/menu/get（常见于 MoviePilot 类代理），不影响点上方「一键同步默认菜单」下发')
                        }}
                      </span>
                    </template>
                    <span v-else-if="wecomMenuData?.remote_error" class="text-amber-600 dark:text-amber-400">
                      查询失败：{{ wecomMenuData.remote_error }}
                    </span>
                    <span v-else class="text-[hsl(var(--muted-foreground))]">尚未下发自定义菜单（点上方「一键同步默认菜单」即可生成）</span>
                  </div>

                  <div class="grid gap-2 sm:grid-cols-3 text-[11px]">
                    <div
                      v-for="(grp, gIdx) in (
                        (wecomMenuData?.remote_buttons && wecomMenuData.remote_buttons.length > 0
                          ? wecomMenuData.remote_buttons
                          : wecomMenuData?.local_synced_buttons && wecomMenuData.local_synced_buttons.length > 0
                            ? wecomMenuData.local_synced_buttons
                            : wecomMenuData?.default_buttons) || []
                      )"
                      :key="gIdx"
                      class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-2.5 py-2"
                    >
                      <div class="font-medium text-[hsl(var(--foreground))]">{{ grp.name }}</div>
                      <div class="mt-1 flex flex-wrap gap-1 text-[10px] text-[hsl(var(--muted-foreground))]">
                        <span
                          v-for="(sub, sIdx) in (grp.sub_button || [])"
                          :key="sIdx"
                          class="rounded bg-[hsl(var(--background))] px-1.5 py-0.5 border border-[hsl(var(--border)/0.6)]"
                        >
                          {{ sub.name }}
                        </span>
                      </div>
                    </div>
                  </div>

                  <div v-if="wecomMenuCustomOpen" class="space-y-2 pt-1">
                    <textarea
                      v-model="wecomMenuJson"
                      rows="8"
                      class="w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-2.5 font-mono text-[11px] text-[hsl(var(--foreground))]"
                      placeholder='[{"name":"系统概览","sub_button":[{"type":"click","name":"健康检查","key":"cas_health"}]}]'
                    />
                    <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                      <span>提示：自定义 click 菜单的 key 若非内置 cas_*，会直接作为指令文本发给 AI 智能体。</span>
                      <Button size="sm" class="h-7 px-2.5 text-xs" :disabled="!canWriteTask || wecomMenuSyncing" @click="handleSyncWecomMenu(true)">
                        同步上方自定义 JSON
                      </Button>
                    </div>
                  </div>
                </div>
              </div>
            </template>
          </div>

          <!-- Body: 其它通知渠道通用配置 -->
          <div v-else class="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <EventPills :channel-id="editingChannelDef.id" />
            <div
              v-if="editingChannelDef.usageNote"
              class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]"
            >
              {{ editingChannelDef.usageNote }}
            </div>
            <div v-for="field in editingChannelDef.fields" :key="field.key" class="space-y-1.5">
              <label class="text-xs font-medium text-[hsl(var(--muted-foreground))]">{{ field.label }}</label>
              <!-- Switch -->
              <div v-if="field.type === 'switch'" class="flex items-center">
                <button
                  class="relative inline-flex h-5 w-9 cursor-pointer items-center rounded-full border-2 border-transparent transition-colors"
                  :class="getFieldValue(field.key) === 'true' || getFieldValue(field.key) === '1' ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]'"
                  role="switch"
                  @click="setFieldValue(field.key, getFieldValue(field.key) === 'true' || getFieldValue(field.key) === '1' ? 'false' : 'true')"
                >
                  <span
                    class="pointer-events-none block h-4 w-4 rounded-full bg-white shadow-sm ring-0 transition-transform"
                    :class="getFieldValue(field.key) === 'true' || getFieldValue(field.key) === '1' ? 'translate-x-4' : 'translate-x-0'"
                  />
                </button>
              </div>
              <!-- Textarea -->
              <textarea
                v-else-if="field.type === 'textarea'"
                :value="getFieldValue(field.key)"
                :placeholder="field.placeholder"
                :rows="field.rows || 3"
                class="flex w-full rounded-md border border-input bg-background px-3 py-2 text-sm ring-offset-background placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                @input="setFieldValue(field.key, ($event.target as HTMLTextAreaElement).value)"
              />
              <!-- Input (with password reveal) -->
              <div v-else class="relative">
                <Input
                  :type="fieldInputType(field)"
                  :model-value="getFieldValue(field.key)"
                  :placeholder="field.placeholder"
                  class="h-9 text-sm"
                  :class="field.type === 'password' ? 'pr-9' : ''"
                  @update:model-value="setFieldValue(field.key, $event)"
                />
                <button
                  v-if="field.type === 'password'"
                  type="button"
                  class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))]"
                  :aria-label="isRevealed(field.key) ? '隐藏' : '显示'"
                  @click="toggleReveal(field.key)"
                >
                  <EyeOff v-if="isRevealed(field.key)" class="h-4 w-4" />
                  <Eye v-else class="h-4 w-4" />
                </button>
              </div>
                <p v-if="field.placeholder && field.type === 'switch'" class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ field.placeholder }}</p>
            </div>
            <div class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
              <label class="inline-flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
                <input v-model="editingChannelEnableOnSave" type="checkbox" class="rounded accent-[hsl(var(--primary))]" />
                <span>保存后自动启用「{{ editingChannelDef.title }}」推送渠道</span>
              </label>
            </div>
          </div>

          <!-- Footer -->
          <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-5 py-3.5">
            <Button
              v-if="editingChannelDef.id === 'wecom_app'"
              size="sm"
              variant="outline"
              :disabled="!canWriteTask || wecomAgentSaving || wecomAgentTesting"
              @click="handleSaveAndTestWecomUnified"
            >
              <Loader2 v-if="wecomAgentSaving || wecomAgentTesting" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Send v-else class="mr-1 h-3.5 w-3.5" />
              保存并发送测试
            </Button>
            <Button
              v-else
              size="sm"
              variant="outline"
              :disabled="!canWriteNotify || updateMutation.isPending.value || testingChannel === editingChannelDef.id || !isChannelConfigured(editingChannelDef)"
              @click="saveAndTestChannelEditor"
            >
              <Loader2 v-if="testingChannel === editingChannelDef.id" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Send v-else class="mr-1 h-3.5 w-3.5" />
              保存并发送测试
            </Button>
            <div class="flex items-center gap-2">
              <Button variant="outline" size="sm" @click="closeChannelEditor">取消</Button>
              <Button
                v-if="editingChannelDef.id === 'wecom_app'"
                size="sm"
                :disabled="!canWriteTask || wecomAgentSaving"
                @click="handleSaveWecomUnified()"
              >
                <Loader2 v-if="wecomAgentSaving" class="mr-1 h-3.5 w-3.5 animate-spin" />
                <Check v-else class="mr-1 h-3.5 w-3.5" />
                保存全部配置
              </Button>
              <Button v-else size="sm" :disabled="!canWriteNotify || updateMutation.isPending.value" @click="saveChannelEditor">
                <Loader2 v-if="updateMutation.isPending.value" class="mr-1 h-3.5 w-3.5 animate-spin" />
                <Check v-else class="mr-1 h-3.5 w-3.5" />
                保存
              </Button>
            </div>
          </div>
      </template>
    </BaseModal>

    <template v-if="props.mode !== 'channels' && activeSubTab === 'templates'">
    <!-- F-042 通知事件矩阵、模板与静默聚合 -->
    <div v-if="notifyTemplates" class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">事件通知模板与静默聚合</h3>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">按事件开关、标题/内容模板变量及夜间免打扰窗口管理通知行为</p>
        </div>
        <Button size="sm" :disabled="!canWriteNotify || savingTemplates" @click="handleSaveTemplates">
          <Loader2 v-if="savingTemplates" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Check v-else class="mr-1 h-3.5 w-3.5" />
          保存模板设置
        </Button>
      </div>

      <div class="grid gap-3 sm:grid-cols-4 text-xs">
        <label class="inline-flex items-center gap-2 cursor-pointer">
          <input v-model="notifyTemplates.quiet_hours_enabled" type="checkbox" class="rounded" />
          启用夜间免打扰窗口
        </label>
        <label class="block">
          <span class="text-[hsl(var(--muted-foreground))]">静默开始</span>
          <Input v-model="notifyTemplates.quiet_start" class="mt-1 h-8 text-xs" placeholder="23:00" />
        </label>
        <label class="block">
          <span class="text-[hsl(var(--muted-foreground))]">静默结束</span>
          <Input v-model="notifyTemplates.quiet_end" class="mt-1 h-8 text-xs" placeholder="07:00" />
        </label>
        <label class="block">
          <span class="text-[hsl(var(--muted-foreground))]">消息聚合窗口（秒，0=关闭）</span>
          <Input v-model.number="notifyTemplates.aggregate_window_s" type="number" min="0" max="3600" class="mt-1 h-8 text-xs" />
        </label>
      </div>

      <div class="space-y-2.5">
        <div
          v-for="(ev, key) in notifyTemplates.events"
          :key="key"
          class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <label class="inline-flex items-center gap-2 text-xs font-medium cursor-pointer">
              <input v-model="ev.enabled" type="checkbox" class="rounded" />
              {{ ev.label || (String(key).startsWith('playback_') ? '播放告警' : key) }}
            </label>
            <div class="flex items-center gap-2">
              <span v-if="!String(key).startsWith('playback_')" class="font-mono text-[10px] text-[hsl(var(--muted-foreground))]">{{ key }}</span>
              <Button
                size="sm"
                variant="outline"
                class="h-6 px-2 text-[11px]"
                :disabled="!canWriteNotify || testingEventKey === String(key)"
                @click="testEventTemplate(String(key))"
              >
                <Loader2 v-if="testingEventKey === String(key)" class="mr-1 h-3 w-3 animate-spin" />
                发送本事件测试
              </Button>
            </div>
          </div>
          <div class="grid gap-2 sm:grid-cols-2">
            <Input v-model="ev.title" class="h-8 text-xs" placeholder="标题模板" />
            <Input v-model="ev.body" class="h-8 text-xs" placeholder="内容模板" />
          </div>
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
            可用变量：<code>{task_name}</code> <code>{episode}</code> <code>{count}</code> <code>{applied}</code> <code>{skipped}</code> <code>{redundant}</code> <code>{status}</code> <code>{reason}</code> <code>{time}</code> <code>{account}</code>
          </div>
        </div>
      </div>
    </div>

    <!-- T9: 浏览器 Web Push 推送开关 -->
    <WebPushCard class="mt-6" />
    </template>
  </div>
</template>

<style scoped>
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.15s ease;
}
.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>
