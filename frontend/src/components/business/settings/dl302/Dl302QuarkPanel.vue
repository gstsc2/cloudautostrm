<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import {
  Save,
  BookOpen,
  ChevronDown,
  ChevronRight,
  Sparkles,
  CheckCircle2,
  AlertTriangle,
  Info,
  Route,
  SlidersHorizontal,
} from 'lucide-vue-next'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { useDl302Context } from './useDl302State'

const qualityLabels = { '4k': '4K', super: '超清', high: '高清', low: '流畅' }

const PAN123_TRANSPORT_OPTIONS: ReadonlyArray<{
  value: 'redirect' | 'wan_proxy' | 'proxy'
  label: string
  hint: string
}> = [
  {
    value: 'redirect',
    label: '302 直连（默认推荐 · 零服务器带宽）',
    hint: '播放器直接从 123 云盘读取影片，本机不转发视频。',
  },
  {
    value: 'wan_proxy',
    label: '仅外网服务端中转（异地/跨区兜底）',
    hint: '在家直连网盘，外出时由本机转发视频，适合上传带宽充足的用户。',
  },
  {
    value: 'proxy',
    label: '全局服务端中转（强兼容 · 占带宽）',
    hint: '在家和外出都由本机转发视频并缓存片头，会占用本机上传带宽。',
  },
]

const GUANGYA_TRANSPORT_OPTIONS: ReadonlyArray<{
  value: 'auto' | 'redirect' | 'proxy'
  label: string
  hint: string
}> = [
  {
    value: 'auto',
    label: '智能分流（推荐，优先直连网盘）',
    hint: '平时直连网盘。遇到限速或使用独立代理时，自动切换到本机中转加速。网盘提示请求过多时会自动降速。',
  },
  {
    value: 'redirect',
    label: '只直连网盘（适合带宽较小的服务器）',
    hint: '播放器直接从光鸭云盘读取影片，本机不转发视频。',
  },
  {
    value: 'proxy',
    label: '始终使用本机中转',
    hint: '本机同时读取多个视频片段来提速。网盘限制请求时会自动改为逐段读取。',
  },
]

const QUARK_MODE_CARDS: ReadonlyArray<{
  value: 'all_streaming' | 'wan_streaming' | 'download'
  title: string
  badge: string
  desc: string
}> = [
  {
    value: 'all_streaming',
    title: '内外网都用云端转码直连',
    badge: '最省心推荐',
    desc: '在家和外出都优先直连夸克或 UC 的转码视频，节省下载额度。',
  },
  {
    value: 'wan_streaming',
    title: '仅外网用云端转码直连',
    badge: '内网原盘',
    desc: '在家看原画，保留原始音轨。外出时直连转码视频，节省带宽。',
  },
  {
    value: 'download',
    title: '原画下载（无损）',
    badge: '杜比 / 原盘',
    desc: '内外网统一 100% 原始比特流，完整保留全景声 / 字幕与 .iso 原盘（会消耗下载额度）。',
  },
]

const {
  props,
  canWrite,
  configLoaded,
  showQuarkCompareTable,
  policySubTab,
  QUARK_PLAY_MODE_GUIDES,
  quarkComboDiagnostics,
  form,
  savingDl302,
  saveDl302,
} = useDl302Context()

function selectQuarkPlayMode(mode: 'all_streaming' | 'wan_streaming' | 'download') {
  if (!canWrite.value) return
  form.quark_play_mode = mode
  form.quark_wan_streaming_enabled = mode !== 'download'
}

const topology = useDriveTopologyMode()
const transportExpandedManual = ref(false)
const quarkExpandedManual = ref(false)
const quarkAdvancedExpanded = ref(false)

const activePan123Hint = computed(
  () => PAN123_TRANSPORT_OPTIONS.find((o) => o.value === form.pan123_transport)?.hint || PAN123_TRANSPORT_OPTIONS[0].hint,
)
const activeGuangyaHint = computed(
  () => GUANGYA_TRANSPORT_OPTIONS.find((o) => o.value === form.guangya_transport)?.hint || GUANGYA_TRANSPORT_OPTIONS[0].hint,
)

const transportExpanded = computed(
  () =>
    !topology.isReady.value ||
    topology.has123Account.value ||
    Boolean(topology.hasGuangyaAccount?.value) ||
    form.pan123_transport !== 'redirect' ||
    form.guangya_transport !== 'auto' ||
    transportExpandedManual.value,
)

const hasNonDefaultQuarkConfig = computed(
  () =>
    form.quark_play_mode !== 'download' ||
    form.quark_download_api !== 'auto' ||
    form.quark_intranet_transport !== 'auto' ||
    form.quark_lan_default_quality !== '4k' ||
    form.quark_wan_default_quality !== 'super' ||
    form.quark_streaming_fallback !== 'fallback_raw' ||
    form.quark_m3u8_policy !== 'auto',
)

const quarkExpanded = computed(
  () => !topology.isReady.value || topology.hasQuarkAccount.value || hasNonDefaultQuarkConfig.value || quarkExpandedManual.value,
)

const quarkModeLabel = computed(() => QUARK_PLAY_MODE_GUIDES[form.quark_play_mode]?.title || form.quark_play_mode)
const quarkApiLabel = computed(() => {
  if (form.quark_download_api === 'tv') return '仅电视端'
  if (form.quark_download_api === 'web') return '仅网页端'
  return '自动（TV 优先）'
})
const quarkTransportLabel = computed(() => {
  if (form.quark_intranet_transport === 'proxy') return '本机中转'
  if (form.quark_intranet_transport === 'redirect') return '只直连网盘'
  return '自动'
})
</script>

<template>
  <!-- 子区 2：网盘专属策略（紧凑 123/光鸭 302 传输兜底 + 夸克一键场景预设与可折叠高级微调） -->
  <div v-show="props.mode !== 'policy' || policySubTab === 'quark'" class="space-y-5">
    <!-- 卡片 1：网盘传输兜底（合并 123 与光鸭，默认 302 零带宽） -->
    <SettingCard
      v-if="transportExpanded"
      data-testid="drive-policy-123-card"
      title="网盘传输兜底（默认 302 直连）"
      description="对 /dl2/、:8097 透明反代与 /dav/ 统一生效；默认优先 302 直连网盘，仅在特殊网络或限速兜底时按需切换中转"
      :icon="Route"
    >
      <div class="grid gap-4 sm:grid-cols-2">
        <div class="space-y-1.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3.5">
          <div class="flex items-center justify-between gap-2">
            <label for="pan123-transport-select" class="text-xs font-semibold text-[hsl(var(--foreground))]">123 云盘</label>
            <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
              {{ form.pan123_transport === 'redirect' ? '直连网盘' : '本机中转' }}
            </span>
          </div>
          <select
            id="pan123-transport-select"
            v-model="form.pan123_transport"
            :disabled="!canWrite"
            class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
          >
            <option v-for="opt in PAN123_TRANSPORT_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ activePan123Hint }}</p>
        </div>

        <div class="space-y-1.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3.5">
          <div class="flex items-center justify-between gap-2">
            <label for="guangya-transport-select" class="text-xs font-semibold text-[hsl(var(--foreground))]">光鸭云盘</label>
            <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
              {{ form.guangya_transport === 'redirect' ? '直连网盘' : form.guangya_transport === 'proxy' ? '本机中转' : '智能分流' }}
            </span>
          </div>
          <select
            id="guangya-transport-select"
            v-model="form.guangya_transport"
            :disabled="!canWrite"
            class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
          >
            <option v-for="opt in GUANGYA_TRANSPORT_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ activeGuangyaHint }}</p>
        </div>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
          <Save class="mr-1 h-4 w-4" />
          {{ savingDl302 ? '保存中...' : '保存传输兜底策略' }}
        </Button>
      </template>
    </SettingCard>

    <div
      v-else
      data-testid="drive-policy-123-collapsed"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="transportExpandedManual = true"
      >
        <div class="flex flex-wrap items-center gap-2">
          <Route class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span class="font-semibold text-[hsl(var(--foreground))]">网盘传输兜底（123 / 光鸭）</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
            默认：123 云盘直连 · 光鸭智能分流（未接入相关账号，点击按需展开）
          </span>
        </div>
        <ChevronRight class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
      </button>
    </div>

    <!-- 卡片 2：夸克 / UC 播放策略（3 种播放模式 1:1 高亮直选，6 项极客参数默认折叠） -->
    <SettingCard
      v-if="quarkExpanded"
      data-testid="drive-policy-quark-card"
      title="夸克 / UC 播放策略"
      description="直接点选下方 3 种播放模式之一并保存即可；需要细调清晰度、TV/网页接口或 HLS 兼容时再展开高级参数"
      :icon="Sparkles"
    >
      <template #actions>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
          @click="showQuarkCompareTable = !showQuarkCompareTable"
        >
          <BookOpen class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
          <span>{{ showQuarkCompareTable ? '收起对比表' : '模式对比表' }}</span>
          <ChevronDown class="h-3.5 w-3.5 transition-transform" :class="showQuarkCompareTable ? 'rotate-180' : ''" />
        </button>
      </template>

      <div class="space-y-3.5">
        <!-- 3 种播放模式 1:1 高亮单选卡（与模式对比表完全一致） -->
        <div class="grid gap-2.5 sm:grid-cols-3">
          <button
            v-for="modeOpt in QUARK_MODE_CARDS"
            :key="modeOpt.value"
            type="button"
            :data-testid="`quark-mode-card-${modeOpt.value}`"
            :aria-pressed="form.quark_play_mode === modeOpt.value"
            :disabled="!canWrite"
            class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-60"
            :class="
              form.quark_play_mode === modeOpt.value
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] hover:border-[hsl(var(--primary)/0.5)] hover:bg-[hsl(var(--muted)/0.45)]'
            "
            @click="selectQuarkPlayMode(modeOpt.value)"
          >
            <div class="flex w-full items-center justify-between gap-1">
              <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ modeOpt.title }}</span>
              <span
                class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                :class="
                  form.quark_play_mode === modeOpt.value
                    ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                    : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                "
              >
                {{ form.quark_play_mode === modeOpt.value ? '当前选中' : modeOpt.badge }}
              </span>
            </div>
            <p class="text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ modeOpt.desc }}</p>
          </button>
        </div>

        <!-- 当前生效摘要 + 体检提示 -->
        <div class="flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
          <span>当前生效：</span>
          <span class="rounded-md bg-[hsl(var(--muted))] px-2 py-0.5 font-medium text-[hsl(var(--foreground))]">{{ quarkModeLabel }}</span>
          <span v-if="form.quark_play_mode !== 'download'" class="rounded-md bg-[hsl(var(--muted))] px-2 py-0.5">
            画质 {{ form.quark_play_mode === 'all_streaming' ? `内网 ${qualityLabels[form.quark_lan_default_quality]} / ` : '' }}外网 {{ qualityLabels[form.quark_wan_default_quality] }}
          </span>
          <span class="rounded-md bg-[hsl(var(--muted))] px-2 py-0.5">接口 {{ quarkApiLabel }}</span>
          <span class="rounded-md bg-[hsl(var(--muted))] px-2 py-0.5">原画传输 {{ quarkTransportLabel }}</span>
        </div>

        <div v-if="quarkComboDiagnostics.length" class="space-y-1.5">
          <div
            v-for="(diag, idx) in quarkComboDiagnostics"
            :key="idx"
            class="flex items-start gap-2 rounded-lg border px-3 py-2 text-[11.5px] leading-relaxed"
            :class="
              diag.level === 'warn'
                ? 'border-amber-500/35 bg-amber-500/10 text-amber-800 dark:text-amber-300'
                : diag.level === 'info'
                  ? 'border-sky-500/30 bg-sky-500/10 text-sky-800 dark:text-sky-300'
                  : 'border-emerald-500/30 bg-emerald-500/10 text-emerald-800 dark:text-emerald-300'
            "
          >
            <AlertTriangle v-if="diag.level === 'warn'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <Info v-else-if="diag.level === 'info'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <CheckCircle2 v-else class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{{ diag.text }}</span>
          </div>
        </div>

        <!-- 可选折叠对比表 -->
        <div v-if="showQuarkCompareTable" class="overflow-x-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-2.5 text-[11px]">
          <table class="w-full min-w-[540px] border-collapse text-left">
            <thead>
              <tr class="border-b border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]">
                <th class="py-1.5 pr-2 font-medium">模式</th>
                <th class="px-2 py-1.5 font-medium">下载额度</th>
                <th class="px-2 py-1.5 font-medium">NAS 带宽</th>
                <th class="px-2 py-1.5 font-medium">画质/音轨</th>
                <th class="pl-2 py-1.5 font-medium">最适合</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
              <tr>
                <td class="py-1.5 pr-2 font-semibold text-emerald-600 dark:text-emerald-400">内外网都用云端转码直连</td>
                <td class="px-2 py-1.5">几乎零消耗</td>
                <td class="px-2 py-1.5">直连网盘</td>
                <td class="px-2 py-1.5">4K/超清转码流</td>
                <td class="pl-2 py-1.5">日常追剧/防限速</td>
              </tr>
              <tr>
                <td class="py-1.5 pr-2 font-semibold text-sky-600 dark:text-sky-400">仅外网用云端转码直连</td>
                <td class="px-2 py-1.5">仅内网原画消耗</td>
                <td class="px-2 py-1.5">外网零占用</td>
                <td class="px-2 py-1.5">内网原盘 / 外网转码</td>
                <td class="pl-2 py-1.5">家庭原盘 + 外出追剧</td>
              </tr>
              <tr>
                <td class="py-1.5 pr-2 font-semibold text-amber-600 dark:text-amber-400">原画下载（传统）</td>
                <td class="px-2 py-1.5">全额消耗（易限速）</td>
                <td class="px-2 py-1.5">网页端中转占用带宽</td>
                <td class="px-2 py-1.5">100% 原始比特流</td>
                <td class="pl-2 py-1.5">影音室 / .iso 原盘</td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- 默认折叠的高级参数微调（移除满屏大段优缺点文案） -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.16)] overflow-hidden">
          <button
            type="button"
            data-testid="quark-advanced-toggle"
            class="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
            @click="quarkAdvancedExpanded = !quarkAdvancedExpanded"
          >
            <span class="inline-flex items-center gap-1.5">
              <SlidersHorizontal class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
              <span>高级参数微调（清晰度 · TV/网页接口 · HLS 与传输兜底）</span>
            </span>
            <ChevronDown class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))] transition-transform" :class="quarkAdvancedExpanded ? 'rotate-180' : ''" />
          </button>

          <div v-if="quarkAdvancedExpanded" class="space-y-3 border-t border-[hsl(var(--border))] p-3.5">
            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">原画播放链接获取方式</label>
                <select
                  v-model="form.quark_download_api"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="auto">自动（优先电视端，失效时用网页端）</option>
                  <option value="tv">仅电视端（直连网盘）</option>
                  <option value="web">仅网页端（需本机中转）</option>
                </select>
              </div>

              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">原画下载传输策略</label>
                <select
                  v-model="form.quark_intranet_transport"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="auto">自动（电视端直连，网页端中转）</option>
                  <option value="proxy">本机中转</option>
                  <option value="redirect">只直连网盘</option>
                </select>
              </div>

              <div v-if="form.quark_play_mode === 'all_streaming'">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">内网默认清晰度</label>
                <select
                  v-model="form.quark_lan_default_quality"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="4k">4K 优先（无则降超清）</option>
                  <option value="super">超清</option>
                  <option value="high">高清</option>
                  <option value="low">流畅</option>
                </select>
              </div>

              <div v-if="form.quark_play_mode !== 'download'">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">外网默认清晰度</label>
                <select
                  v-model="form.quark_wan_default_quality"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="4k">4K 优先</option>
                  <option value="super">超清（推荐）</option>
                  <option value="high">高清</option>
                  <option value="low">流畅</option>
                </select>
              </div>

              <div v-if="form.quark_play_mode !== 'download'">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">无转码流兜底策略</label>
                <select
                  v-model="form.quark_streaming_fallback"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="fallback_raw">自动降级原画（兼容 .iso / 新片）</option>
                  <option value="strict">严格仅转码（零下载额度消耗）</option>
                </select>
              </div>

              <div v-if="form.quark_play_mode !== 'download'">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">HLS (.m3u8) 兼容策略</label>
                <select
                  v-model="form.quark_m3u8_policy"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="auto">自动（渐进式容器优先非 m3u8）</option>
                  <option value="allow">允许返回 .m3u8 转码流</option>
                  <option value="fallback_raw">遇 .m3u8 强制回退 TV/Web 原画</option>
                </select>
              </div>
            </div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              单次播放仍可在 URL 末尾追加 <code>?q=4k|super|high|low|raw</code> 临时强制切换画质。
            </p>
          </div>
        </div>
      </div>

      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
          <Save class="mr-1 h-4 w-4" />
          {{ savingDl302 ? '保存中...' : '保存夸克播放策略' }}
        </Button>
      </template>
    </SettingCard>

    <div
      v-else
      data-testid="drive-policy-quark-collapsed"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="quarkExpandedManual = true"
      >
        <div class="flex flex-wrap items-center gap-2">
          <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span class="font-semibold text-[hsl(var(--foreground))]">夸克 / UC 播放策略</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
            当前未接入夸克 / UC 账号，点击按需展开
          </span>
        </div>
        <ChevronRight class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
      </button>
    </div>
  </div>
</template>
