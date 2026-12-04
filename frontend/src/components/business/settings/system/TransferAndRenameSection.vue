<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Check,
  ChevronDown,
  Clapperboard,
  FolderTree,
  Loader2,
  Save,
  SlidersHorizontal,
  Sparkles,
  Wand2,
} from 'lucide-vue-next'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import IdentifyWordsSection from '@/components/business/settings/system/IdentifyWordsSection.vue'
import MagicRegexSection from '@/components/business/settings/system/MagicRegexSection.vue'
import {
  fetchEpisodeMode,
  fetchNamingCenterAdvanced,
  updateEpisodeMode,
  updateNamingCenterAdvanced,
} from '@/api/monitorOrganize'
import { useTMDBConfigQuery } from '@/hooks/queries/settings'
import { usePatchTMDBConfigMutation } from '@/hooks/mutations/settings'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { VarietyEpisodeMode, VarietyExtraPolicy } from '@/types/monitorOrganize'

const route = useRoute()
const router = useRouter()
const { toast } = useToast()

type CenterTab = 'identify_words' | 'naming_style' | 'specials_policy'

function resolveInitialTab(): CenterTab {
  const s = String(route.query.sub || '')
  if (s === 'naming_style') return 'naming_style'
  if (s === 'specials_policy') return 'specials_policy'
  if (s === 'magic_regex') return 'specials_policy'
  return 'identify_words'
}

const activeTab = ref<CenterTab>(resolveInitialTab())
const showLegacyRegex = ref(route.query.sub === 'magic_regex')

watch(
  () => route.query.sub,
  (val) => {
    if (val === 'naming_style') activeTab.value = 'naming_style'
    else if (val === 'specials_policy') activeTab.value = 'specials_policy'
    else if (val === 'magic_regex') {
      activeTab.value = 'specials_policy'
      showLegacyRegex.value = true
    } else if (val === 'identify_words') activeTab.value = 'identify_words'
  },
)

function switchTab(tab: CenterTab) {
  activeTab.value = tab
  void router.replace({
    path: '/settings',
    query: { ...route.query, section: 'magic_regex', sub: tab },
  })
}

// ---------------------------------------------------------------- Step 2: 输出命名风格（实时联动 TMDB 模板）
const { data: tmdbData } = useTMDBConfigQuery()
const tmdbMutation = usePatchTMDBConfigMutation()

const namingForm = reactive({
  preset: 'standard' as 'standard' | 'multi_version' | 'custom',
  tvTemplate: '{title}.S{season}E{episode}{ext}',
  movieTemplate: '{title_dot}.{year}{ext}',
})

const TEMPLATE_CHIPS = [
  { token: '{title}', label: '片名' },
  { token: '{year}', label: '年份' },
  { token: '{season}', label: '季号' },
  { token: '{episode}', label: '集号' },
  { token: '{media_tags}', label: '自动画质合集' },
  { token: '{screen_size}', label: '分辨率' },
  { token: '{hdr}', label: 'HDR/DV' },
  { token: '{fps}', label: '帧率' },
  { token: '{video_codec}', label: '编码' },
  { token: '{ext}', label: '后缀' },
]

watch(
  tmdbData,
  (d) => {
    if (!d) return
    namingForm.tvTemplate = d.guessit_tmdb_tv_rename_template || '{title}.S{season}E{episode}{ext}'
    namingForm.movieTemplate = d.guessit_tmdb_movie_rename_template || '{title_dot}.{year}{ext}'
    if (namingForm.tvTemplate.includes('{media_tags}')) {
      namingForm.preset = 'multi_version'
    } else if (
      namingForm.tvTemplate === '{title}.S{season}E{episode}{ext}'
      && namingForm.movieTemplate === '{title_dot}.{year}{ext}'
    ) {
      namingForm.preset = 'standard'
    } else {
      namingForm.preset = 'custom'
    }
  },
  { immediate: true },
)

function pickNamingStyle(preset: 'standard' | 'multi_version' | 'custom') {
  namingForm.preset = preset
  if (preset === 'standard') {
    namingForm.tvTemplate = '{title}.S{season}E{episode}{ext}'
    namingForm.movieTemplate = '{title_dot}.{year}{ext}'
  } else if (preset === 'multi_version') {
    namingForm.tvTemplate = '{title}.S{season}E{episode}.{media_tags}{ext}'
    namingForm.movieTemplate = '{title_dot}.{year}.{media_tags}{ext}'
  }
}

function appendChip(field: 'tvTemplate' | 'movieTemplate', token: string) {
  namingForm.preset = 'custom'
  const cur = namingForm[field]
  if (cur.includes('{ext}') && token !== '{ext}') {
    namingForm[field] = cur.replace('{ext}', `.${token}{ext}`)
  } else {
    namingForm[field] = `${cur}${token}`
  }
}

function renderSample(tpl: string, vars: Record<string, string>): string {
  let out = tpl
  for (const [k, v] of Object.entries(vars)) {
    out = out.split(`{${k}}`).join(v)
  }
  return out.replace(/\.{2,}/g, '.').replace(/\s+/g, ' ').trim()
}

const livePreviews = computed(() => {
  const movieSample = renderSample(namingForm.movieTemplate || '{title_dot}.{year}{ext}', {
    title: '沙丘2',
    title_dot: '沙丘2',
    year: '2024',
    media_tags: '2160p.WEB-DL.DV.HDR10.H265.Atmos',
    screen_size: '2160p',
    hdr: 'DV.HDR10',
    fps: '60fps',
    video_codec: 'H265',
    ext: '.mkv',
  })
  const tvSample = renderSample(namingForm.tvTemplate || '{title}.S{season}E{episode}{ext}', {
    title: '庆余年',
    title_dot: '庆余年',
    year: '2019',
    season: '02',
    episode: '03',
    media_tags: '2160p.WEB-DL.HDR.60fps.H265',
    screen_size: '2160p',
    hdr: 'HDR',
    fps: '60fps',
    video_codec: 'H265',
    ext: '.mkv',
  })
  const varietyEp = policyForm.varietyMode === 'slot' ? '0401' : '04'
  const varietyBase = renderSample(namingForm.tvTemplate || '{title}.S{season}E{episode}{ext}', {
    title: '后会友期',
    title_dot: '后会友期',
    year: '2026',
    season: '01',
    episode: varietyEp,
    media_tags: '2160p.H265',
    screen_size: '2160p',
    hdr: '',
    fps: '',
    video_codec: 'H265',
    ext: '',
  })
  return [
    { label: '电影示例', path: `电影/华语与外语/沙丘2 (2024)/${movieSample}` },
    { label: '剧集示例', path: `剧集/国产剧/庆余年 (2019)/Season 02/${tvSample}` },
    { label: '综艺分版示例', path: `剧集/综艺/后会友期 (2026)/Season 01/${varietyBase} - 上 抢鲜版.mp4` },
  ]
})

const savingStyle = ref(false)
async function saveNamingStyle() {
  savingStyle.value = true
  try {
    await new Promise<void>((resolve, reject) => {
      tmdbMutation.mutate(
        {
          guessit_tmdb_tv_rename_template: namingForm.tvTemplate.trim() || null,
          guessit_tmdb_movie_rename_template: namingForm.movieTemplate.trim() || null,
        },
        { onSuccess: () => resolve(), onError: (err) => reject(err) },
      )
    })
    await updateNamingCenterAdvanced({ naming_style_preset: namingForm.preset })
    toast.success('全站输出命名风格已保存（追剧转存与监控整理立即同步生效）')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存输出命名风格失败'))
  } finally {
    savingStyle.value = false
  }
}

// ---------------------------------------------------------------- Step 3: 分版与特别篇策略
const loadingPolicy = ref(false)
const savingPolicy = ref(false)
const policyForm = reactive({
  varietyMode: 'per_period' as VarietyEpisodeMode,
  varietyExtraPolicy: 'same_season' as VarietyExtraPolicy,
  varietyExtraKeywordsText: '',
  tvSpecialPolicy: 'season00' as 'season00' | 'same_season' | 'exclude',
  allowHdrCoexist: false,
  restoreDisguisedIso: false,
})

async function loadPolicies() {
  loadingPolicy.value = true
  try {
    const [ep, adv] = await Promise.all([fetchEpisodeMode(), fetchNamingCenterAdvanced()])
    policyForm.varietyMode = (ep.mode || 'per_period') as VarietyEpisodeMode
    policyForm.varietyExtraPolicy = (ep.extra_policy || 'same_season') as VarietyExtraPolicy
    policyForm.varietyExtraKeywordsText = (ep.extra_keywords || []).join(', ')
    policyForm.tvSpecialPolicy = adv.tv_special_policy || 'season00'
    policyForm.allowHdrCoexist = Boolean(adv.allow_hdr_variants_coexist)
    policyForm.restoreDisguisedIso = Boolean(adv.restore_disguised_iso)
    if (adv.naming_style_preset) {
      namingForm.preset = adv.naming_style_preset
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载分版与特别篇策略失败'))
  } finally {
    loadingPolicy.value = false
  }
}

async function savePolicies() {
  savingPolicy.value = true
  try {
    const kws = policyForm.varietyExtraKeywordsText
      .split(/[,，\n]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    await Promise.all([
      updateEpisodeMode({
        mode: policyForm.varietyMode,
        extra_policy: policyForm.varietyExtraPolicy,
        extra_keywords: kws,
      }),
      updateNamingCenterAdvanced({
        tv_special_policy: policyForm.tvSpecialPolicy,
        allow_hdr_variants_coexist: policyForm.allowHdrCoexist,
        restore_disguised_iso: policyForm.restoreDisguisedIso,
      }),
    ])
    toast.success('分版与特别篇策略已保存（追剧与整理同步生效）')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存分版策略失败'))
  } finally {
    savingPolicy.value = false
  }
}

onMounted(() => void loadPolicies())
</script>

<template>
  <div class="space-y-4">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">识别与命名中心</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        全站统一配置片名纠正词表、电影/剧集输出命名模板，以及综艺槽位与特别篇（Season 00）归类策略；追剧转存、监控整理与手动整理共用本套规则。
      </p>
    </div>
    <!-- 统一 3 步顶栏 -->
    <div class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.7)] px-4 py-2.5 text-xs">
      <div class="inline-flex flex-wrap items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.7)] p-1">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
          :class="activeTab === 'identify_words' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="switchTab('identify_words')"
        >
          <Sparkles class="h-3.5 w-3.5" />
          <span>1. 片名纠正 & 试认</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
          :class="activeTab === 'naming_style' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="switchTab('naming_style')"
        >
          <Wand2 class="h-3.5 w-3.5" />
          <span>2. 输出命名风格</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
          :class="activeTab === 'specials_policy' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="switchTab('specials_policy')"
        >
          <SlidersHorizontal class="h-3.5 w-3.5" />
          <span>3. 分版与特别篇</span>
        </button>
      </div>

      <div class="flex flex-wrap items-center gap-3">
        <button
          type="button"
          class="inline-flex items-center gap-1 font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:underline cursor-pointer"
          @click="router.replace({ path: '/settings', query: { section: 'tmdb' } })"
        >
          <Clapperboard class="h-3.5 w-3.5" />
          <span>TMDB 密钥</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:underline cursor-pointer"
          @click="router.push('/tasks/monitor-organize?tab=rules')"
        >
          <FolderTree class="h-3.5 w-3.5" />
          <span>二级分类规则</span>
        </button>
      </div>
    </div>

    <!-- Step 1: 片名纠正 + 试认沙盒 -->
    <IdentifyWordsSection v-if="activeTab === 'identify_words'" />

    <!-- Step 2: 输出命名风格（3 张人话卡片 + 3 条实时中文预览） -->
    <div v-else-if="activeTab === 'naming_style'" class="space-y-4">
      <div class="glass-panel p-4 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">全站输出命名风格（追剧转存与监控整理共享）</h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              一次设定，全站通用；无需再分别配置追剧模板和整理模板。单文件最长自动安全截断在 220 字节以内。
            </p>
          </div>
          <Button size="sm" class="h-8 gap-1 text-xs" :disabled="savingStyle" @click="saveNamingStyle">
            <Loader2 v-if="savingStyle" class="h-3.5 w-3.5 animate-spin" />
            <Save v-else class="h-3.5 w-3.5" />
            保存命名风格
          </Button>
        </div>

        <!-- 3 张人话风格卡 -->
        <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
          <button
            type="button"
            class="rounded-xl border p-3.5 text-left transition cursor-pointer"
            :class="namingForm.preset === 'standard' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] hover:border-[hsl(var(--primary)/0.5)]'"
            @click="pickNamingStyle('standard')"
          >
            <div class="flex items-center justify-between">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">标准简洁</span>
              <Badge variant="outline" class="text-[10px]">Emby 推荐</Badge>
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              干净利落，只保留片名、年份与标准季集号，最适合绝大多数家庭媒体库。
            </p>
            <div class="mt-2 font-mono text-[11px] text-[hsl(var(--primary))]">庆余年.S02E03.mkv</div>
          </button>

          <button
            type="button"
            class="rounded-xl border p-3.5 text-left transition cursor-pointer"
            :class="namingForm.preset === 'multi_version' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] hover:border-[hsl(var(--primary)/0.5)]'"
            @click="pickNamingStyle('multi_version')"
          >
            <div class="flex items-center justify-between">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">多版本留画质</span>
              <Badge variant="outline" class="text-[10px]">MP 风格推荐</Badge>
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              自动保留 4K / HDR / DV / 60fps / 编码 / 音轨标记，同集不同画质自动分开不撞名。
            </p>
            <div class="mt-2 font-mono text-[11px] text-[hsl(var(--primary))]">庆余年.S02E03.2160p.HDR.mkv</div>
          </button>

          <button
            type="button"
            class="rounded-xl border p-3.5 text-left transition cursor-pointer"
            :class="namingForm.preset === 'custom' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] hover:border-[hsl(var(--primary)/0.5)]'"
            @click="pickNamingStyle('custom')"
          >
            <div class="flex items-center justify-between">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">自定义模板</span>
              <Check v-if="namingForm.preset === 'custom'" class="h-4 w-4 text-[hsl(var(--primary))]" />
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              点击下方变量胶囊自由拼接模板，下方 3 条真实中文示例实时预览。
            </p>
            <div class="mt-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">自由组合变量</div>
          </button>
        </div>

        <!-- 模板编辑区 + 变量胶囊 -->
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div class="space-y-1.5">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">剧集 / 动漫 / 综艺模板</label>
            <Input v-model="namingForm.tvTemplate" class="font-mono text-xs" @input="namingForm.preset = 'custom'" />
            <div class="flex flex-wrap gap-1">
              <button
                v-for="chip in TEMPLATE_CHIPS"
                :key="`tv-${chip.token}`"
                type="button"
                class="rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-1.5 py-0.5 text-[10px] hover:border-[hsl(var(--primary))] cursor-pointer"
                @click="appendChip('tvTemplate', chip.token)"
              >
                + {{ chip.label }}
              </button>
            </div>
          </div>

          <div class="space-y-1.5">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">电影模板</label>
            <Input v-model="namingForm.movieTemplate" class="font-mono text-xs" @input="namingForm.preset = 'custom'" />
            <div class="flex flex-wrap gap-1">
              <button
                v-for="chip in TEMPLATE_CHIPS.filter((c) => c.token !== '{season}' && c.token !== '{episode}')"
                :key="`mv-${chip.token}`"
                type="button"
                class="rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-1.5 py-0.5 text-[10px] hover:border-[hsl(var(--primary))] cursor-pointer"
                @click="appendChip('movieTemplate', chip.token)"
              >
                + {{ chip.label }}
              </button>
            </div>
          </div>
        </div>

        <!-- 3 条实时中文示例预览 -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3.5 space-y-2">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">实时中文输出预览（电影 / 剧集 / 综艺分版）</div>
          <div v-for="sample in livePreviews" :key="sample.label" class="flex flex-wrap items-center gap-2 text-xs">
            <Badge variant="outline" class="w-24 justify-center text-[10px]">{{ sample.label }}</Badge>
            <code class="font-mono text-[11px] text-emerald-700 dark:text-emerald-300 break-all">{{ sample.path }}</code>
          </div>
        </div>
      </div>
    </div>

    <!-- Step 3: 分版与特别篇策略 + 折叠的高级正则 -->
    <div v-else class="space-y-4">
      <div class="glass-panel p-4 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">分版与特别篇策略（综艺 · 剧集 · 动漫统一口径）</h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              普通剧集/动漫特别篇（OVA/SP/番外/前传/半集）与综艺上下期/加更/抢鲜/剧透版分治处理，互不串扰。
            </p>
          </div>
          <Button size="sm" class="h-8 gap-1 text-xs" :disabled="savingPolicy || loadingPolicy" @click="savePolicies">
            <Loader2 v-if="savingPolicy" class="h-3.5 w-3.5 animate-spin" />
            <Save v-else class="h-3.5 w-3.5" />
            保存策略
          </Button>
        </div>

        <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div class="rounded-xl border border-[hsl(var(--border))] p-3.5 space-y-2.5">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">综艺集号与加更/衍生版</div>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">综艺集号编号方式</span>
              <select
                v-model="policyForm.varietyMode"
                class="mt-1 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option value="per_period">按期数编集（第3期上/下 → S01E03 - 上 / 下，适合 Emby 合并）</option>
                <option value="slot">4 位槽位独立编集（先导 S01E0001，第3期上 S01E0301，第3期下 S01E0310）</option>
                <option value="per_file">按文件顺序递增（S01E01, S01E02...）</option>
              </select>
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">加更版 / 纯享版 / 剧透版 / 抢鲜版归属</span>
              <select
                v-model="policyForm.varietyExtraPolicy"
                class="mt-1 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option value="same_season">留在当季并保留版本后缀（默认，防覆盖）</option>
                <option value="season00">归入特别篇（Season 00）</option>
                <option value="exclude">自动排除不入库</option>
              </select>
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">附加衍生关键词（逗号分隔，已内置加更/纯享/剧透/抢鲜/陪看等）</span>
              <Input
                v-model="policyForm.varietyExtraKeywordsText"
                class="mt-1 h-8 text-xs"
                placeholder="如：VIP尊享, 未播花絮"
              />
            </label>
          </div>

          <div class="rounded-xl border border-[hsl(var(--border))] p-3.5 space-y-3">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">电视剧 / 动漫特别篇 & 兼容开关</div>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">OVA / OAD / SP / 番外 / 前传 / 半集（12.5）归属</span>
              <select
                v-model="policyForm.tvSpecialPolicy"
                class="mt-1 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option value="season00">归入 Season 00 特别篇目录（Emby / TMDB 标准推荐）</option>
                <option value="same_season">留在当季并在文件名末尾加特别篇后缀</option>
                <option value="exclude">仅保留正片，跳过特别篇</option>
              </select>
            </label>

            <div class="flex items-start justify-between gap-3 rounded-lg bg-[hsl(var(--muted)/0.35)] p-2.5">
              <div class="text-xs">
                <div class="font-medium text-[hsl(var(--foreground))]">允许杜比视界 DV / HDR10 / SDR 同集共存</div>
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">开启后同分辨率的 DV 与 SDR 不互洗，自动附加画质标签共存。</p>
              </div>
              <ToggleSwitch v-model="policyForm.allowHdrCoexist" />
            </div>

            <div class="flex items-start justify-between gap-3 rounded-lg bg-[hsl(var(--muted)/0.35)] p-2.5">
              <div class="text-xs">
                <div class="font-medium text-[hsl(var(--foreground))]">伪装 .iso 自动还原为真实封装后缀</div>
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">识别网盘防和谐把 MKV/MP4 改名为 .iso 的文件头，整理时恢复 .mkv/.mp4。</p>
              </div>
              <ToggleSwitch v-model="policyForm.restoreDisguisedIso" />
            </div>
          </div>
        </div>
      </div>

      <!-- 折叠收纳的高级正则（兼容老规则 $XXX） -->
      <div class="glass-panel overflow-hidden">
        <button
          type="button"
          class="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
          @click="showLegacyRegex = !showLegacyRegex"
        >
          <span class="inline-flex items-center gap-2">
            <Wand2 class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            高级正则规则（兼容老版本 $XXX 魔法变量，普通用户无需修改）
          </span>
          <ChevronDown class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform" :class="showLegacyRegex ? 'rotate-180' : ''" />
        </button>
        <div v-if="showLegacyRegex" class="border-t border-[hsl(var(--border))] p-4">
          <MagicRegexSection />
        </div>
      </div>
    </div>
  </div>
</template>
