<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  Bot,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Loader2,
  Maximize2,
  MessageSquarePlus,
  Send,
  Settings2,
  ShieldAlert,
  Sparkles,
  Trash2,
  Wrench,
  X,
  XCircle,
} from 'lucide-vue-next'
import {
  approveAgentAction,
  createAgentSession,
  deleteAgentSession,
  fetchAgentSessionDetail,
  fetchAgentSessions,
  fetchAgentSettings,
  fetchAgentTools,
  rejectAgentAction,
  sendAgentChat,
  type AgentApprovalItem,
  type AgentMessageItem,
  type AgentSessionSummary,
  type AgentSettings,
  type AgentToolItem,
} from '@/api/aiAgent'
import AgentSettingsPanel from './AgentSettingsPanel.vue'
import { Button } from '@/components/ui/button'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import { parseServerDate } from '@/lib/datetime'

const props = withDefaults(
  defineProps<{
    mode?: 'page' | 'drawer'
  }>(),
  { mode: 'page' },
)

const emit = defineEmits<{
  (e: 'close-drawer'): void
}>()

const router = useRouter()
const { toast } = useToast()
const { activeSessionId, consumePendingPrompt } = useAgentDrawer()

const settings = ref<AgentSettings | null>(null)
const tools = ref<AgentToolItem[]>([])
const sessions = ref<AgentSessionSummary[]>([])
const currentSessionId = ref<number | null>(activeSessionId.value)
const messages = ref<AgentMessageItem[]>([])
const approvals = ref<AgentApprovalItem[]>([])

const loadingSessions = ref(false)
const loadingDetail = ref(false)
const sending = ref(false)
const decidingApprovalId = ref<number | null>(null)
const inputText = ref('')
const sidePanel = ref<'none' | 'settings' | 'tools'>('none')
const expandedTools = ref<Record<number, boolean>>({})
const chatScrollRef = ref<HTMLElement | null>(null)

const QUICK_PROMPTS: Array<{ label: string; prompt: string }> = [
  { label: '全站健康与 STRM 巡检', prompt: '帮我全面检查一下当前系统状态、网盘账号、STRM 巡检、三方对账和 Emby 漂移情况，有问题请列出处理建议。' },
  { label: '预览库内重命名', prompt: '帮我预览一下「夸克」账号 /媒体库 下的库内重命名与重整计划（只做预览，先不要应用）。' },
  { label: '检查 NFO 刮削缺口', prompt: '帮我查看当前媒体库 NFO 刮削状态，看看还有多少未刮削的文件，如果缺口不多请告诉我是否建议立刻补刮。' },
  { label: '排查 24h 异常日志', prompt: '查一下最近 24 小时的失败运行日志，帮我分析报错根因并给出修复建议。' },
  { label: '查看追剧与求片', prompt: '列出当前所有追剧任务、工作流和待审核的订阅求片列表。' },
  { label: '检查跨盘搬运记录', prompt: '查看最近的跨盘搬运记录和网盘目录情况。' },
]

const pendingApprovals = computed(() => approvals.value.filter((a) => a.status === 'pending'))
const decidedApprovals = computed(() => approvals.value.filter((a) => a.status !== 'pending'))

const groupedTools = computed(() => {
  const map = new Map<string, { category: string; label: string; items: AgentToolItem[] }>()
  for (const t of tools.value) {
    if (!map.has(t.category)) {
      map.set(t.category, { category: t.category, label: t.category_label, items: [] })
    }
    map.get(t.category)!.items.push(t)
  }
  return Array.from(map.values())
})

function formatShortTime(val?: string | null) {
  const d = parseServerDate(val)
  if (!d) return ''
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
}

function riskBadgeText(risk: string) {
  if (risk === 'high') return '高危·强制确认'
  if (risk === 'medium') return '常规写入'
  return '只读'
}

function riskBadgeClass(risk: string) {
  if (risk === 'high') return 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30'
  if (risk === 'medium') return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30'
  return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
}

function toggleToolExpand(msgId: number) {
  expandedTools.value = {
    ...expandedTools.value,
    [msgId]: !expandedTools.value[msgId],
  }
}

async function scrollToBottom() {
  await nextTick()
  if (chatScrollRef.value) {
    chatScrollRef.value.scrollTop = chatScrollRef.value.scrollHeight
  }
}

async function loadBootstrap() {
  loadingSessions.value = true
  try {
    const [cfg, toolResp, sessResp] = await Promise.all([
      fetchAgentSettings(),
      fetchAgentTools(),
      fetchAgentSessions(40),
    ])
    settings.value = cfg
    tools.value = toolResp.items || []
    sessions.value = sessResp.items || []
    if (!cfg.available) {
      sidePanel.value = 'settings'
    }
    if (currentSessionId.value && sessions.value.some((s) => s.id === currentSessionId.value)) {
      await selectSession(currentSessionId.value)
    } else if (sessions.value.length > 0) {
      await selectSession(sessions.value[0].id)
    } else {
      currentSessionId.value = null
      messages.value = []
      approvals.value = []
    }
    const pending = consumePendingPrompt()
    if (pending) {
      inputText.value = pending
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '初始化 AI 智能体失败'))
  } finally {
    loadingSessions.value = false
  }
}

async function selectSession(id: number) {
  currentSessionId.value = id
  activeSessionId.value = id
  loadingDetail.value = true
  try {
    const detail = await fetchAgentSessionDetail(id)
    messages.value = detail.messages || []
    approvals.value = detail.approvals || []
    await scrollToBottom()
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载会话详情失败'))
  } finally {
    loadingDetail.value = false
  }
}

async function handleNewSession() {
  try {
    const created = await createAgentSession('新对话')
    sessions.value = [created, ...sessions.value]
    currentSessionId.value = created.id
    activeSessionId.value = created.id
    messages.value = []
    approvals.value = []
    sidePanel.value = 'none'
  } catch (err) {
    toast.error(extractErrorMessage(err, '创建会话失败'))
  }
}

async function handleDeleteSession(id: number) {
  try {
    await deleteAgentSession(id)
    sessions.value = sessions.value.filter((s) => s.id !== id)
    if (currentSessionId.value === id) {
      if (sessions.value.length > 0) {
        await selectSession(sessions.value[0].id)
      } else {
        currentSessionId.value = null
        activeSessionId.value = null
        messages.value = []
        approvals.value = []
      }
    }
    toast.success('会话已删除')
  } catch (err) {
    toast.error(extractErrorMessage(err, '删除会话失败'))
  }
}

async function handleSend(overrideText?: string) {
  const text = (overrideText ?? inputText.value).trim()
  if (!text || sending.value) return
  if (!settings.value?.available) {
    sidePanel.value = 'settings'
    toast.error('请先完成大模型 API 配置并保存')
    return
  }

  sending.value = true
  try {
    let sid = currentSessionId.value
    if (!sid) {
      const created = await createAgentSession(text.slice(0, 32))
      sessions.value = [created, ...sessions.value]
      sid = created.id
      currentSessionId.value = sid
      activeSessionId.value = sid
    }
    if (!overrideText) inputText.value = ''
    // 乐观展示用户消息
    messages.value = [
      ...messages.value,
      {
        id: -Date.now(),
        session_id: sid,
        role: 'user',
        content: text,
        tool_calls: null,
        tool_name: null,
        tool_call_id: null,
        meta: null,
        created_at: new Date().toISOString(),
      },
    ]
    await scrollToBottom()

    const resp = await sendAgentChat(sid, text)
    messages.value = resp.messages || []
    approvals.value = resp.approvals || []
    // 更新左侧会话标题与待审批计数
    const idx = sessions.value.findIndex((s) => s.id === resp.session.id)
    if (idx >= 0) sessions.value.splice(idx, 1, resp.session)
    else sessions.value = [resp.session, ...sessions.value]
    await scrollToBottom()
  } catch (err) {
    toast.error(extractErrorMessage(err, '发送消息失败'))
    if (currentSessionId.value) {
      await selectSession(currentSessionId.value)
    }
  } finally {
    sending.value = false
  }
}

async function handleApprove(ap: AgentApprovalItem) {
  if (decidingApprovalId.value !== null) return
  decidingApprovalId.value = ap.id
  try {
    const resp = await approveAgentAction(ap.id)
    messages.value = resp.messages || []
    approvals.value = resp.approvals || []
    const idx = sessions.value.findIndex((s) => s.id === resp.session.id)
    if (idx >= 0) sessions.value.splice(idx, 1, resp.session)
    toast.success(`已执行：${ap.title}`)
    await scrollToBottom()
  } catch (err) {
    toast.error(extractErrorMessage(err, '批准执行失败'))
  } finally {
    decidingApprovalId.value = null
  }
}

async function handleReject(ap: AgentApprovalItem) {
  if (decidingApprovalId.value !== null) return
  decidingApprovalId.value = ap.id
  try {
    const resp = await rejectAgentAction(ap.id, '用户手动拒绝执行')
    messages.value = resp.messages || []
    approvals.value = resp.approvals || []
    const idx = sessions.value.findIndex((s) => s.id === resp.session.id)
    if (idx >= 0) sessions.value.splice(idx, 1, resp.session)
    toast.success(`已取消：${ap.title}`)
    await scrollToBottom()
  } catch (err) {
    toast.error(extractErrorMessage(err, '拒绝操作失败'))
  } finally {
    decidingApprovalId.value = null
  }
}

function handleSettingsSaved(cfg: AgentSettings) {
  settings.value = cfg
  if (cfg.available) {
    sidePanel.value = 'none'
  }
}

function openFullPage() {
  emit('close-drawer')
  router.push('/agent')
}

watch(
  () => activeSessionId.value,
  (val) => {
    if (val && val !== currentSessionId.value && sessions.value.some((s) => s.id === val)) {
      void selectSession(val)
    }
  },
)

onMounted(() => void loadBootstrap())
</script>

<template>
  <div
    class="flex min-h-0 flex-1 overflow-hidden"
    :class="props.mode === 'page' ? 'h-[calc(100vh-118px)] rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.75)] shadow-xl backdrop-blur-xl' : 'h-full flex-col'"
  >
    <!-- 左侧会话列表（仅独立页面桌面端显示） -->
    <aside
      v-if="props.mode === 'page'"
      class="hidden w-64 shrink-0 flex-col border-r border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] lg:flex"
    >
      <div class="flex items-center justify-between border-b border-[hsl(var(--border)/0.7)] px-3.5 py-3">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <Sparkles :size="16" class="text-[var(--apple-gold)]" />
          <span>会话列表</span>
        </div>
        <Button size="sm" variant="outline" class="h-8 px-2.5 text-xs" @click="handleNewSession">
          <MessageSquarePlus :size="14" class="mr-1" />
          新对话
        </Button>
      </div>
      <div class="flex-1 space-y-1 overflow-y-auto p-2">
        <div v-if="loadingSessions" class="flex items-center justify-center py-6 text-xs text-[hsl(var(--muted-foreground))]">
          <Loader2 :size="14" class="mr-1.5 animate-spin" />
          加载中...
        </div>
        <div v-else-if="sessions.length === 0" class="px-3 py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
          暂无会话，点击上方「新对话」或直接发消息开始。
        </div>
        <div
          v-for="s in sessions"
          :key="s.id"
          class="group flex items-center gap-2 rounded-xl px-3 py-2.5 text-xs transition cursor-pointer"
          :class="
            currentSessionId === s.id
              ? 'bg-[var(--apple-gold-soft)] font-semibold text-[var(--apple-gold)]'
              : 'text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent)/0.65)]'
          "
          @click="selectSession(s.id)"
        >
          <Bot :size="14" class="shrink-0 opacity-75" />
          <span class="min-w-0 flex-1 truncate">{{ s.title }}</span>
          <span
            v-if="s.pending_approvals > 0"
            class="rounded-full bg-amber-500 px-1.5 py-0.5 text-[10px] font-bold text-white"
            title="有待确认操作"
          >
            {{ s.pending_approvals }}
          </span>
          <button
            type="button"
            class="rounded-md p-1 opacity-0 transition hover:bg-rose-500/15 hover:text-rose-500 group-hover:opacity-100"
            title="删除会话"
            @click.stop="handleDeleteSession(s.id)"
          >
            <Trash2 :size="12" />
          </button>
        </div>
      </div>
    </aside>

    <!-- 主对话区 -->
    <div class="flex min-w-0 flex-1 flex-col overflow-hidden">
      <!-- 顶部工具条 -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.7)] px-4 py-2.5">
        <div class="flex min-w-0 items-center gap-2">
          <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[var(--apple-gold-soft)] text-[var(--apple-gold)]">
            <Bot :size="17" />
          </span>
          <div class="min-w-0">
            <div class="flex items-center gap-2 text-sm font-semibold text-[hsl(var(--foreground))]">
              <span class="truncate">AI 智能体助手</span>
              <span
                class="rounded-full border px-2 py-0.5 text-[10px] font-medium"
                :class="
                  settings?.available
                    ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                    : 'border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                "
              >
                {{ settings?.available ? settings.effective_model : '待配置 API' }}
              </span>
            </div>
            <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">
              {{
                settings?.auto_execute_medium
                  ? '安全策略：只读与常规写入自动执行 · 高危删除强制审批'
                  : '安全策略：只读自动 · 写入与高危操作均需人工确认'
              }}
            </div>
          </div>
        </div>

        <div class="flex items-center gap-1.5">
          <!-- 抽屉模式或窄屏下的会话新建 -->
          <Button
            size="sm"
            variant="ghost"
            class="h-8 px-2 text-xs"
            :class="props.mode === 'page' ? 'lg:hidden' : ''"
            title="新建对话"
            @click="handleNewSession"
          >
            <MessageSquarePlus :size="14" />
          </Button>
          <Button
            size="sm"
            :variant="sidePanel === 'tools' ? 'default' : 'outline'"
            class="h-8 px-2.5 text-xs"
            @click="sidePanel = sidePanel === 'tools' ? 'none' : 'tools'"
          >
            <Wrench :size="13" class="mr-1" />
            能力 ({{ tools.length }})
          </Button>
          <Button
            size="sm"
            :variant="sidePanel === 'settings' ? 'default' : 'outline'"
            class="h-8 px-2.5 text-xs"
            @click="sidePanel = sidePanel === 'settings' ? 'none' : 'settings'"
          >
            <Settings2 :size="13" class="mr-1" />
            API 设置
          </Button>
          <Button
            v-if="props.mode === 'drawer'"
            size="sm"
            variant="ghost"
            class="h-8 px-2 text-xs"
            title="在全屏页面打开"
            @click="openFullPage"
          >
            <Maximize2 :size="14" />
          </Button>
          <Button
            v-if="props.mode === 'drawer'"
            size="sm"
            variant="ghost"
            class="h-8 px-2 text-xs"
            title="关闭"
            @click="emit('close-drawer')"
          >
            <X :size="15" />
          </Button>
        </div>
      </div>

      <!-- 切换面板：API 设置 -->
      <div v-if="sidePanel === 'settings'" class="flex-1 overflow-y-auto p-4">
        <div class="mx-auto max-w-2xl">
          <div class="mb-3 flex items-center justify-between">
            <h3 class="text-sm font-semibold">AI 智能体 API 与安全分级配置</h3>
            <Button size="sm" variant="ghost" @click="sidePanel = 'none'">返回对话</Button>
          </div>
          <AgentSettingsPanel @saved="handleSettingsSaved" />
        </div>
      </div>

      <!-- 切换面板：24 项能力清单 -->
      <div v-else-if="sidePanel === 'tools'" class="flex-1 overflow-y-auto p-4">
        <div class="mx-auto max-w-3xl space-y-4">
          <div class="flex items-center justify-between">
            <div>
              <h3 class="text-sm font-semibold">已挂载项目工具能力（{{ tools.length }} 项）</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">对话中直接用自然语言描述需求，智能体会自动组合调用以下真实系统能力。</p>
            </div>
            <Button size="sm" variant="ghost" @click="sidePanel = 'none'">返回对话</Button>
          </div>
          <div v-for="group in groupedTools" :key="group.category" class="space-y-2">
            <div class="text-xs font-semibold text-[var(--apple-gold)]">{{ group.label }}</div>
            <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div
                v-for="tool in group.items"
                :key="tool.name"
                class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.65)] p-3"
              >
                <div class="flex items-center justify-between gap-2">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ tool.label }}</span>
                  <span class="rounded-full border px-1.5 py-0.5 text-[10px]" :class="riskBadgeClass(tool.default_risk)">
                    {{ riskBadgeText(tool.default_risk) }}
                  </span>
                </div>
                <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ tool.description }}</p>
                <div class="mt-1.5 font-mono text-[10px] text-[hsl(var(--muted-foreground)/0.75)]">{{ tool.name }}</div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 对话内容流 -->
      <template v-else>
        <div ref="chatScrollRef" class="flex-1 space-y-3 overflow-y-auto px-4 py-4">
          <!-- 未配置引导横幅 -->
          <div
            v-if="settings && !settings.available"
            class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-3 text-xs text-amber-800 dark:text-amber-200"
          >
            <div>
              <strong>尚未接入可用大模型 API</strong>：点击右侧「API 设置」填写任意 OpenAI 兼容接口（DeepSeek / OpenAI / 阿里云百炼 / 硅基流动 / 本地 Ollama 等），或复用「设置 → AI 识别配置」。
            </div>
            <Button size="sm" @click="sidePanel = 'settings'">去配置 API</Button>
          </div>

          <div v-if="loadingDetail" class="flex items-center justify-center py-8 text-xs text-[hsl(var(--muted-foreground))]">
            <Loader2 :size="15" class="mr-2 animate-spin" />
            正在加载对话记录...
          </div>

          <!-- 空会话欢迎页 + 快捷指令胶囊 -->
          <div v-else-if="messages.length === 0" class="mx-auto flex max-w-xl flex-col items-center py-6 text-center">
            <div class="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl bg-[var(--apple-gold-soft)] text-[var(--apple-gold)]">
              <Sparkles :size="24" />
            </div>
            <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">你好，我是 cloudautostrm 智能体助手</h3>
            <p class="mt-1.5 max-w-md text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              直接告诉我你想做什么：比如媒体库刮削 NFO、预览并执行重命名、巡检 STRM 与 Emby、跨盘搬运到天翼、排查运行日志或管理追剧任务。高危操作会先弹出卡片由你批准。
            </p>
            <div class="mt-5 flex flex-wrap justify-center gap-2">
              <button
                v-for="item in QUICK_PROMPTS"
                :key="item.label"
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.8)] px-3 py-1.5 text-xs text-[hsl(var(--foreground))] transition hover:border-[var(--apple-gold)] hover:bg-[var(--apple-gold-soft)] hover:text-[var(--apple-gold)] cursor-pointer"
                @click="handleSend(item.prompt)"
              >
                {{ item.label }}
              </button>
            </div>
          </div>

          <!-- 消息气泡流 -->
          <template v-else>
            <div v-for="msg in messages" :key="msg.id">
              <!-- 用户消息 -->
              <div v-if="msg.role === 'user'" class="flex justify-end">
                <div class="max-w-[85%] rounded-2xl rounded-tr-sm bg-[hsl(var(--primary))] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--primary-foreground))] shadow-sm whitespace-pre-wrap break-words">
                  {{ msg.content }}
                </div>
              </div>

              <!-- 工具执行卡片（默认折叠） -->
              <div v-else-if="msg.role === 'tool'" class="my-1.5 max-w-[92%]">
                <div class="overflow-hidden rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.35)] text-xs">
                  <button
                    type="button"
                    class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left transition hover:bg-[hsl(var(--accent)/0.5)] cursor-pointer"
                    @click="toggleToolExpand(msg.id)"
                  >
                    <div class="flex min-w-0 items-center gap-2">
                      <ChevronDown v-if="expandedTools[msg.id]" :size="13" class="shrink-0" />
                      <ChevronRight v-else :size="13" class="shrink-0" />
                      <Wrench :size="13" class="shrink-0 text-[var(--apple-gold)]" />
                      <span class="truncate font-mono font-medium">{{ msg.tool_name || 'tool' }}</span>
                      <CheckCircle2 v-if="msg.meta?.ok !== false" :size="13" class="shrink-0 text-emerald-500" />
                      <XCircle v-else :size="13" class="shrink-0 text-rose-500" />
                    </div>
                    <span v-if="msg.meta?.latency_ms" class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">
                      {{ msg.meta.latency_ms }} ms
                    </span>
                  </button>
                  <pre
                    v-if="expandedTools[msg.id]"
                    class="max-h-60 overflow-auto border-t border-[hsl(var(--border)/0.6)] bg-[hsl(var(--background)/0.75)] p-3 font-mono text-[11px] leading-relaxed text-[hsl(var(--foreground))] whitespace-pre-wrap break-all"
                  >{{ msg.content }}</pre>
                </div>
              </div>

              <!-- 助手消息 -->
              <div v-else class="flex justify-start">
                <div class="max-w-[90%] space-y-1.5 rounded-2xl rounded-tl-sm border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.85)] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--foreground))] shadow-xs">
                  <div v-if="msg.content" class="whitespace-pre-wrap break-words">{{ msg.content }}</div>
                  <div v-if="msg.tool_calls && msg.tool_calls.length" class="flex flex-wrap gap-1.5 pt-0.5">
                    <span
                      v-for="tc in msg.tool_calls"
                      :key="tc.id"
                      class="inline-flex items-center gap-1 rounded-md bg-[var(--apple-gold-soft)] px-2 py-0.5 font-mono text-[10px] text-[var(--apple-gold)]"
                    >
                      <Wrench :size="10" />
                      调用 {{ tc.function.name }}
                    </span>
                  </div>
                  <div v-if="msg.meta?.model || msg.created_at" class="flex items-center gap-2 pt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                    <span v-if="msg.meta?.model">{{ msg.meta.model }}</span>
                    <span v-if="msg.meta?.latency_ms">{{ msg.meta.latency_ms }} ms</span>
                    <span v-if="msg.created_at">{{ formatShortTime(msg.created_at) }}</span>
                  </div>
                </div>
              </div>
            </div>

            <!-- 已处理审批历史简要条 -->
            <div v-if="decidedApprovals.length > 0" class="space-y-1.5 pt-1">
              <div
                v-for="ap in decidedApprovals"
                :key="ap.id"
                class="flex items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.6)] bg-[hsl(var(--muted)/0.25)] px-3 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
              >
                <span class="truncate">{{ ap.title }}</span>
                <span
                  class="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="
                    ap.status === 'executed'
                      ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-300'
                      : ap.status === 'rejected'
                        ? 'bg-neutral-500/15 text-neutral-500'
                        : 'bg-rose-500/15 text-rose-600 dark:text-rose-300'
                  "
                >
                  {{ ap.status === 'executed' ? '已批准执行' : ap.status === 'rejected' ? '已拒绝' : ap.status }}
                </span>
              </div>
            </div>

            <!-- 思考中提示 -->
            <div v-if="sending" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 :size="14" class="animate-spin text-[var(--apple-gold)]" />
              <span>智能体正在思考并调度项目工具...</span>
            </div>
          </template>
        </div>

        <!-- 待确认操作卡片（置底醒目固定） -->
        <div
          v-if="pendingApprovals.length > 0"
          class="space-y-2 border-t border-amber-500/35 bg-amber-500/8 px-4 py-3"
        >
          <div
            v-for="ap in pendingApprovals"
            :key="ap.id"
            class="rounded-xl border p-3 shadow-xs"
            :class="
              ap.risk_level === 'high'
                ? 'border-rose-500/45 bg-rose-500/10'
                : 'border-amber-500/45 bg-[hsl(var(--card)/0.95)]'
            "
          >
            <div class="flex flex-wrap items-start justify-between gap-2">
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
                  <ShieldAlert :size="15" :class="ap.risk_level === 'high' ? 'text-rose-500' : 'text-amber-500'" />
                  <span>{{ ap.title }}</span>
                  <span class="rounded-full border px-1.5 py-0.5 text-[10px]" :class="riskBadgeClass(ap.risk_level)">
                    {{ ap.risk_level === 'high' ? '高危操作' : '中危写入' }}
                  </span>
                </div>
                <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">{{ ap.summary }}</p>
                <div class="mt-1.5 rounded-lg bg-[hsl(var(--muted)/0.5)] px-2 py-1 font-mono text-[10px] text-[hsl(var(--muted-foreground))] break-all">
                  {{ ap.tool_name }}({{ JSON.stringify(ap.arguments) }})
                </div>
              </div>
              <div class="flex shrink-0 items-center gap-1.5">
                <Button
                  size="sm"
                  variant="outline"
                  class="h-8 text-xs"
                  :disabled="decidingApprovalId !== null"
                  @click="handleReject(ap)"
                >
                  <X :size="13" class="mr-1" />
                  拒绝
                </Button>
                <Button
                  size="sm"
                  class="h-8 text-xs"
                  :class="ap.risk_level === 'high' ? 'bg-rose-600 text-white hover:bg-rose-700' : ''"
                  :disabled="decidingApprovalId !== null"
                  @click="handleApprove(ap)"
                >
                  <Loader2 v-if="decidingApprovalId === ap.id" :size="13" class="mr-1 animate-spin" />
                  <Check v-else :size="13" class="mr-1" />
                  批准执行
                </Button>
              </div>
            </div>
          </div>
        </div>

        <!-- 底部输入框 -->
        <div class="border-t border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card)/0.65)] p-3">
          <div class="flex items-end gap-2">
            <textarea
              v-model="inputText"
              rows="2"
              :disabled="sending || pendingApprovals.length > 0"
              :placeholder="
                pendingApprovals.length > 0
                  ? '请先处理上方待确认操作卡片后再继续提问...'
                  : '输入指令，如：帮我刮削韩剧目录的 NFO / 预览夸克媒体库重命名（Enter 发送，Shift+Enter 换行）'
              "
              class="min-h-[44px] max-h-32 flex-1 resize-none rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.7)] focus:border-[var(--apple-gold)] focus:outline-none disabled:opacity-60"
              @keydown.enter.exact.prevent="handleSend()"
            />
            <Button
              class="h-11 shrink-0 rounded-xl px-4"
              :disabled="sending || !inputText.trim() || pendingApprovals.length > 0"
              @click="handleSend()"
            >
              <Loader2 v-if="sending" :size="15" class="animate-spin" />
              <Send v-else :size="15" />
            </Button>
          </div>
        </div>
      </template>
    </div>
  </div>
</template>
