<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Bell,
  BellRing,
  Bot,
  Check,
  CheckCircle2,
  ChevronRight,
  Clock,
  FileCode2,
  Film,
  Loader2,
  PackageCheck,
  RotateCcw,
  Send,
  Sparkles,
  Tv,
  X,
} from 'lucide-vue-next'
import NotificationsSection from '@/components/business/settings/NotificationsSection.vue'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import WebPushCard from '@/components/business/settings/WebPushCard.vue'
import TelegramPage from '@/pages/TelegramPage.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { NOTIFY_READ, NOTIFY_WRITE, TASK_READ } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useTestNotificationMutation } from '@/hooks/mutations/notifications'
import {
  fetchNotificationTemplates,
  resetNotificationTemplates,
  saveNotificationTemplates,
  sendDailySubscriptionDigest,
  type NotifyTemplatesConfig,
} from '@/api/opsCenter'

type NotifyTab = 'channels' | 'telegram' | 'templates'

const NOTIFY_TABS: SettingsSubRailItem[] = [
  { key: 'channels', label: '推送渠道与企微', description: 'Webhook、Server酱与企微应用', icon: Bell },
  { key: 'telegram', label: 'Telegram 机器人与监控', description: 'Bot 私聊/群抓与 MTProto 监听', icon: Bot },
  { key: 'templates', label: '通知模板与免打扰', description: '事件变量模板、免打扰与 WebPush', icon: Sparkles },
]

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canReadNotify = computed(() => auth.permissions.includes(NOTIFY_READ))
const canWriteNotify = computed(() => auth.permissions.includes(NOTIFY_WRITE))
const canReadTask = computed(() => auth.permissions.includes(TASK_READ))
const visibleNotifyTabs = computed(() =>
  NOTIFY_TABS.filter((tab) => {
    if (tab.key === 'templates') return canReadNotify.value
    return canReadNotify.value || canReadTask.value
  }),
)
const { toast } = useToast()
const testMutation = useTestNotificationMutation()

function resolveInitialTab(): NotifyTab {
  const ch = String(route.query.channel || '').toLowerCase()
  const sub = String(route.query.sub || '').toLowerCase()
  if (ch === 'telegram' || sub === 'telegram') return 'telegram'
  if (sub === 'templates' && canReadNotify.value) return 'templates'
  return 'channels'
}

const activeTab = ref<NotifyTab>(resolveInitialTab())

watch(
  () => [route.query.channel, route.query.sub],
  () => {
    const next = resolveInitialTab()
    if (String(route.query.channel || '') || String(route.query.sub || '')) {
      activeTab.value = next
    }
  },
)

function selectTab(tab: NotifyTab) {
  activeTab.value = tab
  const nextQuery: Record<string, any> = { ...route.query, section: 'notifications' }
  if (tab === 'telegram') {
    nextQuery.channel = 'telegram'
    delete nextQuery.sub
  } else if (tab === 'templates') {
    nextQuery.sub = 'templates'
    delete nextQuery.channel
  } else {
    delete nextQuery.channel
    delete nextQuery.sub
  }
  void router.replace({ path: route.path, query: nextQuery })
}

// ─── MP v2 风格通知模板卡片 + 弹窗编辑器 ───────────────────────────
const templatesLoading = ref(false)
const savingTemplates = ref(false)
const resettingTemplates = ref(false)
const sendingDailyDigest = ref(false)
const testingEventKey = ref<string | null>(null)
const notifyTemplates = ref<NotifyTemplatesConfig | null>(null)

interface TemplatePresetMeta {
  key: string
  badge: string
  subtitle: string
  accent: string
  icon: any
  defaultTitle: string
  defaultBody: string
  sampleCtx: Record<string, string>
}

const FEATURED_TEMPLATES: TemplatePresetMeta[] = [
  {
    key: 'organize_done',
    badge: '整理入库',
    subtitle: '自动/手动整理入库完成且有实际变动时推送（0 变动自动静默）',
    accent: 'bg-violet-500/12 text-violet-600 dark:text-violet-400',
    icon: PackageCheck,
    defaultTitle: '📦 {title_year}{% if season_episode %} {season_episode}{% endif %} 已整理入库',
    defaultBody:
      '{% if vote_average %}评分：{vote_average} · {% endif %}{% if media_type_label %}类型：{media_type_label}{% endif %}{% if category %} · 分类：{category}{% endif %}{% if quality %} · 画质：{quality}{% endif %}\n{% if storage_label %}存储：{storage_label} · {% endif %}共 {applied} 个文件{% if total_size %}（{total_size}）{% endif %}{% if skipped %} · 跳过 {skipped}{% endif %}{% if redundant %} · 冗余 {redundant}{% endif %}\n{% if works_summary %}明细：{works_summary}\n{% endif %}{% if post_summary %}后处理：{post_summary}\n{% endif %}{% if err_msg %}以下文件需处理：{err_msg}{% endif %}',
    sampleCtx: {
      title_year: '长安的荔枝 (2025)',
      season_episode: 'S01E12',
      vote_average: '8.4',
      media_type_label: '剧集',
      category: '国产剧',
      quality: '4K HDR',
      storage_label: '夸克主号',
      applied: '2',
      total_size: '4.82 GB',
      skipped: '0',
      redundant: '0',
      works_summary: '长安的荔枝 S01E11-E12',
      post_summary: 'STRM + Emby 刷库',
      err_msg: '',
      task_name: '夸克待整理→媒体库',
    },
  },
  {
    key: 'drama_saved',
    badge: '追剧转存',
    subtitle: '追剧任务检测到新集并成功转存到网盘时推送',
    accent: 'bg-sky-500/12 text-sky-600 dark:text-sky-400',
    icon: Tv,
    defaultTitle: '🎬 {title_year}{% if season_episode %} {season_episode}{% endif %} 已转存更新',
    defaultBody:
      '{% if vote_average %}评分：{vote_average} · {% endif %}{% if media_type_label %}类型：{media_type_label}{% endif %}{% if category %} · 分类：{category}{% endif %}\n{% if storage_label %}网盘：{storage_label} · {% endif %}本次新增：{count} 个文件{% if total_size %}（{total_size}）{% endif %}\n{% if save_path %}目录：{save_path}\n{% endif %}{% if file_list_preview %}集目：{file_list_preview}{% endif %}',
    sampleCtx: {
      title_year: '庆余年 (2019)',
      season_episode: 'S02E18-E19',
      vote_average: '8.1',
      media_type_label: '剧集',
      category: '国产剧',
      storage_label: '夸克主号',
      count: '2',
      total_size: '3.45 GB',
      save_path: '/媒体库/剧集/国产剧/庆余年 (2019)/Season 02',
      file_list_preview: 'S02E18.mkv、S02E19.mkv',
      task_name: '庆余年 第二季',
    },
  },
  {
    key: 'sub_added',
    badge: '新增订阅',
    subtitle: '影视发现/自动追更/求片审批新增追剧任务时推送',
    accent: 'bg-amber-500/12 text-amber-600 dark:text-amber-400',
    icon: Film,
    defaultTitle: '📌 {title_year}{% if season_fmt %} {season_fmt}{% endif %} 已加入追更',
    defaultBody:
      '{% if vote_average %}评分：{vote_average} · {% endif %}{% if media_type_label %}类型：{media_type_label}{% endif %}{% if storage_label %} · 网盘：{storage_label}{% endif %}{% if save_path %}\n目录：{save_path}{% endif %}',
    sampleCtx: {
      title_year: '三体 (2024)',
      season_fmt: 'S01',
      vote_average: '8.7',
      media_type_label: '剧集',
      storage_label: '天翼主力',
      save_path: '/媒体库/剧集/国产剧/三体 (2024)',
      task_name: '三体',
    },
  },
  {
    key: 'sub_completed',
    badge: '订阅完结',
    subtitle: '追剧任务追完最后一集或电影转存完成时推送',
    accent: 'bg-emerald-500/12 text-emerald-600 dark:text-emerald-400',
    icon: CheckCircle2,
    defaultTitle: '✅ {title_year}{% if season_fmt %} {season_fmt}{% endif %} 已完结',
    defaultBody:
      '{% if vote_average %}评分：{vote_average}{% endif %}{% if total_episodes %} · 共转存 {total_episodes} 集{% endif %}{% if username %} · 来自用户：{username}{% endif %}\n{% if actors %}演员：{actors}\n{% endif %}{% if overview %}简介：{overview}{% endif %}',
    sampleCtx: {
      title_year: '繁花 (2023)',
      season_fmt: 'S01',
      vote_average: '8.6',
      total_episodes: '30',
      username: 'chao',
      actors: '胡歌 / 马伊琍 / 唐嫣',
      overview: '九十年代的上海处处是机遇与希望，青年阿宝在时代浪潮中成长……',
      task_name: '繁花',
    },
  },
]

const FEATURED_KEYS = new Set(FEATURED_TEMPLATES.map((t) => t.key))

const TEMPLATE_VARIABLES: { key: string; label: string }[] = [
  { key: 'title_year', label: '片名(年份)' },
  { key: 'season_episode', label: '季集号' },
  { key: 'season_fmt', label: '季号' },
  { key: 'vote_average', label: 'TMDB 评分' },
  { key: 'media_type_label', label: '类型' },
  { key: 'category', label: '分类' },
  { key: 'quality', label: '画质' },
  { key: 'storage_label', label: '存储/网盘' },
  { key: 'count', label: '新增数' },
  { key: 'applied', label: '成功数' },
  { key: 'skipped', label: '跳过数' },
  { key: 'redundant', label: '冗余数' },
  { key: 'total_size', label: '总大小' },
  { key: 'save_path', label: '目标目录' },
  { key: 'file_list_preview', label: '集目预览' },
  { key: 'works_summary', label: '作品明细' },
  { key: 'post_summary', label: '后处理' },
  { key: 'err_msg', label: '待处理项' },
  { key: 'task_name', label: '任务名' },
  { key: 'reason', label: '原因/摘要' },
]

const otherEventEntries = computed(() => {
  const events = notifyTemplates.value?.events || {}
  return Object.entries(events)
    .filter(([k]) => !FEATURED_KEYS.has(k))
    .map(([key, ev]) => ({ key, ev }))
})

const editorState = reactive({
  visible: false,
  key: '',
  label: '',
  enabled: true,
  title: '',
  body: '',
  activeField: 'body' as 'title' | 'body',
})

const activePresetMeta = computed(() => FEATURED_TEMPLATES.find((t) => t.key === editorState.key) || null)

function openTemplateEditor(key: string) {
  const ev = notifyTemplates.value?.events?.[key]
  const preset = FEATURED_TEMPLATES.find((t) => t.key === key)
  editorState.key = key
  editorState.label = ev?.label || preset?.badge || key
  editorState.enabled = ev?.enabled ?? true
  editorState.title = ev?.title ?? preset?.defaultTitle ?? ''
  editorState.body = ev?.body ?? preset?.defaultBody ?? ''
  editorState.activeField = 'body'
  editorState.visible = true
}

function closeTemplateEditor() {
  editorState.visible = false
}

function insertVariable(varName: string) {
  const token = `{${varName}}`
  if (editorState.activeField === 'title') {
    editorState.title = `${editorState.title}${token}`
  } else {
    editorState.body = `${editorState.body}${token}`
  }
}

function insertConditional(varName: string) {
  const token = `{% if ${varName} %}{${varName}}{% endif %}`
  if (editorState.activeField === 'title') {
    editorState.title = `${editorState.title}${token}`
  } else {
    editorState.body = `${editorState.body}${token}`
  }
}

function resetEditorToDefault() {
  const preset = activePresetMeta.value
  if (!preset) {
    toast.info('该系统事件可直接在文本框中调整')
    return
  }
  editorState.title = preset.defaultTitle
  editorState.body = preset.defaultBody
  toast.success('已恢复推荐默认模板，点击「保存模板」生效')
}

function renderTemplatePreview(tpl: string, ctx: Record<string, string>): string {
  const condRe = /\{%\s*if\s+([a-zA-Z0-9_]+)\s*%\}([\s\S]*?)\{%\s*endif\s*%\}/g
  let out = String(tpl || '')
  for (let i = 0; i < 4; i++) {
    const next = out.replace(condRe, (_m, varName: string, inner: string) => {
      const val = ctx[varName]
      if (!val || val === '0') return ''
      return inner
    })
    if (next === out) break
    out = next
  }
  out = out.replace(/\{\{\s*([a-zA-Z0-9_]+)\s*\}\}|\{([a-zA-Z0-9_]+)\}/g, (_m, a: string, b: string) => {
    const k = a || b
    return ctx[k] ?? ''
  })
  return out
    .split('\n')
    .map((l) => l.replace(/^[·\s]+|[·\s]+$/g, '').trim())
    .filter(Boolean)
    .join('\n')
}

const previewSampleCtx = computed<Record<string, string>>(() => {
  if (activePresetMeta.value) return activePresetMeta.value.sampleCtx
  return {
    task_name: '示例任务',
    status: 'failed',
    reason: '示例告警原因说明',
    account_name: '夸克主号',
    workflow_name: '每日巡检',
    error: '上游超时',
    checked: '128',
    broken: '3',
    count: '2',
    applied: '2',
    skipped: '0',
    redundant: '0',
  }
})

const previewTitle = computed(() => renderTemplatePreview(editorState.title, previewSampleCtx.value))
const previewBody = computed(() => renderTemplatePreview(editorState.body, previewSampleCtx.value))

async function loadTemplates() {
  templatesLoading.value = true
  try {
    notifyTemplates.value = await fetchNotificationTemplates()
  } catch {
    // 非阻断
  } finally {
    templatesLoading.value = false
  }
}

async function persistTemplates(successMsg = '通知模板与免打扰设置已保存') {
  if (!notifyTemplates.value) return
  savingTemplates.value = true
  try {
    notifyTemplates.value = await saveNotificationTemplates(notifyTemplates.value)
    toast.success(successMsg)
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '保存通知模板失败')
  } finally {
    savingTemplates.value = false
  }
}

async function handleResetAllTemplates() {
  resettingTemplates.value = true
  try {
    notifyTemplates.value = await resetNotificationTemplates()
    toast.success('已全部恢复为新版富文本默认模板（含片名、季集与入库明细）')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '恢复默认模板失败')
  } finally {
    resettingTemplates.value = false
  }
}

async function handleSendDailyDigestNow() {
  if (!canWriteNotify.value) return
  sendingDailyDigest.value = true
  try {
    const res = await sendDailySubscriptionDigest(false)
    if (res.ok) {
      toast.success(`今日订阅与入库日报已发送（成功 ${res.sent ?? 0}/${res.total_channels ?? 0} 个渠道）`)
    } else {
      toast.error('日报推送未命中可用渠道，请先在「推送渠道」配置并启用 Telegram 或企业微信')
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '发送今日日报失败')
  } finally {
    sendingDailyDigest.value = false
  }
}

async function saveEditorModal() {
  if (!canWriteNotify.value || !notifyTemplates.value) return
  const key = editorState.key
  notifyTemplates.value.events[key] = {
    enabled: editorState.enabled,
    label: editorState.label,
    title: editorState.title,
    body: editorState.body,
  }
  await persistTemplates(`「${editorState.label}」模板已保存`)
  closeTemplateEditor()
}

async function toggleEventQuick(key: string) {
  if (!canWriteNotify.value || !notifyTemplates.value?.events?.[key]) return
  notifyTemplates.value.events[key].enabled = !notifyTemplates.value.events[key].enabled
  await persistTemplates(
    `${notifyTemplates.value.events[key].label || key} 已${notifyTemplates.value.events[key].enabled ? '启用' : '关闭'}`,
  )
}

async function sendTestForEvent(key: string) {
  if (!canWriteNotify.value) return
  testingEventKey.value = key
  try {
    const result = await testMutation.mutateAsync({
      title: '',
      content: '',
      event_key: key,
    })
    if (result.ok) {
      toast.success(result.message || `事件 ${key} 测试通知已发送`)
    } else {
      toast.error(result.message || `事件 ${key} 测试发送失败`)
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || '事件模板测试发送失败')
  } finally {
    testingEventKey.value = null
  }
}

function onEditorKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && editorState.visible) {
    e.preventDefault()
    closeTemplateEditor()
  }
}

onMounted(() => {
  if (canReadNotify.value) {
    void loadTemplates()
  }
  window.addEventListener('keydown', onEditorKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onEditorKeydown)
})
</script>

<template>
  <div class="min-w-0 space-y-5 overflow-x-clip">
    <div class="min-w-0">
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">通知与交互</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        一站管理多端消息推送、企业微信双向 AI、Telegram 机器人/群组监控，以及可自定义的 MP 风格事件通知模板
      </p>
    </div>

    <SettingsSubRail
      :items="visibleNotifyTabs"
      :model-value="activeTab"
      aria-label="通知与交互子设置"
      @update:model-value="selectTab($event as NotifyTab)"
    >
      <!-- 分段 1：推送渠道与企业微信应用 -->
      <NotificationsSection v-if="activeTab === 'channels'" mode="channels" />

      <!-- 分段 2：Telegram 机器人与群组监控（内嵌模式，无重复 PageHeader） -->
      <TelegramPage v-else-if="activeTab === 'telegram'" embedded />

      <!-- 分段 3：MP v2 风格通知模板卡片 + 免打扰窗口 + WebPush -->
      <div v-else class="space-y-5">
      <div v-if="templatesLoading && !notifyTemplates" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
        正在加载通知模板配置...
      </div>

      <template v-else-if="notifyTemplates">
        <!-- 核心业务通知模板卡片（MP v2 风格：4 张高光卡片，点击弹出富变量编辑器 + 实时预览） -->
        <section class="space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">核心业务通知模板</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                支持 <code class="rounded bg-[hsl(var(--muted))] px-1">{变量}</code> 与条件块
                <code class="rounded bg-[hsl(var(--muted))] px-1">{% if 变量 %}...{% endif %}</code>，空变动巡检已自动静默不打扰
              </p>
            </div>
            <Button
              size="sm"
              variant="outline"
              class="h-8 shrink-0 rounded-xl text-xs"
              :disabled="!canWriteNotify || resettingTemplates"
              @click="handleResetAllTemplates()"
            >
              <Loader2 v-if="resettingTemplates" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <RotateCcw v-else class="mr-1.5 h-3.5 w-3.5" />
              恢复新版富文本默认模板
            </Button>
          </div>

          <div class="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
            <div
              v-for="item in FEATURED_TEMPLATES"
              :key="item.key"
              class="group flex min-w-0 items-center justify-between gap-2.5 overflow-hidden rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-3.5 transition hover:border-[hsl(var(--primary)/0.45)] hover:shadow-sm cursor-pointer sm:gap-3 sm:p-4"
              @click="openTemplateEditor(item.key)"
            >
              <div class="flex min-w-0 flex-1 items-start gap-2.5 sm:gap-3">
                <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl sm:h-10 sm:w-10" :class="item.accent">
                  <component :is="item.icon" class="h-4 w-4 sm:h-5 sm:w-5" />
                </div>
                <div class="min-w-0 flex-1">
                  <div class="flex min-w-0 items-center gap-1.5 sm:gap-2">
                    <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">
                      {{ notifyTemplates.events[item.key]?.label || item.badge }}
                    </span>
                    <span
                      class="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium"
                      :class="
                        notifyTemplates.events[item.key]?.enabled !== false
                          ? 'bg-emerald-500/12 text-emerald-600 dark:text-emerald-400'
                          : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                      "
                    >
                      {{ notifyTemplates.events[item.key]?.enabled !== false ? '已启用' : '已关闭' }}
                    </span>
                  </div>
                  <p class="mt-0.5 line-clamp-1 text-xs text-[hsl(var(--muted-foreground))]">
                    {{ item.subtitle }}
                  </p>
                  <p class="mt-1 truncate font-mono text-[11px] text-[hsl(var(--muted-foreground)/0.85)]">
                    {{ notifyTemplates.events[item.key]?.title || item.defaultTitle }}
                  </p>
                </div>
              </div>

              <div class="flex shrink-0 items-center gap-1.5 sm:gap-2">
                <button
                  type="button"
                  class="relative inline-flex h-5 w-9 items-center rounded-full border-2 border-transparent transition-colors"
                  :class="[
                    notifyTemplates.events[item.key]?.enabled !== false ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]',
                    canWriteNotify ? 'cursor-pointer' : 'cursor-not-allowed opacity-55',
                  ]"
                  :disabled="!canWriteNotify"
                  :aria-label="`切换 ${item.badge} 开关`"
                  @click.stop="toggleEventQuick(item.key)"
                >
                  <span
                    class="pointer-events-none block h-4 w-4 rounded-full bg-white shadow-sm transition-transform"
                    :class="notifyTemplates.events[item.key]?.enabled !== false ? 'translate-x-4' : 'translate-x-0'"
                  />
                </button>
                <ChevronRight class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition group-hover:translate-x-0.5" />
              </div>
            </div>
          </div>
        </section>

        <!-- 其他系统告警与巡检事件 -->
        <section v-if="otherEventEntries.length" class="min-w-0 space-y-2.5">
          <div>
            <h3 class="text-xs font-semibold uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
              系统告警与运维事件（{{ otherEventEntries.length }}）
            </h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              在网盘凭据失效、任务执行失败、STRM 死链巡检、每日日报与周报完成时按开关触发，点击卡片可自定义文案或发一条测试消息。
            </p>
          </div>
          <div class="grid min-w-0 grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
            <div
              v-for="entry in otherEventEntries"
              :key="entry.key"
              class="flex min-w-0 items-center justify-between gap-2.5 overflow-hidden rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] px-3.5 py-2.5 transition hover:border-[hsl(var(--primary)/0.4)] cursor-pointer"
              @click="openTemplateEditor(entry.key)"
            >
              <div class="min-w-0 flex-1">
                <div class="flex min-w-0 items-center gap-1.5">
                  <BellRing class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <span class="truncate text-xs font-medium text-[hsl(var(--foreground))]">
                    {{ entry.ev.label || entry.key }}
                  </span>
                </div>
                <div class="mt-0.5 truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ entry.key }}
                </div>
              </div>
              <div class="flex shrink-0 items-center gap-1.5 sm:gap-2">
                <button
                  type="button"
                  class="relative inline-flex h-4.5 w-8 items-center rounded-full border-2 border-transparent transition-colors"
                  :class="[
                    entry.ev.enabled ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]',
                    canWriteNotify ? 'cursor-pointer' : 'cursor-not-allowed opacity-55',
                  ]"
                  :disabled="!canWriteNotify"
                  @click.stop="toggleEventQuick(entry.key)"
                >
                  <span
                    class="pointer-events-none block h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform"
                    :class="entry.ev.enabled ? 'translate-x-3.5' : 'translate-x-0'"
                  />
                </button>
                <ChevronRight class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
              </div>
            </div>
          </div>
        </section>

        <!-- v2.41.4: 每日订阅与入库汇总日报 -->
        <section class="min-w-0 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-3.5 sm:p-4 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex min-w-0 items-start gap-2">
              <Sparkles class="mt-0.5 h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
              <div class="min-w-0">
                <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">每日订阅与入库汇总日报</h3>
                <p class="text-xs text-[hsl(var(--muted-foreground))]">
                  每天定时向已启用的 Telegram / 企业微信等渠道汇总播报：今日新增追剧、转存成功集目、整理入库与 Emby 刷库状态及异常提醒。
                </p>
              </div>
            </div>
            <div class="flex shrink-0 flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                class="h-8 rounded-xl text-xs"
                :disabled="!canWriteNotify || sendingDailyDigest"
                @click="handleSendDailyDigestNow()"
              >
                <Loader2 v-if="sendingDailyDigest" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <Send v-else class="mr-1.5 h-3.5 w-3.5" />
                立即推送今日日报
              </Button>
              <Button size="sm" class="h-8 rounded-xl text-xs" :disabled="!canWriteNotify || savingTemplates" @click="persistTemplates('每日订阅日报设置已保存并热生效')">
                <Loader2 v-if="savingTemplates" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <Check v-else class="mr-1.5 h-3.5 w-3.5" />
                保存日报设置
              </Button>
            </div>
          </div>

          <div class="grid grid-cols-1 gap-3 text-xs sm:grid-cols-3">
            <label class="inline-flex items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 cursor-pointer">
              <input v-model="notifyTemplates.daily_digest_enabled" type="checkbox" class="rounded" />
              <span class="font-medium text-[hsl(var(--foreground))]">启用每日定时汇总日报</span>
            </label>
            <label class="block min-w-0">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">每日推送时间（北京时间 HH:MM）</span>
              <Input v-model="notifyTemplates.daily_digest_time" class="mt-1 h-8 rounded-lg text-xs" placeholder="21:30" />
            </label>
          </div>
        </section>

        <!-- 夜间免打扰与静默聚合 -->
        <section class="min-w-0 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-3.5 sm:p-4 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex min-w-0 items-start gap-2">
              <Clock class="mt-0.5 h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
              <div class="min-w-0">
                <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">夜间免打扰与消息聚合</h3>
                <p class="text-xs text-[hsl(var(--muted-foreground))]">静默时段内暂存非紧急通知，窗口结束后统一合并下发</p>
              </div>
            </div>
            <Button size="sm" class="h-8 shrink-0 rounded-xl text-xs" :disabled="!canWriteNotify || savingTemplates" @click="persistTemplates()">
              <Loader2 v-if="savingTemplates" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Check v-else class="mr-1.5 h-3.5 w-3.5" />
              保存免打扰设置
            </Button>
          </div>

          <div class="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
            <label class="col-span-2 inline-flex items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 cursor-pointer sm:col-span-1">
              <input v-model="notifyTemplates.quiet_hours_enabled" type="checkbox" class="rounded" />
              <span class="font-medium text-[hsl(var(--foreground))]">启用夜间免打扰</span>
            </label>
            <label class="block min-w-0">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">静默开始</span>
              <Input v-model="notifyTemplates.quiet_start" class="mt-1 h-8 rounded-lg text-xs" placeholder="23:00" />
            </label>
            <label class="block min-w-0">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">静默结束</span>
              <Input v-model="notifyTemplates.quiet_end" class="mt-1 h-8 rounded-lg text-xs" placeholder="07:00" />
            </label>
            <label class="col-span-2 block min-w-0 sm:col-span-1">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">聚合窗口（秒，0=关闭）</span>
              <Input
                v-model.number="notifyTemplates.aggregate_window_s"
                type="number"
                min="0"
                max="3600"
                class="mt-1 h-8 rounded-lg text-xs"
              />
            </label>
          </div>
        </section>

        <!-- 浏览器 WebPush -->
        <WebPushCard />
      </template>
    </div>
    </SettingsSubRail>

    <!-- MP v2 风格：通知模板弹窗编辑器（点击变量药丸插入 + 实时渲染预览 + 发送测试） -->
    <Teleport to="body">
      <Transition name="fade">
        <div
          v-if="editorState.visible"
          role="dialog"
          aria-modal="true"
          class="fixed inset-0 z-[88] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
          @click.self="closeTemplateEditor"
        >
          <div class="modal-surface flex max-h-[90dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
          <!-- Header -->
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-3.5 py-3 sm:px-5 sm:py-3.5">
            <div class="flex min-w-0 items-center gap-2.5">
              <div class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
                <FileCode2 class="h-4 w-4" />
              </div>
              <div class="min-w-0">
                <div class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">
                  通知模板 · {{ editorState.label }}
                </div>
                <div class="truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ editorState.key }}</div>
              </div>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <label class="inline-flex items-center gap-1.5 text-xs text-[hsl(var(--foreground))] cursor-pointer">
                <input v-model="editorState.enabled" type="checkbox" class="rounded" />
                启用
              </label>
              <Button variant="ghost" size="sm" class="h-7 w-7 p-0" @click="closeTemplateEditor">
                <X class="h-4 w-4" />
              </Button>
            </div>
          </div>

          <!-- Body -->
          <div class="flex-1 space-y-4 overflow-y-auto px-3.5 py-3.5 sm:px-5 sm:py-4">
            <div class="space-y-1.5">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">标题模板</label>
              <Input
                v-model="editorState.title"
                class="h-9 rounded-xl font-mono text-xs"
                placeholder="输入通知标题模板..."
                @focus="editorState.activeField = 'title'"
              />
            </div>

            <div class="space-y-1.5">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">正文模板（支持多行与条件块）</label>
              <textarea
                v-model="editorState.body"
                rows="6"
                class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-3 font-mono text-xs leading-relaxed text-[hsl(var(--foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
                placeholder="输入通知正文模板..."
                @focus="editorState.activeField = 'body'"
              />
            </div>

            <!-- 可点击变量药丸 -->
            <div class="space-y-1.5">
              <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                <span>点击插入变量到当前焦点输入框（Shift+点击 插入条件块）</span>
                <span class="font-mono">当前焦点：{{ editorState.activeField === 'title' ? '标题' : '正文' }}</span>
              </div>
              <div class="flex flex-wrap gap-1.5">
                <button
                  v-for="v in TEMPLATE_VARIABLES"
                  :key="v.key"
                  type="button"
                  class="inline-flex items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-2 py-1 text-[11px] text-[hsl(var(--foreground))] transition hover:border-[hsl(var(--primary)/0.5)] hover:bg-[hsl(var(--primary)/0.08)] cursor-pointer"
                  :title="`点击插入 {${v.key}}，按住 Shift 点击插入 {% if ${v.key} %}...{% endif %}`"
                  @click="($event as MouseEvent).shiftKey ? insertConditional(v.key) : insertVariable(v.key)"
                >
                  <span class="font-mono text-[10px] text-[hsl(var(--primary))]">{ {{ v.key }} }</span>
                  <span class="text-[hsl(var(--muted-foreground))]">{{ v.label }}</span>
                </button>
              </div>
            </div>

            <!-- 实时渲染效果预览 -->
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.28)] p-3.5 space-y-1.5">
              <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">效果预览（示例数据）</div>
              <div class="rounded-xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--card))] p-3 space-y-1 shadow-2xs">
                <div class="text-sm font-semibold text-[hsl(var(--foreground))]">
                  {{ previewTitle || '（标题为空）' }}
                </div>
                <pre class="whitespace-pre-wrap break-words font-sans text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">{{ previewBody || '（正文为空）' }}</pre>
              </div>
            </div>
          </div>

          <!-- Footer -->
          <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-3.5 py-3 sm:px-5">
            <div class="flex items-center gap-2">
              <Button
                v-if="activePresetMeta"
                size="sm"
                variant="ghost"
                class="h-8 rounded-xl text-xs"
                @click="resetEditorToDefault"
              >
                <RotateCcw class="mr-1 h-3.5 w-3.5" />
                恢复默认
              </Button>
              <Button
                size="sm"
                variant="outline"
                class="h-8 rounded-xl text-xs"
                :disabled="!canWriteNotify || testingEventKey === editorState.key"
                @click="sendTestForEvent(editorState.key)"
              >
                <Loader2 v-if="testingEventKey === editorState.key" class="mr-1 h-3.5 w-3.5 animate-spin" />
                <Send v-else class="mr-1 h-3.5 w-3.5" />
                发送测试
              </Button>
            </div>
            <div class="flex items-center gap-2">
              <Button size="sm" variant="outline" class="h-8 rounded-xl text-xs" @click="closeTemplateEditor">
                取消
              </Button>
              <Button size="sm" class="h-8 rounded-xl text-xs" :disabled="!canWriteNotify || savingTemplates" @click="saveEditorModal">
                <Loader2 v-if="savingTemplates" class="mr-1 h-3.5 w-3.5 animate-spin" />
                <Check v-else class="mr-1 h-3.5 w-3.5" />
                保存模板
              </Button>
            </div>
          </div>
        </div>
      </div>
      </Transition>
    </Teleport>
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
