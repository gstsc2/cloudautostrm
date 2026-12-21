<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQueryClient } from '@tanstack/vue-query'
import { Activity, AlertTriangle, ArrowRight, CheckCircle2, Info, Loader2, Play, RefreshCw, ShieldCheck, XCircle, Zap } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import {
  fetchDl2DiagnosticHints,
  fetchDl2ExtendedStats,
  runDl2PlaybackProbe,
  type Dl2DiagnosticHint,
  type Dl2ExtendedStats,
  type Dl2PlaybackProbeResult,
} from '@/api/dl2Probe'
import { fetchSystemOverview } from '@/api/dashboard'
import { http } from '@/api/http'
import { useToast } from '@/composables/useToast'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { extractErrorMessage } from '@/lib/driveAuth'
import { getDriveTypeLabel } from '@/utils/driveType'

const route = useRoute()
const router = useRouter()
const queryClient = useQueryClient()
const { toast } = useToast()
const { patchPrefs } = useUiPreferences()

const cardAnchorRef = ref<HTMLElement | null>(null)
const focusHighlighted = ref(false)
let focusHighlightTimer: ReturnType<typeof setTimeout> | null = null

const sampling = ref(false)
const sampleEmpty = ref(false)
const lastSampleSource = ref<string | null>(null)

const inputMode = ref<'url' | 'strm' | 'drive'>('url')
const targetUrl = ref('')
const strmRelPath = ref('')
const driveKey = ref('115')
const drivePath = ref('')
const userAgent = ref('Infuse/8.0 (iOS; cloudautostrm-probe)')
const probeUpstream = ref(true)
const nocache = ref(true)

const probing = ref(false)
const loadingMeta = ref(false)
const probeResult = ref<Dl2PlaybackProbeResult | null>(null)
let inputRevision = 0
watch(
  [inputMode, targetUrl, strmRelPath, driveKey, drivePath, userAgent, probeUpstream, nocache],
  () => {
    inputRevision++
    probeResult.value = null
  },
  { flush: 'sync' },
)

const probeLabels: Record<string, string> = {
  valid: '有效', mismatch: '不匹配', invalid: '无效', expired: '已过期', none: '无',
  not_required: '无需验证', not_applicable: '不适用', extra_unused: '未使用', unsigned_or_invalid: '未验证或已失效',
  redirect: '直连', '302': '直连', direct: '直连', proxy: '代理播放',
  drive_default: '网盘默认设置', query_override: '按播放链接指定的方式',
  head: '检查文件信息', range_fallback: '改用分段读取', blocked: '已拦截', error: '检查失败',
}
function probeLabel(value: unknown, fallback = '未知') {
  const text = String(value ?? '').trim()
  return probeLabels[text.toLowerCase()] || (/[\u4e00-\u9fff]/.test(text) ? text : fallback)
}
const transportReason = computed(() => probeLabel(probeResult.value?.stage3_resolve?.transport_reason, ''))
const probeMethod = computed(() => probeLabel(probeResult.value?.stage4_upstream?.probe_method, ''))
const upstreamStatus = computed(() => {
  const status = probeResult.value?.stage4_upstream?.http_status
  return Number(status) === 206 ? '206（分段试读正常）' : status ?? '未收到响应'
})
const probeDrives = ['115', '189', '139', '123', 'aliyun', 'quark', 'uc', 'guangya', 'baidu', 'xunlei', 'cas']
const driveAliases: Record<string, string> = { '189': '天翼云盘', '139': '移动云盘', '123': '123 盘', cas: '多源播放' }
function probeDrive(key: string) {
  return driveAliases[key] || getDriveTypeLabel(key)
}
const stats = ref<Dl2ExtendedStats | null>(null)
const hints = ref<Dl2DiagnosticHint[]>([])

const mergedHints = computed(() => {
  if (probeResult.value?.hints?.length) return probeResult.value.hints
  return hints.value
})

const hitRateText = computed(() => {
  const r = Number(stats.value?.hit_rate ?? 0)
  return `${(r * 100).toFixed(1)}%`
})

const proxyErrorsTotal = computed(() => {
  const pc = stats.value?.proxy_cache
  if (!pc) return 0
  return (pc.upstream_connect_errors || 0) + (pc.upstream_4xx || 0) + (pc.upstream_5xx || 0)
})

async function loadObservability() {
  loadingMeta.value = true
  try {
    const [s, h] = await Promise.all([
      fetchDl2ExtendedStats().catch(() => null),
      fetchDl2DiagnosticHints().catch(() => null),
    ])
    if (s) stats.value = s
    if (h?.hints) hints.value = h.hints
  } finally {
    loadingMeta.value = false
  }
}

async function handleRunProbe() {
  if (probing.value) return
  const payload: Record<string, any> = {
    user_agent: userAgent.value.trim() || 'cloudautostrm-probe/1.0',
    nocache: nocache.value,
    probe_upstream: probeUpstream.value,
  }
  if (inputMode.value === 'url') {
    if (!targetUrl.value.trim()) {
      toast.info('请输入完整的 /dl2/{drive}/{path} 播放地址')
      return
    }
    payload.url = targetUrl.value.trim()
  } else if (inputMode.value === 'strm') {
    if (!strmRelPath.value.trim()) {
      toast.info('请输入本地 STRM 相对路径（如 电影/xxx.strm）')
      return
    }
    payload.strm_rel_path = strmRelPath.value.trim()
  } else {
    if (!drivePath.value.trim()) {
      toast.info('请输入网盘内文件相对路径')
      return
    }
    payload.drive = driveKey.value
    payload.path = drivePath.value.trim()
  }

  const revision = inputRevision
  probeResult.value = null
  probing.value = true
  try {
    const res = await runDl2PlaybackProbe(payload)
    if (revision !== inputRevision) return
    probeResult.value = res
    if (res.ok) {
      toast.success(`播放链路探针通过（总耗时 ${res.elapsed_ms} ms）`)
      void patchPrefs({ onboarding_probe_passed: true })
      void queryClient.invalidateQueries({ queryKey: ['overview'] })
      void fetchSystemOverview({ hours: 24, refresh: true }).catch(() => undefined)
    } else {
      toast.error('播放链路探针检测到异常，请查看下方分阶段诊断与修复建议')
    }
    void loadObservability()
  } catch (err) {
    if (revision !== inputRevision) return
    toast.error(extractErrorMessage(err, '执行播放链路探针失败'))
  } finally {
    probing.value = false
  }
}

async function handleAutoSampleAndProbe() {
  if (sampling.value || probing.value) return
  sampling.value = true
  sampleEmpty.value = false
  try {
    const { data } = await http.get<{
      ok: boolean
      empty: boolean
      strm_rel_path: string | null
      source?: string
    }>('/dl2/probe/sample-strm')
    if (data?.empty || !data?.ok || !data?.strm_rel_path) {
      sampleEmpty.value = true
      lastSampleSource.value = 'empty'
      toast.info('当前库内暂无可测速的 .strm 文件，请先追剧入库或执行 STRM 生成')
      return
    }
    lastSampleSource.value = data.source || 'manifest'
    inputMode.value = 'strm'
    strmRelPath.value = data.strm_rel_path
    await handleRunProbe()
  } catch (err) {
    toast.error(extractErrorMessage(err, '抽样库内 .strm 文件失败'))
  } finally {
    sampling.value = false
  }
}

function triggerFocusHighlight() {
  void nextTick(() => {
    cardAnchorRef.value?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    focusHighlighted.value = true
    if (focusHighlightTimer) clearTimeout(focusHighlightTimer)
    focusHighlightTimer = setTimeout(() => {
      focusHighlighted.value = false
    }, 2000)
  })
}

watch(
  () => route.query.focus,
  (val) => {
    if (String(val || '').trim().toLowerCase() === 'probe') {
      triggerFocusHighlight()
    }
  },
)

onMounted(() => {
  void loadObservability()
  if (String(route.query.focus || '').trim().toLowerCase() === 'probe') {
    triggerFocusHighlight()
  }
})

onBeforeUnmount(() => {
  inputRevision++
  if (focusHighlightTimer) {
    clearTimeout(focusHighlightTimer)
    focusHighlightTimer = null
  }
})
</script>

<template>
  <div
    ref="cardAnchorRef"
    data-testid="dl2-playback-probe-card"
    class="rounded-2xl transition-all duration-300"
    :class="focusHighlighted ? 'ring-2 ring-[hsl(var(--cinema-gold))] shadow-[0_0_24px_hsl(var(--cinema-gold)/0.28)]' : ''"
  >
  <SettingCard
    title="302 播放链路一键测试与状态"
    description="模拟播放器完整测试一遍直链获取、缓存命中和网盘连通速度，方便快速排查播放卡顿或打不开的原因。"
    :icon="Activity"
  >
    <template #actions>
      <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="loadingMeta" @click="loadObservability">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loadingMeta }" />
        刷新状态
      </Button>
    </template>

    <div class="space-y-4 text-xs">
      <!-- 实时可观测指标条 -->
      <div v-if="stats" class="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">直链总命中率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-600 dark:text-emerald-400">
            {{ hitRateText }}
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            命中 {{ stats.hits ?? 0 }} / 未中 {{ stats.misses ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">短期失败缓存</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ stats.negative_cache?.size ?? 0 }} 条
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            拦截 {{ stats.negative_cache?.hits ?? 0 }} 次重复失效请求
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">获取直链 / 跳转耗时</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ stats.by_stage?.resolve_p95_ms ?? '—' }} / {{ stats.by_stage?.hop_p95_ms ?? '—' }} ms
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            总异常 {{ stats.errors_total ?? 0 }} 次
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">中转播放报错 / 刷链次数</div>
          <div
            class="mt-0.5 font-mono text-sm font-semibold"
            :class="proxyErrorsTotal > 0 ? 'text-amber-600 dark:text-amber-400' : 'text-[hsl(var(--foreground))]'"
          >
            {{ proxyErrorsTotal }} / {{ stats.proxy_cache?.refresh_retries ?? 0 }}
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            HEAD 回退 {{ stats.proxy_cache?.head_fallbacks ?? 0 }} 次
          </div>
        </div>
      </div>

      <!-- 一键自动抽样库内影片测速入口（v3.3.2 UX-INV-2） -->
      <div class="rounded-xl border border-[hsl(var(--cinema-gold)/0.4)] bg-[hsl(var(--cinema-gold)/0.07)] p-3 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="min-w-0">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">零配置自动抽样测速</div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
              快速抽样检查库中的一个播放文件，确认播放链接有效并能正常起播。
            </p>
          </div>
          <Button
            size="sm"
            class="h-8 shrink-0 text-xs"
            data-testid="auto-sample-probe-btn"
            :disabled="sampling || probing || sampleEmpty"
            @click="handleAutoSampleAndProbe"
          >
            <Loader2 v-if="sampling || probing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Zap v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ sampling ? '抽样中...' : '自动抽样库内影片一键测速' }}
          </Button>
        </div>
        <div
          v-if="sampleEmpty"
          data-testid="sample-strm-empty-state"
          class="rounded-lg border border-amber-500/35 bg-amber-500/10 p-2.5 text-[11px] text-amber-800 dark:text-amber-200 space-y-2"
        >
          <div>当前媒体库暂无 `.strm` 文件，请先添加追剧或为已有网盘影片生成 STRM 后再试。</div>
          <div class="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              class="h-7 px-2.5 text-[11px]"
              @click="router.push('/tasks')"
            >
              去添加第 1 部追剧（零链接自动搜源）
              <ArrowRight class="ml-1 h-3 w-3" />
            </Button>
            <Button
              size="sm"
              variant="outline"
              class="h-7 px-2.5 text-[11px]"
              @click="router.push('/drives/strm')"
            >
              已有网盘影片？去立即生成 STRM
            </Button>
            <button
              type="button"
              class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] underline cursor-pointer"
              @click="sampleEmpty = false"
            >
              重新检测
            </button>
          </div>
        </div>
      </div>

      <!-- 探针输入区 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3 space-y-2.5">
        <div class="flex flex-wrap items-center gap-1.5">
          <button
            v-for="tab in [
              { k: 'url', l: '/dl2/ 播放 URL' },
              { k: 'strm', l: '本地 .strm 相对路径' },
              { k: 'drive', l: '网盘 + 路径' },
            ]"
            :key="tab.k"
            type="button"
            class="rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
            :class="
              inputMode === tab.k
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                : 'bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="inputMode = tab.k as any"
          >
            {{ tab.l }}
          </button>
        </div>

        <div v-if="inputMode === 'url'">
          <Input
            v-model="targetUrl"
            placeholder="粘贴 .strm 里的完整地址，如 http://192.168.x.x:5115/dl2/115/电影/xxx.mkv?fid=...&sig=..."
            class="h-9 text-xs font-mono"
          />
        </div>
        <div v-else-if="inputMode === 'strm'">
          <Input
            v-model="strmRelPath"
            placeholder="相对 STRM 根目录的路径，如 电影/流浪地球2.strm"
            class="h-9 text-xs font-mono"
          />
        </div>
        <div v-else class="grid grid-cols-1 gap-2 sm:grid-cols-4">
          <select
            v-model="driveKey"
            class="h-9 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option v-for="key in probeDrives" :key="key" :value="key">{{ probeDrive(key) }}</option>
          </select>
          <Input
            v-model="drivePath"
            placeholder="网盘相对路径，如 电影/测试.mkv"
            class="h-9 text-xs font-mono sm:col-span-3"
          />
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input v-model="probeUpstream" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              试读文件开头，检查是否可播放
            </label>
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input v-model="nocache" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              绕过直链缓存实时解析
            </label>
          </div>
          <Button size="sm" class="h-8 text-xs" :disabled="probing" @click="handleRunProbe">
            <Loader2 v-if="probing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Play v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ probing ? '检查中…' : '检查播放' }}
          </Button>
        </div>
      </div>

      <!-- 探针分阶段结果 -->
      <div
        v-if="probeResult"
        class="rounded-xl border p-3 space-y-2.5"
        :class="
          probeResult.ok
            ? 'border-emerald-500/35 bg-emerald-500/5'
            : 'border-rose-500/35 bg-rose-500/5'
        "
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
            <CheckCircle2 v-if="probeResult.ok" class="h-4 w-4 text-emerald-500" />
            <XCircle v-else class="h-4 w-4 text-rose-500" />
            <span>{{ probeResult.ok ? '播放检查通过' : '播放检查发现异常' }}</span>
          </div>
          <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
            总耗时 {{ probeResult.elapsed_ms }} 毫秒
          </span>
        </div>

        <div class="grid gap-2 sm:grid-cols-3 text-[11px]">
          <div class="rounded-lg bg-[hsl(var(--background)/0.85)] p-2 border border-[hsl(var(--border)/0.7)]">
            <div class="font-semibold text-[hsl(var(--foreground))]">1. 检查播放地址</div>
            <div class="mt-1 space-y-0.5 text-[hsl(var(--muted-foreground))]">
              <div>驱动：{{ probeDrive(probeResult.stage1_input?.drive || probeResult.drive || '—') }}</div>
              <div>访问凭证：<b>{{ probeLabel(probeResult.stage1_input?.token_status) }}</b> · 文件标识：<b>{{ probeLabel(probeResult.stage1_input?.anchor_status) }}</b></div>
              <div v-if="probeResult.stage1_input?.error" class="text-rose-500">{{ probeResult.stage1_input.error }}</div>
            </div>
          </div>
          <div class="rounded-lg bg-[hsl(var(--background)/0.85)] p-2 border border-[hsl(var(--border)/0.7)]">
            <div class="font-semibold text-[hsl(var(--foreground))]">2. 获取播放链接</div>
            <div class="mt-1 space-y-0.5 text-[hsl(var(--muted-foreground))]">
              <template v-if="probeResult.stage3_resolve?.ok">
                <div>模式：<b>{{ probeLabel(probeResult.stage3_resolve.effective_transport) }}</b><span v-if="transportReason">（{{ transportReason }}）</span></div>
                <div>耗时：<b>{{ probeResult.stage3_resolve.resolve_ms }} 毫秒</b> / 跳转 {{ probeResult.stage3_resolve.hop_ms }} 毫秒</div>
                <div class="truncate">播放来源：{{ probeResult.stage3_resolve.upstream_host || '—' }}</div>
              </template>
              <div v-else class="text-rose-500">
                {{ probeResult.stage3_resolve?.error || '未执行' }}
              </div>
            </div>
          </div>
          <div class="rounded-lg bg-[hsl(var(--background)/0.85)] p-2 border border-[hsl(var(--border)/0.7)]">
            <div class="font-semibold text-[hsl(var(--foreground))]">3. 检查文件能否读取</div>
            <div class="mt-1 space-y-0.5 text-[hsl(var(--muted-foreground))]">
              <div v-if="probeResult.stage4_upstream?.skipped">已跳过文件试读</div>
              <template v-else>
                <div>
                  状态：<b :class="probeResult.stage4_upstream?.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-500'">
                    {{ upstreamStatus }}
                  </b>
                  <span v-if="probeMethod"> · {{ probeMethod }}</span>
                  <span v-if="probeResult.stage4_upstream?.latency_ms != null"> · {{ probeResult.stage4_upstream.latency_ms }} 毫秒</span>
                </div>
                <div class="truncate">
                  类型：{{ probeResult.stage4_upstream?.content_type || '—' }} · 分段读取：{{ probeResult.stage4_upstream?.accept_ranges === 'bytes' ? '支持' : probeResult.stage4_upstream?.accept_ranges === 'none' ? '不支持' : '未知' }}
                </div>
                <div v-if="probeResult.stage4_upstream?.error" class="text-rose-500">{{ probeResult.stage4_upstream.error }}</div>
              </template>
            </div>
          </div>
        </div>
      </div>

      <!-- 自诊断建议列表 -->
      <div v-if="mergedHints.length" class="space-y-1.5">
        <div class="flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
          <span>自诊断建议（{{ mergedHints.length }}）</span>
        </div>
        <div
          v-for="h in mergedHints"
          :key="h.code"
          class="flex flex-wrap items-start justify-between gap-2 rounded-xl border px-3 py-2 text-[11.5px]"
          :class="
            h.severity === 'error'
              ? 'border-rose-500/35 bg-rose-500/8 text-rose-700 dark:text-rose-300'
              : h.severity === 'warn'
                ? 'border-amber-500/35 bg-amber-500/8 text-amber-800 dark:text-amber-200'
                : 'border-sky-500/30 bg-sky-500/8 text-sky-800 dark:text-sky-200'
          "
        >
          <div class="flex min-w-0 flex-1 items-start gap-1.5">
            <AlertTriangle v-if="h.severity !== 'info'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <Info v-else class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <div class="min-w-0">
              <div class="font-semibold">{{ h.title }}</div>
              <div class="mt-0.5 opacity-90 leading-relaxed">{{ h.detail }}</div>
            </div>
          </div>
          <Button
            v-if="h.fix_route"
            size="sm"
            variant="outline"
            class="h-7 shrink-0 px-2.5 text-[11px]"
            @click="router.push(h.fix_route)"
          >
            {{ h.fix_label || '去修复' }} →
          </Button>
        </div>
      </div>

      <!-- 近期脱敏错误环形记录 -->
      <div v-if="stats?.recent_errors?.length" class="space-y-1">
        <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">近期直链异常记录（最新 {{ stats.recent_errors.length }} 条，已自动脱敏）</div>
        <div class="max-h-32 overflow-y-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] p-2 font-mono text-[10.5px] space-y-1">
          <div v-for="(err, idx) in stats.recent_errors.slice().reverse().slice(0, 8)" :key="idx" class="flex items-start justify-between gap-2">
            <span class="truncate text-rose-600 dark:text-rose-400">[{{ probeDrive(err.drive) }}] {{ err.detail }}</span>
            <span class="shrink-0 text-[hsl(var(--muted-foreground))]">{{ err.at?.slice(11, 19) }}</span>
          </div>
        </div>
      </div>
    </div>
  </SettingCard>
  </div>
</template>
