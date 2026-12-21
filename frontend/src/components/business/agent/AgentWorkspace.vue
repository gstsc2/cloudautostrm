<script setup lang="ts">
import { renderAgentMarkdown } from './agentMarkdown'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  Bot,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ChevronsDown,
  ChevronsUp,
  GripHorizontal,
  ImagePlus,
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
  fetchAgentUploadBlob,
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
const tools = ref<AgentToolItem[] | null>(null)
const toolCount = computed(() => tools.value?.length ?? 35)
const sessions = ref<AgentSessionSummary[]>([])
const currentSessionId = ref<number | null>(props.mode === 'drawer' ? activeSessionId.value : null)
const messages = ref<AgentMessageItem[]>([])
const approvals = ref<AgentApprovalItem[]>([])

const loadingSessions = ref(false)
const loadingDetail = ref(false)
const sending = ref(false)
const decidingApprovalId = ref<number | null>(null)
const inputText = ref('')
const sidePanel = ref<'none' | 'settings' | 'tools'>('none')
const settingsOpened = ref(false)

// v2.41.3: 多模态图片上传 / 粘贴 / 拖拽 + 灯箱预览（最多 3 张，客户端适度压缩）
const MAX_PENDING_IMAGES = 3
const pendingImages = ref<Array<{ id: string; dataUrl: string; name: string }>>([])
const imageFileInputRef = ref<HTMLInputElement | null>(null)
const isDragOver = ref(false)
const lightboxImage = ref<string | null>(null)

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result || ''))
    reader.onerror = () => reject(new Error('读取图片失败'))
    reader.readAsDataURL(file)
  })
}

async function compressImageFile(file: File): Promise<string> {
  const allowedTypes = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif'])
  const mime = (file.type || '').toLowerCase()
  if (!allowedTypes.has(mime)) {
    throw new Error('仅支持 PNG / JPG / WEBP / GIF 图片')
  }
  const rawUrl = await readFileAsDataUrl(file)
  // GIF 保留原图避免丢帧；小于 450KB 的原图直接保留清晰度
  if (mime === 'image/gif' || file.size <= 450 * 1024) {
    if (file.size > 3.8 * 1024 * 1024) {
      throw new Error('单张图片不能超过 4 MB')
    }
    return rawUrl
  }
  return await new Promise<string>((resolve) => {
    const img = new Image()
    img.onload = () => {
      try {
        const maxSide = 1600
        let w = img.naturalWidth || img.width
        let h = img.naturalHeight || img.height
        if (w > maxSide || h > maxSide) {
          if (w >= h) {
            h = Math.max(1, Math.round((h * maxSide) / w))
            w = maxSide
          } else {
            w = Math.max(1, Math.round((w * maxSide) / h))
            h = maxSide
          }
        }
        const canvas = document.createElement('canvas')
        canvas.width = w
        canvas.height = h
        const ctx = canvas.getContext('2d')
        if (!ctx) {
          resolve(rawUrl)
          return
        }
        ctx.drawImage(img, 0, 0, w, h)
        const outMime = mime === 'image/png' ? 'image/jpeg' : mime
        const compressed = canvas.toDataURL(outMime, 0.82)
        resolve(compressed.length < rawUrl.length ? compressed : rawUrl)
      } catch {
        resolve(rawUrl)
      }
    }
    img.onerror = () => resolve(rawUrl)
    img.src = rawUrl
  })
}

async function addImageFiles(files: FileList | File[] | null | undefined) {
  if (!files || !files.length) return
  const list = Array.from(files).filter((f) => f.type.startsWith('image/'))
  if (!list.length) {
    toast.info('请选择 PNG / JPG / WEBP / GIF 图片文件')
    return
  }
  const remaining = MAX_PENDING_IMAGES - pendingImages.value.length
  if (remaining <= 0) {
    toast.info(`单条消息最多附带 ${MAX_PENDING_IMAGES} 张图片`)
    return
  }
  const picked = list.slice(0, remaining)
  if (list.length > remaining) {
    toast.info(`超出上限，已自动截取前 ${remaining} 张图片`)
  }
  for (const file of picked) {
    try {
      const dataUrl = await compressImageFile(file)
      pendingImages.value = [
        ...pendingImages.value,
        {
          id: `img_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
          dataUrl,
          name: file.name || '截图.png',
        },
      ]
    } catch (err: any) {
      toast.error(err?.message || '处理图片失败')
    }
  }
}

function triggerImagePicker() {
  imageFileInputRef.value?.click()
}

function onImageFileChange(ev: Event) {
  const input = ev.target as HTMLInputElement | null
  if (input?.files?.length) {
    void addImageFiles(input.files)
  }
  if (input) input.value = ''
}

function removePendingImage(id: string) {
  pendingImages.value = pendingImages.value.filter((it) => it.id !== id)
}

function onTextareaPaste(ev: ClipboardEvent) {
  const items = ev.clipboardData?.items
  if (!items || !items.length) return
  const imageFiles: File[] = []
  for (let i = 0; i < items.length; i++) {
    const it = items[i]
    if (it.kind === 'file' && it.type.startsWith('image/')) {
      const f = it.getAsFile()
      if (f) imageFiles.push(f)
    }
  }
  if (imageFiles.length > 0) {
    ev.preventDefault()
    void addImageFiles(imageFiles)
  }
}

function onChatDrop(ev: DragEvent) {
  isDragOver.value = false
  const files = ev.dataTransfer?.files
  if (files && files.length > 0) {
    void addImageFiles(files)
  }
}

const uploadBlobUrls = ref<Record<string, string>>({})
const uploadBlobLoading = new Set<string>()
const uploadBlobFailed = new Set<string>()

function ensureUploadBlobUrl(sessionId: number, filename: string): string | null {
  const key = `${sessionId}/${filename}`
  const cached = uploadBlobUrls.value[key]
  if (cached) return cached
  if (uploadBlobFailed.has(key)) return null
  if (!uploadBlobLoading.has(key)) {
    uploadBlobLoading.add(key)
    void fetchAgentUploadBlob(sessionId, filename)
      .then((blob) => {
        uploadBlobUrls.value = {
          ...uploadBlobUrls.value,
          [key]: URL.createObjectURL(blob),
        }
      })
      .catch(() => {
        // 附件已过期或被清理时记录失败缓存，避免重渲染反复请求 404
        uploadBlobFailed.add(key)
      })
      .finally(() => {
        uploadBlobLoading.delete(key)
      })
  }
  return null
}

function messageImages(msg: AgentMessageItem): string[] {
  const out: string[] = []
  const legacy = (msg.meta as any)?.images
  if (Array.isArray(legacy)) {
    for (const x of legacy) {
      if (typeof x === 'string' && x.startsWith('data:image/')) {
        out.push(x)
      }
    }
  }
  const refs = (msg.meta as any)?.image_refs
  if (Array.isArray(refs) && msg.session_id) {
    for (const refItem of refs) {
      const fname = typeof refItem?.file === 'string' ? refItem.file : ''
      if (!fname) continue
      const url = ensureUploadBlobUrl(msg.session_id, fname)
      if (url) out.push(url)
    }
  }
  return out
}
const expandedTools = ref<Record<number, boolean>>({})
const chatScrollRef = ref<HTMLElement | null>(null)
const scrubTrackRef = ref<HTMLElement | null>(null)

// ===== 聊天滚动位置持久化（按 sessionId 记忆，退出重进 / 切面板均精准恢复） =====
const SCROLL_POS_STORAGE_KEY = 'cloudautostrm_agent_scroll_positions'
interface SavedScrollPos {
  top: number
  atBottom: boolean
  updatedAt: number
}

function readAllScrollPositions(): Record<string, SavedScrollPos> {
  try {
    const raw = localStorage.getItem(SCROLL_POS_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function getSavedScrollPosition(sessionId: number | null): SavedScrollPos | null {
  if (!sessionId) return null
  const all = readAllScrollPositions()
  return all[String(sessionId)] || null
}

function saveScrollPosition(sessionId: number | null, el?: HTMLElement | null) {
  if (!sessionId) return
  const target = el ?? chatScrollRef.value
  if (!target) return
  const maxScroll = Math.max(0, target.scrollHeight - target.clientHeight)
  const top = Math.max(0, Math.round(target.scrollTop))
  const atBottom = maxScroll <= 24 || (maxScroll - top) <= 36
  try {
    const all = readAllScrollPositions()
    all[String(sessionId)] = { top, atBottom, updatedAt: Date.now() }
    const keys = Object.keys(all)
    if (keys.length > 40) {
      keys
        .sort((a, b) => (all[a]?.updatedAt || 0) - (all[b]?.updatedAt || 0))
        .slice(0, keys.length - 40)
        .forEach((k) => { delete all[k] })
    }
    localStorage.setItem(SCROLL_POS_STORAGE_KEY, JSON.stringify(all))
  } catch {
    // 忽略存储配额限制
  }
}

// ===== 右侧可上下拖动快速定位导航条 =====
const scrollRatio = ref(1) // 0..1
const canScroll = ref(false)
const isScrubbing = ref(false)
const isHoveringScrub = ref(false)
const hoverRatio = ref<number | null>(null)
const scrubPreview = ref<{ index: number; total: number; role: string; snippet: string; percent: number } | null>(null)
const turnMarkers = ref<Array<{ id: number; ratio: number; label: string; turnIndex: number }>>([])
let scrollRafId: number | null = null

function messageSnippet(msg: AgentMessageItem): string {
  const roleLabel = msg.role === 'user' ? '我' : msg.role === 'tool' ? toolLabel(msg.tool_name) : 'AI'
  const raw = String(msg.content || '').replace(/\s+/g, ' ').trim()
  const preview = raw ? (raw.length > 34 ? `${raw.slice(0, 34)}…` : raw) : (msg.tool_calls?.length ? `调用 ${msg.tool_calls.map(t => toolLabel(t.function.name)).join('、')}` : '空消息')
  return `${roleLabel}：${preview}`
}

function refreshScrubMetrics() {
  const el = chatScrollRef.value
  if (!el) {
    canScroll.value = false
    turnMarkers.value = []
    return
  }
  const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight)
  canScroll.value = maxScroll > 40
  scrollRatio.value = maxScroll > 0 ? Math.min(1, Math.max(0, el.scrollTop / maxScroll)) : 1

  // 计算每条用户提问在滚动高度中的相对比例，用于在轨道上标出定位点
  const nodes = el.querySelectorAll<HTMLElement>('[data-agent-msg-role="user"]')
  const markers: Array<{ id: number; ratio: number; label: string; turnIndex: number }> = []
  const denom = Math.max(1, el.scrollHeight - el.clientHeight)
  nodes.forEach((node, idx) => {
    const id = Number(node.dataset.agentMsgId || 0)
    const ratio = Math.min(1, Math.max(0, (node.offsetTop - 16) / denom))
    const msg = messages.value.find((m) => m.id === id)
    const raw = String(msg?.content || '').replace(/\s+/g, ' ').trim()
    markers.push({
      id,
      ratio,
      turnIndex: idx + 1,
      label: raw ? (raw.length > 26 ? `${raw.slice(0, 26)}…` : raw) : `第 ${idx + 1} 轮提问`,
    })
  })
  turnMarkers.value = markers
}

function updateScrubPreviewForRatio(ratio: number) {
  const el = chatScrollRef.value
  const total = messages.value.length
  if (!el || total === 0) {
    scrubPreview.value = null
    return
  }
  const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight)
  const targetY = ratio * maxScroll + el.clientHeight * 0.25
  const nodes = el.querySelectorAll<HTMLElement>('[data-agent-msg-index]')
  let matchedIdx = Math.min(total - 1, Math.max(0, Math.round(ratio * (total - 1))))
  for (let i = 0; i < nodes.length; i++) {
    const node = nodes[i]
    if (node.offsetTop + node.offsetHeight >= targetY) {
      matchedIdx = Number(node.dataset.agentMsgIndex ?? i)
      break
    }
  }
  const msg = messages.value[matchedIdx]
  if (!msg) return
  scrubPreview.value = {
    index: matchedIdx + 1,
    total,
    role: msg.role,
    snippet: messageSnippet(msg),
    percent: Math.round(ratio * 100),
  }
}

function handleChatScroll() {
  if (scrollRafId !== null) return
  scrollRafId = window.requestAnimationFrame(() => {
    scrollRafId = null
    refreshScrubMetrics()
    if (!loadingDetail.value && sidePanel.value === 'none') {
      saveScrollPosition(currentSessionId.value)
    }
  })
}

function ratioFromPointerEvent(e: PointerEvent | MouseEvent): number {
  const track = scrubTrackRef.value
  if (!track) return scrollRatio.value
  const rect = track.getBoundingClientRect()
  if (rect.height <= 0) return scrollRatio.value
  return Math.min(1, Math.max(0, (e.clientY - rect.top) / rect.height))
}

function scrubToRatio(ratio: number) {
  const el = chatScrollRef.value
  if (!el) return
  const clamped = Math.min(1, Math.max(0, ratio))
  const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight)
  el.scrollTop = clamped * maxScroll
  scrollRatio.value = clamped
  updateScrubPreviewForRatio(clamped)
  saveScrollPosition(currentSessionId.value, el)
}

function onScrubPointerDown(e: PointerEvent) {
  const track = scrubTrackRef.value
  if (!track || !canScroll.value) return
  e.preventDefault()
  isScrubbing.value = true
  try {
    track.setPointerCapture(e.pointerId)
  } catch {
    // 某些环境不支持 pointer capture
  }
  const r = ratioFromPointerEvent(e)
  scrubToRatio(r)
}

function onScrubPointerMove(e: PointerEvent) {
  const r = ratioFromPointerEvent(e)
  if (isScrubbing.value) {
    e.preventDefault()
    scrubToRatio(r)
  } else if (isHoveringScrub.value && canScroll.value) {
    hoverRatio.value = r
    updateScrubPreviewForRatio(r)
  }
}

function onScrubPointerUp(e: PointerEvent) {
  if (!isScrubbing.value) return
  isScrubbing.value = false
  try {
    scrubTrackRef.value?.releasePointerCapture(e.pointerId)
  } catch {
    // 忽略
  }
  if (!isHoveringScrub.value) {
    scrubPreview.value = null
  }
}

function onScrubMouseLeave() {
  isHoveringScrub.value = false
  hoverRatio.value = null
  if (!isScrubbing.value) {
    scrubPreview.value = null
  }
}

function jumpToMessageId(msgId: number) {
  const el = chatScrollRef.value
  if (!el) return
  const node = el.querySelector<HTMLElement>(`[data-agent-msg-id="${msgId}"]`)
  if (!node) return
  el.scrollTo({ top: Math.max(0, node.offsetTop - 12), behavior: 'smooth' })
}

function jumpToTop() {
  const el = chatScrollRef.value
  if (!el) return
  el.scrollTo({ top: 0, behavior: 'smooth' })
}

function jumpToBottomSmooth() {
  const el = chatScrollRef.value
  if (!el) return
  el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
}

const QUICK_PROMPTS: Array<{ label: string; prompt: string }> = [
  { label: '全站健康与 STRM 巡检', prompt: '帮我全面检查一下当前系统状态、网盘账号、STRM 巡检、三方对账和 Emby 漂移情况，有问题请列出处理建议。' },
  { label: '预览库内重命名', prompt: '帮我预览一下「夸克」账号 /媒体库 下的库内重命名与重整计划（只做预览，先不要应用）。' },
  { label: '检查 NFO 刮削缺口', prompt: '帮我查看当前媒体库 NFO 刮削状态，看看还有多少未刮削的文件，如果缺口不多请告诉我是否建议立刻补刮。' },
  { label: '排查 24h 异常日志', prompt: '查一下最近 24 小时的失败运行日志，帮我分析报错根因并给出修复建议。' },
  { label: '查看追剧与求片', prompt: '列出当前所有追剧任务、监控整理和待审核的订阅求片列表。' },
  { label: '检查跨盘搬运记录', prompt: '查看最近的跨盘搬运记录和网盘目录情况。' },
]

const pendingApprovals = computed(() => approvals.value.filter((a) => a.status === 'pending'))
const decidedApprovals = computed(() => approvals.value.filter((a) => a.status !== 'pending'))

const groupedTools = computed(() => {
  const map = new Map<string, { category: string; label: string; items: AgentToolItem[] }>()
  for (const t of tools.value ?? []) {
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
    refreshScrubMetrics()
    saveScrollPosition(currentSessionId.value)
  }
}

async function restoreSessionScroll(sessionId: number | null) {
  await nextTick()
  const apply = () => {
    const el = chatScrollRef.value
    if (!el) return
    const saved = getSavedScrollPosition(sessionId)
    if (saved && !saved.atBottom) {
      const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight)
      el.scrollTop = Math.min(saved.top, maxScroll)
    } else {
      el.scrollTop = el.scrollHeight
    }
    refreshScrubMetrics()
  }
  apply()
  // 二次 RAF 校正确保长代码块/折叠卡片完成排版后依然精准停在原位
  window.requestAnimationFrame(() => apply())
}

const toolLabels = new Map([
  ['get_system_overview', '查看系统概览'],
  ['run_system_selfcheck', '执行系统自检'],
  ['check_strm_and_emby_health', '检查 STRM 与媒体库健康'],
  ['query_operation_logs', '查询运行日志'],
  ['scrape_strm_nfo', '刮削 NFO 元数据'],
  ['list_migrate_jobs', '查看迁移任务'],
  ['list_drive_accounts', '查看网盘账号'],
  ['list_tasks', '查看任务'],
  ['run_task', '运行任务'],
  ['search_resources', '搜索资源'],
])

function toolLabel(name?: string | null) {
  const known = toolLabels.get(name || '')
  if (known) return known
  const label = tools.value?.find(tool => tool.name === name)?.label
  return label && /\p{Script=Han}/u.test(label) ? label : '助手操作'
}

function sessionTime(session: AgentSessionSummary) {
  return parseServerDate(session.updated_at)?.getTime() ?? parseServerDate(session.created_at)?.getTime() ?? 0
}

function putSessionFirst(session: AgentSessionSummary) {
  sessions.value = [session, ...sessions.value.filter(item => item.id !== session.id)]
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
    tools.value = toolResp.items ?? null
    sessions.value = [...(sessResp.items || [])].sort((a, b) => sessionTime(b) - sessionTime(a) || b.id - a.id)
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

async function selectSession(id: number, opts: { forceBottom?: boolean } = {}) {
  if (currentSessionId.value && currentSessionId.value !== id) {
    saveScrollPosition(currentSessionId.value)
  }
  currentSessionId.value = id
  activeSessionId.value = id
  loadingDetail.value = true
  try {
    const detail = await fetchAgentSessionDetail(id)
    messages.value = detail.messages || []
    approvals.value = detail.approvals || []
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载会话详情失败'))
  } finally {
    loadingDetail.value = false
  }
  if (opts.forceBottom) {
    await scrollToBottom()
  } else {
    await restoreSessionScroll(id)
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
  const attached = overrideText ? [] : pendingImages.value.map((it) => it.dataUrl)
  if ((!text && attached.length === 0) || sending.value) return
  if (!settings.value?.available) {
    sidePanel.value = 'settings'
    toast.error('请先完成大模型 API 配置并保存')
    return
  }

  const displayText = text || '请帮我分析这张图片。'
  sending.value = true
  try {
    let sid = currentSessionId.value
    if (!sid) {
      const created = await createAgentSession(displayText.slice(0, 32))
      sessions.value = [created, ...sessions.value]
      sid = created.id
      currentSessionId.value = sid
      activeSessionId.value = sid
    }
    if (!overrideText) {
      inputText.value = ''
      pendingImages.value = []
    }
    // 乐观展示用户消息（含图片缩略图）
    messages.value = [
      ...messages.value,
      {
        id: -Date.now(),
        session_id: sid,
        role: 'user',
        content: displayText,
        tool_calls: null,
        tool_name: null,
        tool_call_id: null,
        meta: attached.length > 0 ? { images: attached, image_count: attached.length } : null,
        created_at: new Date().toISOString(),
      },
    ]
    await scrollToBottom()

    const resp = await sendAgentChat(sid, text, attached)
    messages.value = resp.messages || []
    approvals.value = resp.approvals || []
    // 更新左侧会话标题与待审批计数
    putSessionFirst(resp.session)
    await scrollToBottom()
  } catch (err) {
    const isNetworkDrop = !(err as { response?: unknown })?.response
    if (isNetworkDrop) {
      // http.ts 拦截器已弹出带排障摘要的网络异常提示，不再重复弹第二个红框；
      // iOS Safari 切屏/锁屏常会中断长 POST，后台往往已保存回复，延迟自动同步一次。
      const sidToSync = currentSessionId.value
      clearNetworkSyncTimer()
      if (sidToSync) {
        networkSyncTimer = window.setTimeout(() => {
          networkSyncTimer = null
          if (currentSessionId.value === sidToSync && !sending.value) {
            void selectSession(sidToSync)
          }
        }, 4000)
      }
    } else {
      toast.error(extractErrorMessage(err, '发送消息失败'))
    }
    if (currentSessionId.value) {
      await selectSession(currentSessionId.value)
    }
  } finally {
    sending.value = false
  }
}

let networkSyncTimer: number | null = null

function clearNetworkSyncTimer() {
  if (networkSyncTimer !== null) {
    window.clearTimeout(networkSyncTimer)
    networkSyncTimer = null
  }
}

async function handleApprove(ap: AgentApprovalItem) {
  if (decidingApprovalId.value !== null) return
  decidingApprovalId.value = ap.id
  try {
    const resp = await approveAgentAction(ap.id)
    messages.value = resp.messages || []
    approvals.value = resp.approvals || []
    putSessionFirst(resp.session)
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
    putSessionFirst(resp.session)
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

watch(sidePanel, (nextVal, prevVal) => {
  if (nextVal === 'settings') settingsOpened.value = true
  if (prevVal === 'none' && nextVal !== 'none') {
    saveScrollPosition(currentSessionId.value)
  } else if (prevVal !== 'none' && nextVal === 'none') {
    void restoreSessionScroll(currentSessionId.value)
  }
})

watch(
  () => [messages.value.length, expandedTools.value],
  () => {
    void nextTick(() => refreshScrubMetrics())
  },
  { deep: false },
)

function onWindowResize() {
  refreshScrubMetrics()
}

onMounted(() => {
  void loadBootstrap()
  window.addEventListener('resize', onWindowResize)
})

onBeforeUnmount(() => {
  clearNetworkSyncTimer()
  window.removeEventListener('resize', onWindowResize)
  if (scrollRafId !== null) {
    window.cancelAnimationFrame(scrollRafId)
    scrollRafId = null
  }
  saveScrollPosition(currentSessionId.value)
  for (const url of Object.values(uploadBlobUrls.value)) {
    URL.revokeObjectURL(url)
  }
  uploadBlobUrls.value = {}
})
</script>

<template>
  <div
    class="flex h-full min-h-0 flex-1 overflow-hidden"
    :class="props.mode === 'page' ? 'rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.75)] shadow-xl backdrop-blur-xl' : 'flex-col'"
    @dragover.prevent="isDragOver = true"
    @dragleave.self="isDragOver = false"
    @drop.prevent="onChatDrop"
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
          <div class="min-w-0 flex-1">
            <div class="truncate">{{ s.title }}</div>
            <div v-if="s.updated_at || s.created_at" class="truncate text-[10px] font-normal text-[hsl(var(--muted-foreground))]">
              {{ formatShortTime(s.updated_at || s.created_at) }} · #{{ s.id }}
            </div>
          </div>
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
            能力 ({{ toolCount }})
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
      <div v-if="settingsOpened" v-show="sidePanel === 'settings'" class="flex-1 overflow-y-auto p-4">
        <div class="mx-auto max-w-2xl">
          <div class="mb-3 flex items-center justify-between">
            <h3 class="text-sm font-semibold">AI 智能体 API 与安全分级配置</h3>
            <Button size="sm" variant="ghost" @click="sidePanel = 'none'">返回对话</Button>
          </div>
          <AgentSettingsPanel :tool-count="toolCount" :guard-page-leave="props.mode === 'page'" @saved="handleSettingsSaved" />
        </div>
      </div>

      <!-- 能力清单 -->
      <div v-if="sidePanel === 'tools'" class="flex-1 overflow-y-auto p-4">
        <div class="mx-auto max-w-3xl space-y-4">
          <div class="flex items-center justify-between">
            <div>
              <h3 class="text-sm font-semibold">可用操作（{{ toolCount }} 项）</h3>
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
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ toolLabel(tool.name) }}</span>
                  <span class="rounded-full border px-1.5 py-0.5 text-[10px]" :class="riskBadgeClass(tool.default_risk)">
                    {{ riskBadgeText(tool.default_risk) }}
                  </span>
                </div>
                <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ tool.description }}</p>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 对话内容流 + 右侧可上下拖动快速定位导航条 -->
      <template v-else-if="sidePanel === 'none'">
        <div class="relative flex min-h-0 flex-1 overflow-hidden">
          <div
            ref="chatScrollRef"
            class="flex-1 space-y-3 overflow-y-auto px-4 py-4"
            :class="canScroll && messages.length > 0 ? 'pr-11' : ''"
            @scroll="handleChatScroll"
          >
          <!-- 未配置引导横幅 -->
          <div
            v-if="settings && !settings.available"
            class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-3 text-xs text-amber-800 dark:text-amber-200"
          >
            <div>
              <strong>尚未接入可用大模型 API</strong>：点击右侧「API 设置」填写任意 OpenAI 兼容接口（DeepSeek / OpenAI / 阿里云百炼 / 硅基流动 / 本地 Ollama 等），或复用「系统设置 → 引擎与模型 → AI 模型」。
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
            <div
              v-for="(msg, idx) in messages"
              :key="msg.id"
              :data-agent-msg-id="msg.id"
              :data-agent-msg-index="idx"
              :data-agent-msg-role="msg.role"
            >
              <!-- 用户消息 -->
              <div v-if="msg.role === 'user'" class="flex justify-end">
                <div class="max-w-[85%] space-y-2 rounded-2xl rounded-tr-sm bg-[hsl(var(--primary))] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--primary-foreground))] shadow-sm">
                  <div v-if="messageImages(msg).length" class="flex flex-wrap gap-1.5">
                    <button
                      v-for="(imgUrl, imgIdx) in messageImages(msg)"
                      :key="imgIdx"
                      type="button"
                      class="group relative overflow-hidden rounded-lg border border-white/20 bg-black/15 cursor-zoom-in"
                      title="点击放大查看"
                      @click="lightboxImage = imgUrl"
                    >
                      <img
                        :src="imgUrl"
                        alt="用户上传图片"
                        class="h-20 w-20 object-cover transition group-hover:scale-105"
                      />
                    </button>
                  </div>
                  <div v-if="msg.content" class="whitespace-pre-wrap break-words">{{ msg.content }}</div>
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
                      <span class="truncate font-mono font-medium">{{ toolLabel(msg.tool_name) }}</span>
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
                <div class="min-w-0 max-w-[90%] space-y-1.5 rounded-2xl rounded-tl-sm border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.85)] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--foreground))] shadow-xs">
                  <div
                    v-if="msg.content"
                    class="space-y-2 break-words leading-6 [&_h1]:text-lg [&_h2]:text-base [&_h3]:text-sm
                      [&_h1]:font-semibold [&_h2]:font-semibold [&_h3]:font-semibold [&_hr]:border-border
                      [&_ul]:list-disc [&_ol]:list-decimal [&_ul]:pl-5 [&_ol]:pl-5
                      [&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_pre]:overflow-x-auto [&_pre]:rounded-lg [&_pre]:bg-muted [&_pre]:p-3 [&_pre_code]:p-0
                      [&_table]:w-full [&_table]:text-left [&_th]:bg-muted [&_th]:border [&_td]:border [&_th]:border-border [&_td]:border-border [&_th]:px-2 [&_td]:px-2"
                    v-html="renderAgentMarkdown(msg.content)"
                  />
                  <div v-if="msg.tool_calls && msg.tool_calls.length" class="flex flex-wrap gap-1.5 pt-0.5">
                    <span
                      v-for="tc in msg.tool_calls"
                      :key="tc.id"
                      class="inline-flex items-center gap-1 rounded-md bg-[var(--apple-gold-soft)] px-2 py-0.5 font-mono text-[10px] text-[var(--apple-gold)]"
                    >
                      <Wrench :size="10" />
                      调用 {{ toolLabel(tc.function.name) }}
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

          <!-- 右侧快速定位轨道：一键回顶 / 上下按住拖动精准定位 / 用户提问节点快跳 / 一键回底 -->
          <div
            v-if="canScroll && messages.length > 0"
            class="absolute inset-y-3 right-1.5 z-20 flex w-7 flex-col items-center justify-between gap-1 select-none"
          >
            <button
              type="button"
              class="flex h-6 w-6 items-center justify-center rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.9)] text-[hsl(var(--muted-foreground))] shadow-xs backdrop-blur-md transition hover:border-[var(--apple-gold)] hover:text-[var(--apple-gold)] cursor-pointer"
              title="一键回到顶部"
              @click="jumpToTop"
            >
              <ChevronsUp :size="13" />
            </button>

            <div
              ref="scrubTrackRef"
              class="relative flex w-6 flex-1 cursor-ns-resize touch-none items-center justify-center py-1"
              title="按住上下拖动，快速定位到指定对话内容"
              @pointerdown="onScrubPointerDown"
              @pointermove="onScrubPointerMove"
              @pointerup="onScrubPointerUp"
              @pointercancel="onScrubPointerUp"
              @mouseenter="isHoveringScrub = true"
              @mouseleave="onScrubMouseLeave"
            >
              <!-- 轨道底线 -->
              <div class="h-full w-1.5 rounded-full bg-[hsl(var(--muted)/0.85)] ring-1 ring-[hsl(var(--border)/0.6)]" />

              <!-- 每轮用户提问节点刻度 -->
              <button
                v-for="mk in turnMarkers"
                :key="mk.id"
                type="button"
                class="absolute left-1/2 h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full border border-[hsl(var(--card))] bg-[hsl(var(--primary)/0.75)] transition-transform hover:scale-150 hover:bg-[var(--apple-gold)] cursor-pointer"
                :style="{ top: `${Math.min(96, Math.max(4, mk.ratio * 100))}%` }"
                :title="`第 ${mk.turnIndex} 轮：${mk.label}`"
                @pointerdown.stop
                @click.stop="jumpToMessageId(mk.id)"
              />

              <!-- 当前拖动滑块 -->
              <div
                class="pointer-events-none absolute left-1/2 flex h-7 w-5 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border shadow-sm transition-colors"
                :class="
                  isScrubbing
                    ? 'scale-110 border-[var(--apple-gold)] bg-[var(--apple-gold)] text-white shadow-md'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.95)] text-[hsl(var(--foreground))] hover:border-[var(--apple-gold)]'
                "
                :style="{ top: `${Math.min(94, Math.max(6, scrollRatio * 100))}%` }"
              >
                <GripHorizontal :size="11" />
              </div>

              <!-- 拖动 / 悬停时的实时内容预览气泡 -->
              <div
                v-if="(isScrubbing || isHoveringScrub) && scrubPreview"
                class="pointer-events-none absolute right-8 z-30 w-60 -translate-y-1/2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--popover)/0.96)] px-3 py-2 text-left shadow-lg backdrop-blur-md"
                :style="{
                  top: `${Math.min(90, Math.max(10, ((isScrubbing ? scrollRatio : (hoverRatio ?? scrollRatio)) * 100)))}%`,
                }"
              >
                <div class="flex items-center justify-between gap-2 text-[10px] text-[hsl(var(--muted-foreground))]">
                  <span>第 {{ scrubPreview.index }} / {{ scrubPreview.total }} 条</span>
                  <span class="font-mono font-semibold text-[var(--apple-gold)]">{{ scrubPreview.percent }}%</span>
                </div>
                <div class="mt-0.5 line-clamp-2 text-[11px] leading-snug text-[hsl(var(--foreground))]">
                  {{ scrubPreview.snippet }}
                </div>
              </div>
            </div>

            <button
              type="button"
              class="flex h-6 w-6 items-center justify-center rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.9)] text-[hsl(var(--muted-foreground))] shadow-xs backdrop-blur-md transition hover:border-[var(--apple-gold)] hover:text-[var(--apple-gold)] cursor-pointer"
              title="一键回到底部"
              @click="jumpToBottomSmooth"
            >
              <ChevronsDown :size="13" />
            </button>
          </div>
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
                  {{ toolLabel(ap.tool_name) }}({{ JSON.stringify(ap.arguments) }})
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

        <!-- 底部输入框（支持图片上传 / Ctrl+V 粘贴截图 / 拖拽上传） -->
        <div
          class="border-t border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card)/0.65)] p-3 transition-colors"
          :class="isDragOver ? 'ring-2 ring-inset ring-[var(--apple-gold)] bg-[var(--apple-gold-soft)]/30' : ''"
        >
          <!-- 待发图片预览条 -->
          <div v-if="pendingImages.length > 0" class="mb-2 flex flex-wrap items-center gap-2">
            <div
              v-for="img in pendingImages"
              :key="img.id"
              class="group relative h-14 w-14 overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)]"
            >
              <img
                :src="img.dataUrl"
                :alt="img.name"
                class="h-full w-full object-cover cursor-zoom-in"
                @click="lightboxImage = img.dataUrl"
              />
              <button
                type="button"
                class="absolute right-0.5 top-0.5 flex h-4 w-4 items-center justify-center rounded-full bg-black/70 text-white transition hover:bg-rose-600 cursor-pointer"
                title="移除图片"
                @click="removePendingImage(img.id)"
              >
                <X :size="10" />
              </button>
            </div>
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
              已附带 {{ pendingImages.length }} / {{ MAX_PENDING_IMAGES }} 张图（支持 Ctrl+V 粘贴或拖拽）
            </span>
          </div>

          <input
            ref="imageFileInputRef"
            type="file"
            accept="image/png,image/jpeg,image/webp,image/gif"
            multiple
            class="hidden"
            @change="onImageFileChange"
          />

          <div class="flex items-end gap-2">
            <Button
              type="button"
              variant="outline"
              class="h-11 w-11 shrink-0 rounded-xl p-0"
              :disabled="sending || pendingApprovals.length > 0 || pendingImages.length >= MAX_PENDING_IMAGES"
              title="上传图片（最多 3 张，也可直接 Ctrl+V 粘贴截图或拖入图片）"
              @click="triggerImagePicker"
            >
              <ImagePlus :size="16" />
            </Button>
            <textarea
              v-model="inputText"
              rows="2"
              :disabled="sending || pendingApprovals.length > 0"
              :placeholder="
                pendingApprovals.length > 0
                  ? '请先处理上方待确认操作卡片后再继续提问...'
                  : '输入指令，或上传 / Ctrl+V 粘贴报错与网盘截图（Enter 发送，Shift+Enter 换行）'
              "
              class="min-h-[44px] max-h-32 flex-1 resize-none rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.7)] focus:border-[var(--apple-gold)] focus:outline-none disabled:opacity-60"
              @paste="onTextareaPaste"
              @keydown.enter.exact.prevent="handleSend()"
            />
            <Button
              class="h-11 shrink-0 rounded-xl px-4"
              :disabled="sending || (!inputText.trim() && pendingImages.length === 0) || pendingApprovals.length > 0"
              @click="handleSend()"
            >
              <Loader2 v-if="sending" :size="15" class="animate-spin" />
              <Send v-else :size="15" />
            </Button>
          </div>
        </div>
      </template>
    </div>

    <!-- 图片灯箱放大预览 -->
    <Teleport to="body">
      <div
        v-if="lightboxImage"
        data-agent-overlay="lightbox"
        class="fixed inset-0 z-[80] flex items-center justify-center bg-black/80 p-4 backdrop-blur-xs"
        @click="lightboxImage = null"
      >
        <button
          type="button"
          class="absolute right-4 top-4 flex h-9 w-9 items-center justify-center rounded-full bg-white/15 text-white hover:bg-white/25 cursor-pointer"
          @click.stop="lightboxImage = null"
        >
          <X :size="18" />
        </button>
        <img
          :src="lightboxImage"
          alt="大图预览"
          class="max-h-[90vh] max-w-[92vw] rounded-xl object-contain shadow-2xl"
          @click.stop
        />
      </div>
    </Teleport>
  </div>
</template>
