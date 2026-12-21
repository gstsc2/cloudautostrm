<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQueryClient } from '@tanstack/vue-query'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  FolderSync,
  HardDrive,
  Loader2,
  Play,
  RefreshCw,
  ShieldCheck,
  Tv,
  XCircle,
} from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { fetchSystemOverview } from '@/api/dashboard'
import { fetchDL302Config, fetchDL302SupportedDrivers, generateDL302Strm } from '@/api/dl302'
import {
  fetchDl2ProbeSampleStrm,
  runDl2PlaybackProbe,
  type Dl2DiagnosticHint,
  type Dl2PlaybackProbeResult,
} from '@/api/dl2Probe'
import { fetchMediaTargets, fetchRemoteLibraries, testMediaTarget } from '@/api/mediaTargets'
import { useToast } from '@/composables/useToast'
import { useUiPreferences } from '@/composables/useUiPreferences'
import type { DL302Config, DL302SupportedAccount } from '@/types/dl302'
import type { MediaTargetItem } from '@/types/mediaTargets'

const props = defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'update:open', value: boolean): void
}>()

const router = useRouter()
const queryClient = useQueryClient()
const { toast } = useToast()
const { patchPrefs } = useUiPreferences()

type StepState = 'idle' | 'running' | 'ok' | 'warn' | 'error' | 'skipped'

const modalOpen = computed({
  get: () => props.open,
  set: (v: boolean) => emit('update:open', v),
})

const runningAll = ref(false)
const generatingStrm = ref(false)
let runSeq = 0

// Step 1: Drives
const step1State = ref<StepState>('idle')
const step1Message = ref('点击下方按钮开始逐项验证你的网盘、索引、媒体库与实播链路。')
const accounts = ref<DL302SupportedAccount[]>([])
const selectedAccountId = ref<number | null>(null)
const selectedAccount = computed(
  () => accounts.value.find((a) => a.account_id === selectedAccountId.value) ?? accounts.value[0] ?? null,
)

// Step 2: STRM & prefix
const step2State = ref<StepState>('idle')
const step2Message = ref('待检测本地小体积 .strm 索引与播放地址前缀。')
const strmConfig = ref<DL302Config | null>(null)
const sampleStrmPath = ref('')
const sampleStrmSource = ref('')
const strmPrefixWarning = ref('')

// Step 3: Media server & directory mapping
const step3State = ref<StepState>('idle')
const step3Message = ref('待核对 Emby / Jellyfin / 飞牛影视连通性与目录映射。')
const mediaTargets = ref<MediaTargetItem[]>([])
const mappingWarning = ref('')
const librarySummary = ref('')

// Step 4: Real server-side resolve + upstream first-byte probe
const step4State = ref<StepState>('idle')
const step4Message = ref('待对样片执行服务端换链与上游首包验证。')
const probeResult = ref<Dl2PlaybackProbeResult | null>(null)
const probeErrorText = ref('')

const resolveElapsedMs = computed<number | null>(() => {
  const s3 = probeResult.value?.stage3_resolve
  if (s3 && typeof s3.elapsed_ms === 'number') return Math.round(s3.elapsed_ms)
  if (typeof probeResult.value?.elapsed_ms === 'number') return Math.round(probeResult.value.elapsed_ms)
  return null
})

const upstreamElapsedMs = computed<number | null>(() => {
  const s4 = probeResult.value?.stage4_upstream
  if (s4 && typeof s4.elapsed_ms === 'number') return Math.round(s4.elapsed_ms)
  return null
})

const upstreamHttpStatus = computed<number | null>(() => {
  const s4 = probeResult.value?.stage4_upstream
  if (s4 && typeof s4.http_status === 'number') return s4.http_status
  return null
})

const deliveryModeLabel = computed(() => {
  const s3 = probeResult.value?.stage3_resolve
  if (!s3) return ''
  const mode = String(s3.delivery_mode || s3.mode || '').toLowerCase()
  if (mode.includes('proxy') || s3.force_proxy) return '本机流式分片中转'
  return '302 网盘直连'
})

const actionableHints = computed<Dl2DiagnosticHint[]>(() => {
  const list = Array.isArray(probeResult.value?.hints) ? probeResult.value!.hints : []
  return list.slice(0, 4)
})

function goToAndClose(path: string) {
  modalOpen.value = false
  void router.push(path)
}

function inspectStrmPrefix(prefixRaw: string | null | undefined): string {
  const prefix = String(prefixRaw || '').trim()
  const currentOrigin = typeof window !== 'undefined' && window.location?.origin ? window.location.origin : 'http://你的NAS地址:端口'
  if (!prefix) {
    return `播放地址前缀为空，请填写打开本管理台时浏览器地址栏的地址（例如 ${currentOrigin}，端口与地址栏保持一致）。`
  }
  if (/127\.0\.0\.1|localhost/i.test(prefix)) {
    return `当前播放前缀为 ${prefix}，仅本机可用，电视、手机或另一容器内的 Emby 会连不上；请改为局域网地址（例如 ${currentOrigin}）。`
  }
  if (/:8097(\/|$)/.test(prefix)) {
    return `当前播放前缀误填了 8097 反代端口（${prefix}），请改为你浏览器打开本管理台的主服务地址与端口（如 ${currentOrigin}）。`
  }
  return ''
}

async function runStep1(seq: number): Promise<boolean> {
  step1State.value = 'running'
  step1Message.value = '正在检查已绑定网盘与登录状态...'
  try {
    const drivers = await fetchDL302SupportedDrivers()
    if (seq !== runSeq) return false
    const flat: DL302SupportedAccount[] = []
    for (const d of drivers || []) {
      for (const acc of d.accounts || []) {
        if (acc.enabled) flat.push(acc)
      }
    }
    accounts.value = flat
    if (flat.length === 0) {
      selectedAccountId.value = null
      step1State.value = 'error'
      step1Message.value = '还没有已启用的网盘账号，请先绑定至少 1 个网盘。'
      return false
    }
    if (!selectedAccountId.value || !flat.some((a) => a.account_id === selectedAccountId.value)) {
      const def = flat.find((a) => a.is_default) || flat[0]
      selectedAccountId.value = def.account_id
    }
    const cur = selectedAccount.value!
    if (cur.credential_mode === 'missing') {
      step1State.value = 'error'
      step1Message.value = `账号「${cur.account_name}」尚未完成登录或凭据缺失，请前往网盘账号页重新扫码/短信登录。`
      return false
    }
    if (!cur.strm_scan_base_path && !cur.cache_base_path && !cur.media_base_path) {
      step1State.value = 'warn'
      step1Message.value = `已检测到 ${flat.length} 个启用账号，但「${cur.account_name}」尚未设置影视目录路径，建议前往确认。`
      return true
    }
    step1State.value = 'ok'
    step1Message.value = `已就绪：共 ${flat.length} 个启用账号，当前选中「${cur.account_name}（${cur.drive_name}）」。`
    return true
  } catch (err: any) {
    if (seq !== runSeq) return false
    step1State.value = 'error'
    step1Message.value = `读取网盘列表失败：${String(err?.message || '请检查后端服务状态')}`
    return false
  }
}

async function runStep2(seq: number): Promise<boolean> {
  step2State.value = 'running'
  step2Message.value = '正在核对播放地址前缀并抽样本地小体积 .strm 索引...'
  strmPrefixWarning.value = ''
  try {
    const [cfg, sample] = await Promise.all([fetchDL302Config(), fetchDl2ProbeSampleStrm()])
    if (seq !== runSeq) return false
    strmConfig.value = cfg
    strmPrefixWarning.value = inspectStrmPrefix(cfg?.strm_prefix_url)
    sampleStrmSource.value = String(sample?.source || '')

    if (sample?.ok && sample.strm_rel_path) {
      if (!sampleStrmPath.value) sampleStrmPath.value = sample.strm_rel_path
      if (strmPrefixWarning.value) {
        step2State.value = 'warn'
        step2Message.value = `已找到样片索引（${sampleStrmPath.value}），但播放地址前缀存在风险，建议先核对。`
      } else {
        step2State.value = 'ok'
        step2Message.value = `已就绪：命中本地小体积 .strm 样片，播放前缀 ${cfg?.strm_prefix_url || '正常'}。`
      }
      return true
    }

    step2State.value = 'warn'
    step2Message.value = '本地 /strm 目录还没有可验证的 .strm 索引文件；你可以点下方按钮生成小体积索引（不改动网盘原片）。'
    return false
  } catch (err: any) {
    if (seq !== runSeq) return false
    step2State.value = 'error'
    step2Message.value = `检查 STRM 状态失败：${String(err?.message || '网络异常')}`
    return false
  }
}

async function runStep3(seq: number): Promise<boolean> {
  step3State.value = 'running'
  step3Message.value = '正在检测 Emby / Jellyfin / 飞牛影视连通性与目录映射...'
  mappingWarning.value = ''
  librarySummary.value = ''
  try {
    const allTargets = await fetchMediaTargets()
    if (seq !== runSeq) return false
    const enabledTargets = (allTargets || []).filter((t) => t.enabled)
    mediaTargets.value = enabledTargets

    if (enabledTargets.length === 0) {
      step3State.value = 'skipped'
      step3Message.value = '暂未绑定外部媒体库（可先跳过）：你可以直接用 VidHub / Infuse 挂载本机 /dav/ 播放，或随时关联 Emby / 飞牛影视。'
      return true
    }

    const target = enabledTargets[0]
    const testRes = await testMediaTarget(target.id)
    if (seq !== runSeq) return false

    if (!testRes?.ok) {
      step3State.value = 'error'
      step3Message.value = `媒体库「${target.name}」连接失败：${testRes?.message || '请核对地址与密钥'}`
      return false
    }

    let remoteLibCount = 0
    let remotePathCount = 0
    try {
      const libs = await fetchRemoteLibraries(target.id)
      if (seq === runSeq && libs?.ok && Array.isArray(libs.libraries)) {
        remoteLibCount = libs.libraries.length
        remotePathCount = libs.libraries.reduce((sum, l) => sum + (Array.isArray(l.paths) ? l.paths.length : 0), 0)
        librarySummary.value = `已读取 ${remoteLibCount} 个远程媒体库（共 ${remotePathCount} 条挂载路径）`
      }
    } catch {
      // 某些媒体库类型不支持枚举远程路径，以 testRes.mapping_warning 为准
    }

    const warn = String(testRes.mapping_warning || '').trim()
    if (warn) {
      mappingWarning.value = warn
      step3State.value = 'warn'
      step3Message.value = `媒体库「${target.name}」已连通，但检测到目录映射不匹配，Emby 可能扫不到新片。`
      return true
    }
    if (!String(target.path_prefix || '').trim() && target.kind === 'emby') {
      mappingWarning.value = `「${target.name}」的 Emby 容器内路径映射为空，如果 Emby 内路径不是默认 /strm，请前往补填对齐。`
      step3State.value = 'warn'
      step3Message.value = `媒体库「${target.name}」已连通，建议确认 Emby 路径映射是否一致。`
      return true
    }

    step3State.value = 'ok'
    step3Message.value = `媒体库「${target.name}」连通正常且目录映射核对通过${librarySummary.value ? `（${librarySummary.value}）` : ''}。`
    return true
  } catch (err: any) {
    if (seq !== runSeq) return false
    step3State.value = 'error'
    step3Message.value = `核对媒体库失败：${String(err?.message || '请检查媒体库地址或网络')}`
    return false
  }
}

async function runStep4(seq: number): Promise<boolean> {
  probeResult.value = null
  probeErrorText.value = ''
  const rel = sampleStrmPath.value.trim()
  if (!rel) {
    step4State.value = 'warn'
    step4Message.value = '请先在第 2 步生成或填写一条 .strm 相对路径，再执行实播验证。'
    return false
  }
  step4State.value = 'running'
  step4Message.value = '正在向服务端发起真实换链与上游首包验证...'
  try {
    const res = await runDl2PlaybackProbe({
      strm_rel_path: rel,
      nocache: true,
      probe_upstream: true,
    })
    if (seq !== runSeq) return false
    probeResult.value = res
    if (res.ok) {
      step4State.value = 'ok'
      step4Message.value = '服务端换链与上游首包均已验证可播！'
      void patchPrefs({ onboarding_probe_passed: true })
      void queryClient.invalidateQueries({ queryKey: ['overview'] })
      void fetchSystemOverview({ hours: 24, refresh: true }).catch(() => undefined)
      return true
    }
    step4State.value = 'error'
    const firstHint = res.hints?.[0]
    const stageErr =
      String(res.stage4_upstream?.error || res.stage3_resolve?.error || res.stage2_lookup?.error || res.stage1_input?.error || '').trim()
    probeErrorText.value = firstHint?.detail || stageErr || '未能完成换链或上游首包验证，请查看下方定位建议。'
    step4Message.value = firstHint?.title || '样片播放验证未通过，已定位可能原因。'
    return false
  } catch (err: any) {
    if (seq !== runSeq) return false
    step4State.value = 'error'
    probeErrorText.value = String(err?.response?.data?.message || err?.message || '请求超时或网络异常')
    step4Message.value = '调用播放验证接口失败。'
    return false
  }
}

async function runFullVerification() {
  if (runningAll.value) return
  runningAll.value = true
  const seq = ++runSeq
  try {
    const ok1 = await runStep1(seq)
    if (!ok1) {
      step2State.value = 'idle'
      step3State.value = 'idle'
      step4State.value = 'idle'
      return
    }
    const ok2 = await runStep2(seq)
    await runStep3(seq)
    if (ok2) {
      await runStep4(seq)
    } else {
      step4State.value = 'warn'
      step4Message.value = '等待第 2 步生成 .strm 样片后再执行实播验证。'
    }
  } finally {
    if (seq === runSeq) runningAll.value = false
  }
}

async function handleGenerateStrmSample() {
  if (generatingStrm.value) return
  generatingStrm.value = true
  try {
    await generateDL302Strm({ mode: 'auto', persist_prefix_if_empty: true })
    toast.success('已触发小体积 .strm 索引同步，正在重新抽样验证...')
    const seq = ++runSeq
    const ok2 = await runStep2(seq)
    if (ok2) {
      await runStep4(seq)
    }
  } catch (err: any) {
    toast.error(`生成索引失败：${String(err?.response?.data?.message || err?.message || '请前往 STRM 同步页检查')}`)
  } finally {
    generatingStrm.value = false
  }
}

async function handleReprobeOnly() {
  if (runningAll.value) return
  runningAll.value = true
  const seq = ++runSeq
  try {
    await runStep4(seq)
  } finally {
    if (seq === runSeq) runningAll.value = false
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      void runFullVerification()
    } else {
      runSeq += 1
    }
  },
)
</script>

<template>
  <BaseModal
    v-model:open="modalOpen"
    title="首次播通 · 4 步实测向导"
    subtitle="用一条真实样片走完「网盘 → 索引 → 媒体库映射 → 服务端换链/首包验证」，失败直接指路去修"
    :icon="Play"
    size="lg"
    z-class="z-[80]"
  >
    <div data-testid="first-play-wizard" class="space-y-4">
      <!-- 透明安全边界与基础版明牌说明（严格遵循诚实口径） -->
      <div
        data-testid="first-play-transparency-box"
        class="rounded-2xl border border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/55 p-3.5 text-xs leading-relaxed space-y-1.5"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />
          <span>开始前说清楚：向导边界与基础版实际能力</span>
        </div>
        <ul class="list-disc pl-4 space-y-1 text-[11.5px] text-[hsl(var(--muted-foreground))]">
          <li>
            <strong class="text-[hsl(var(--foreground))]">本向导不动网盘原片</strong>：仅校验或生成小体积
            <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 文本索引（单条约几十至几百字节），不会修改或删除你的原视频；整理搬运、回滚与删除均需在对应页面另行预览确认。
          </li>
          <li>
            <strong class="text-[hsl(var(--foreground))]">基础版真实限制</strong>：支持 10 大网盘且每种限绑 1 个账号；115 / 123 / 天翼 / 移动 139 / 阿里 / 光鸭 / 夸克电视端支持 302 直连，夸克网页 / UC / 迅雷 / 百度或提速场景走本机流式分片（基础版上限 8 路 / 300 Mbps，Pro 解锁同盘多号风控编排与 64 路）。
          </li>
          <li>
            <strong class="text-[hsl(var(--foreground))]">AI 助手费用说明</strong>：内置 AI 运维与识别工具对基础版开放，但需自备模型 API Key 或连本地 Ollama，模型调用费用由对应服务商计费。
          </li>
        </ul>
      </div>

      <!-- 4 步实测进度卡片 -->
      <div class="space-y-3">
        <!-- Step 1 -->
        <div
          data-testid="first-play-step-1"
          class="rounded-2xl border p-3.5 transition-colors"
          :class="step1State === 'ok'
            ? 'border-emerald-500/30 bg-emerald-500/[0.05]'
            : step1State === 'error'
              ? 'border-rose-500/35 bg-rose-500/[0.05]'
              : 'border-[var(--apple-hairline)] bg-[var(--apple-surface)]'"
        >
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="flex items-start gap-2.5 min-w-0">
              <Loader2 v-if="step1State === 'running'" class="mt-0.5 h-4 w-4 animate-spin text-[var(--apple-gold)] shrink-0" />
              <CheckCircle2 v-else-if="step1State === 'ok'" class="mt-0.5 h-4 w-4 text-emerald-500 shrink-0" />
              <XCircle v-else-if="step1State === 'error'" class="mt-0.5 h-4 w-4 text-rose-500 shrink-0" />
              <AlertTriangle v-else-if="step1State === 'warn'" class="mt-0.5 h-4 w-4 text-amber-500 shrink-0" />
              <HardDrive v-else class="mt-0.5 h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
              <div class="min-w-0">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">第 1 步 · 核对已绑定网盘与登录态</div>
                <p class="mt-0.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">{{ step1Message }}</p>
              </div>
            </div>
            <button
              v-if="step1State === 'error' || step1State === 'warn'"
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] px-2.5 py-1 text-[11px] font-medium text-[var(--apple-gold)] cursor-pointer"
              @click="goToAndClose('/drives')"
            >
              <span>去网盘账号核对</span>
              <ArrowRight class="h-3 w-3" />
            </button>
          </div>
          <div v-if="accounts.length > 1" class="mt-2.5 flex flex-wrap items-center gap-2 pl-6">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">当前核对账号：</label>
            <select
              v-model="selectedAccountId"
              class="rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2.5 py-1 text-xs text-[hsl(var(--foreground))]"
            >
              <option v-for="acc in accounts" :key="acc.account_id" :value="acc.account_id">
                {{ acc.account_name }}（{{ acc.drive_name }}）
              </option>
            </select>
          </div>
        </div>

        <!-- Step 2 -->
        <div
          data-testid="first-play-step-2"
          class="rounded-2xl border p-3.5 transition-colors"
          :class="step2State === 'ok'
            ? 'border-emerald-500/30 bg-emerald-500/[0.05]'
            : step2State === 'error'
              ? 'border-rose-500/35 bg-rose-500/[0.05]'
              : step2State === 'warn'
                ? 'border-amber-500/35 bg-amber-500/[0.05]'
                : 'border-[var(--apple-hairline)] bg-[var(--apple-surface)]'"
        >
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="flex items-start gap-2.5 min-w-0">
              <Loader2 v-if="step2State === 'running'" class="mt-0.5 h-4 w-4 animate-spin text-[var(--apple-gold)] shrink-0" />
              <CheckCircle2 v-else-if="step2State === 'ok'" class="mt-0.5 h-4 w-4 text-emerald-500 shrink-0" />
              <XCircle v-else-if="step2State === 'error'" class="mt-0.5 h-4 w-4 text-rose-500 shrink-0" />
              <AlertTriangle v-else-if="step2State === 'warn'" class="mt-0.5 h-4 w-4 text-amber-500 shrink-0" />
              <FolderSync v-else class="mt-0.5 h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
              <div class="min-w-0">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">第 2 步 · 校验小体积 .strm 样片与播放地址前缀</div>
                <p class="mt-0.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">{{ step2Message }}</p>
                <p v-if="strmPrefixWarning" class="mt-1 inline-flex items-start gap-1 text-[11.5px] font-medium text-amber-700 dark:text-amber-300">
                  <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>{{ strmPrefixWarning }}</span>
                </p>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <button
                v-if="!sampleStrmPath && step1State === 'ok'"
                type="button"
                :disabled="generatingStrm"
                class="inline-flex items-center gap-1 rounded-lg bg-[hsl(var(--primary))] px-2.5 py-1 text-[11px] font-semibold text-[hsl(var(--primary-foreground))] disabled:opacity-50 cursor-pointer"
                @click="handleGenerateStrmSample"
              >
                <Loader2 v-if="generatingStrm" class="h-3 w-3 animate-spin" />
                <span>生成测试 STRM 索引</span>
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                @click="goToAndClose(strmPrefixWarning ? '/drives/strm?sub=config' : '/drives/strm')"
              >
                <span>去 STRM 同步页</span>
                <ArrowRight class="h-3 w-3" />
              </button>
            </div>
          </div>

          <div class="mt-2.5 flex flex-wrap items-center gap-2 pl-6">
            <input
              v-model="sampleStrmPath"
              type="text"
              data-testid="first-play-strm-input"
              placeholder="自动抽样或手填 .strm 相对路径（例如 电视剧/庆余年/S01E01.strm）"
              class="min-w-[220px] flex-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2.5 py-1.5 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))]"
            />
            <button
              type="button"
              :disabled="runningAll || !sampleStrmPath.trim()"
              class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] disabled:opacity-50 cursor-pointer"
              @click="handleReprobeOnly"
            >
              <Play class="h-3 w-3" />
              <span>测这条样片</span>
            </button>
          </div>
        </div>

        <!-- Step 3 -->
        <div
          data-testid="first-play-step-3"
          class="rounded-2xl border p-3.5 transition-colors"
          :class="step3State === 'ok'
            ? 'border-emerald-500/30 bg-emerald-500/[0.05]'
            : step3State === 'error'
              ? 'border-rose-500/35 bg-rose-500/[0.05]'
              : step3State === 'warn'
                ? 'border-amber-500/35 bg-amber-500/[0.05]'
                : 'border-[var(--apple-hairline)] bg-[var(--apple-surface)]'"
        >
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="flex items-start gap-2.5 min-w-0">
              <Loader2 v-if="step3State === 'running'" class="mt-0.5 h-4 w-4 animate-spin text-[var(--apple-gold)] shrink-0" />
              <CheckCircle2 v-else-if="step3State === 'ok'" class="mt-0.5 h-4 w-4 text-emerald-500 shrink-0" />
              <XCircle v-else-if="step3State === 'error'" class="mt-0.5 h-4 w-4 text-rose-500 shrink-0" />
              <AlertTriangle v-else-if="step3State === 'warn'" class="mt-0.5 h-4 w-4 text-amber-500 shrink-0" />
              <Tv v-else class="mt-0.5 h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
              <div class="min-w-0">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">第 3 步 · 核对媒体库收录与目录映射（Emby / Jellyfin / 飞牛）</div>
                <p class="mt-0.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">{{ step3Message }}</p>
                <p
                  v-if="mappingWarning"
                  data-testid="first-play-mapping-warning"
                  class="mt-1 inline-flex items-start gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11.5px] font-medium text-amber-800 dark:text-amber-200"
                >
                  <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>检测到目录映射偏差：{{ mappingWarning }}</span>
                </p>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                @click="goToAndClose('/settings?section=media_library&sub=targets')"
              >
                <span>{{ step3State === 'skipped' ? '去关联媒体库' : '去核对媒体库映射' }}</span>
                <ArrowRight class="h-3 w-3" />
              </button>
              <button
                v-if="step3State === 'warn' || step3State === 'error'"
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] px-2.5 py-1 text-[11px] font-medium text-[var(--apple-gold)] cursor-pointer"
                @click="goToAndClose('/drives/strm?sub=reconcile')"
              >
                <span>去查三方路径对账</span>
                <ArrowRight class="h-3 w-3" />
              </button>
            </div>
          </div>
        </div>

        <!-- Step 4 -->
        <div
          data-testid="first-play-step-4"
          class="rounded-2xl border p-3.5 transition-colors"
          :class="step4State === 'ok'
            ? 'border-emerald-500/35 bg-emerald-500/[0.06]'
            : step4State === 'error'
              ? 'border-rose-500/35 bg-rose-500/[0.06]'
              : 'border-[var(--apple-hairline)] bg-[var(--apple-surface)]'"
        >
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="flex items-start gap-2.5 min-w-0">
              <Loader2 v-if="step4State === 'running'" class="mt-0.5 h-4 w-4 animate-spin text-[var(--apple-gold)] shrink-0" />
              <CheckCircle2 v-else-if="step4State === 'ok'" class="mt-0.5 h-4 w-4 text-emerald-500 shrink-0" />
              <XCircle v-else-if="step4State === 'error'" class="mt-0.5 h-4 w-4 text-rose-500 shrink-0" />
              <AlertTriangle v-else-if="step4State === 'warn'" class="mt-0.5 h-4 w-4 text-amber-500 shrink-0" />
              <Play v-else class="mt-0.5 h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
              <div class="min-w-0">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">第 4 步 · 服务端实播验证（换链耗时 &amp; 上游首包）</div>
                <p class="mt-0.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">{{ step4Message }}</p>
              </div>
            </div>
            <button
              v-if="step4State === 'error'"
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-rose-500/35 bg-rose-500/10 px-2.5 py-1 text-[11px] font-medium text-rose-700 dark:text-rose-300 cursor-pointer"
              @click="goToAndClose('/logs?tab=playback')"
            >
              <span>去看完整播放原因</span>
              <ArrowRight class="h-3 w-3" />
            </button>
          </div>

          <!-- 分项耗时与诚实首帧说明（绝不冒充首帧） -->
          <div v-if="step4State === 'ok'" data-testid="first-play-metrics" class="mt-3 space-y-2 pl-6">
            <div class="flex flex-wrap gap-2 text-[11.5px]">
              <span class="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 font-medium text-emerald-800 dark:text-emerald-200">
                换链耗时：<strong>{{ resolveElapsedMs !== null ? `${resolveElapsedMs} ms` : '已完成' }}</strong>
              </span>
              <span
                v-if="upstreamElapsedMs !== null || upstreamHttpStatus !== null"
                class="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 font-medium text-emerald-800 dark:text-emerald-200"
              >
                上游首包验证：<strong>{{ upstreamHttpStatus ? `HTTP ${upstreamHttpStatus}` : '通过' }}{{ upstreamElapsedMs !== null ? ` · ${upstreamElapsedMs} ms` : '' }}</strong>
              </span>
              <span v-if="deliveryModeLabel" class="rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2.5 py-1 text-[hsl(var(--foreground))]">
                实际方式：{{ deliveryModeLabel }}
              </span>
            </div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              提示：以上为服务端换链与上游首包实测耗时（不含播放器本地解码）；请在 Emby / 飞牛影视 / VidHub 点开这条样片确认画面第一帧正常出画。
            </p>
          </div>

          <!-- 失败精准原因 + 仅跳转由用户确认的修复入口 -->
          <div v-if="step4State === 'error'" class="mt-2.5 space-y-2 pl-6">
            <p v-if="probeErrorText" class="rounded-lg border border-rose-500/25 bg-rose-500/10 px-2.5 py-1.5 text-[11.5px] text-rose-700 dark:text-rose-200">
              {{ probeErrorText }}
            </p>
            <div v-if="actionableHints.length > 0" class="space-y-1.5">
              <div
                v-for="hint in actionableHints"
                :key="hint.code"
                class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-3 py-2 text-xs"
              >
                <div class="min-w-0">
                  <div class="font-semibold text-[hsl(var(--foreground))]">{{ hint.title }}</div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ hint.detail }}</div>
                </div>
                <button
                  v-if="hint.fix_route"
                  type="button"
                  class="inline-flex shrink-0 items-center gap-1 rounded-lg border border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] px-2.5 py-1 text-[11px] font-semibold text-[var(--apple-gold)] cursor-pointer"
                  @click="goToAndClose(hint.fix_route)"
                >
                  <span>{{ hint.fix_label || '前往核对修复' }}</span>
                  <ArrowRight class="h-3 w-3" />
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex w-full flex-wrap items-center justify-between gap-2">
        <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
          跳转修复按钮仅打开对应页面供你核对，不会擅自修改你的配置或原文件。
        </span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            :disabled="runningAll"
            data-testid="first-play-rerun-btn"
            class="inline-flex items-center gap-1.5 rounded-xl bg-[hsl(var(--primary))] px-3.5 py-1.5 text-xs font-semibold text-[hsl(var(--primary-foreground))] transition hover:opacity-90 disabled:opacity-50 cursor-pointer"
            @click="runFullVerification"
          >
            <Loader2 v-if="runningAll" class="h-3.5 w-3.5 animate-spin" />
            <RefreshCw v-else class="h-3.5 w-3.5" />
            <span>{{ runningAll ? '正在实测...' : '重新跑完 4 步' }}</span>
          </button>
          <button
            type="button"
            class="rounded-xl border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-3.5 py-1.5 text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[var(--apple-recessed)] cursor-pointer"
            @click="modalOpen = false"
          >
            关闭
          </button>
        </div>
      </div>
    </template>
  </BaseModal>
</template>
