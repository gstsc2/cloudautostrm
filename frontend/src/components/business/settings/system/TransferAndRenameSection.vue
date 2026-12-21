<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQueryClient } from '@tanstack/vue-query'
import {
  Check,
  ChevronDown,
  Loader2,
  Pencil,
  Plus,
  RotateCcw,
  Save,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Wand2,
  X,
  Zap,
} from 'lucide-vue-next'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import DramaQualityPolicyPanel from '@/components/business/settings/system/DramaQualityPolicyPanel.vue'
import IdentifyWordsSection from '@/components/business/settings/system/IdentifyWordsSection.vue'
import MagicRegexSection from '@/components/business/settings/system/MagicRegexSection.vue'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import {
  fetchEpisodeMode,
  fetchNamingCenterAdvanced,
  updateEpisodeMode,
  updateNamingCenterAdvanced,
} from '@/api/monitorOrganize'
import { useMagicRegexRulesQuery, useTMDBConfigQuery } from '@/hooks/queries/settings'
import { usePatchTMDBConfigMutation } from '@/hooks/mutations/settings'
import { useToast } from '@/composables/useToast'
import { confirmSettingsReload, registerSettingsDirtyChecker } from '@/composables/useSettingsDirtyGuard'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'
import type { CustomNamingTemplate, VarietyEpisodeMode, VarietyExtraPolicy } from '@/types/monitorOrganize'

const route = useRoute()
const router = useRouter()
const queryClient = useQueryClient()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast, toasts } = useToast()

type CenterTab = 'identify_words' | 'naming_style' | 'specials_policy' | 'quality_policy'

const CENTER_TABS: SettingsSubRailItem[] = [
  { key: 'identify_words', label: '1. 片名纠正 & 试认', description: '自定义识别词表与实时试认', icon: Sparkles },
  { key: 'naming_style', label: '2. 输出命名风格', description: '电影 / 剧集与多版本命名模板', icon: Wand2 },
  { key: 'specials_policy', label: '3. 分版与特别篇', description: '综艺槽位与 S00 特别篇策略', icon: SlidersHorizontal },
  { key: 'quality_policy', label: '4. 画质等待与洗版', description: '高画质延迟窗口与自动洗版护栏', icon: Zap },
]

function resolveInitialTab(): CenterTab {
  const s = String(route.query.sub || '')
  if (s === 'naming_style') return 'naming_style'
  if (s === 'specials_policy') return 'specials_policy'
  if (s === 'quality_policy') return 'quality_policy'
  if (s === 'magic_regex') return 'specials_policy'
  return 'identify_words'
}

const activeTab = ref<CenterTab>(resolveInitialTab())
const showLegacyRegex = ref(route.query.sub === 'magic_regex')
const { data: legacyRegexData } = useMagicRegexRulesQuery()
const hasLegacyRegexData = computed(() =>
  (legacyRegexData.value?.rules || []).some((r) => !r.built_in || r.overridden),
)
const showLegacyRegexPanel = computed(
  () => route.query.sub === 'magic_regex' || hasLegacyRegexData.value,
)

watch(
  () => route.query.sub,
  (val) => {
    if (val === 'naming_style') activeTab.value = 'naming_style'
    else if (val === 'specials_policy') activeTab.value = 'specials_policy'
    else if (val === 'quality_policy') activeTab.value = 'quality_policy'
    else if (val === 'magic_regex') {
      activeTab.value = 'specials_policy'
      showLegacyRegex.value = true
    } else if (val === 'identify_words') activeTab.value = 'identify_words'
  },
)

function switchTab(tab: CenterTab) {
  void router.replace({
    path: '/settings',
    query: { ...route.query, section: 'magic_regex', sub: tab },
  })
}

// ---------------------------------------------------------------- Step 2: 输出命名风格（实时联动 TMDB 模板）
const { data: tmdbData } = useTMDBConfigQuery()
const tmdbMutation = usePatchTMDBConfigMutation()

const BUILTIN_TEMPLATES = {
  standard: {
    label: '标准简洁',
    tv: '{title}.S{season}E{episode}{ext}',
    movie: '{title_dot}.{year}{ext}',
  },
  multi_version: {
    label: '多版本留画质',
    tv: '{title}.S{season}E{episode}.{media_tags}{ext}',
    movie: '{title_dot}.{year}.{media_tags}{ext}',
  },
} as const

const namingForm = reactive({
  preset: 'standard' as 'standard' | 'multi_version' | 'custom',
  tvTemplate: BUILTIN_TEMPLATES.standard.tv as string,
  movieTemplate: BUILTIN_TEMPLATES.standard.movie as string,
  appendFolderTmdbId: false,
})

// 多套自定义命名模板（持久化于 naming-center/advanced JSON，零迁移）
const customTemplates = ref<CustomNamingTemplate[]>([])
const activeCustomTemplateId = ref<string | null>(null)
const creatingCustomTpl = ref(false)
const newCustomTplName = ref('')
const renamingTplId = ref<string | null>(null)
const renamingTplName = ref('')
const savingCustomList = ref(false)
const restoringStyle = ref(false)
const savedNaming = ref({ ...namingForm })
const savedTemplateId = ref<string | null>(null)
const namingDirty = computed(() =>
  activeCustomTemplateId.value !== savedTemplateId.value
  || JSON.stringify(namingForm) !== JSON.stringify(savedNaming.value),
)

// 首次加载期间也能输入，只用返回的设置填充还没改过的字段。
function applyUntouched<T extends object>(form: T, saved: T, loaded: T) {
  for (const key in loaded) {
    if (form[key] === saved[key]) form[key] = loaded[key]
  }
}

const TEMPLATE_CHIPS = [
  { token: '{title}', label: '片名' },
  { token: '{year}', label: '年份' },
  { token: '[tmdbid={tmdb_id}]', label: 'TMDB 编号' },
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
  (d, previous) => {
    if (!d || (previous && namingDirty.value) || restoringStyle.value) return
    const tvTemplate = d.guessit_tmdb_tv_rename_template || BUILTIN_TEMPLATES.standard.tv
    const movieTemplate = d.guessit_tmdb_movie_rename_template || BUILTIN_TEMPLATES.standard.movie
    const builtin = (['standard', 'multi_version'] as const).find(key =>
      tvTemplate === BUILTIN_TEMPLATES[key].tv && movieTemplate === BUILTIN_TEMPLATES[key].movie,
    )
    const loaded: typeof namingForm = {
      preset: savedTemplateId.value ? 'custom' : builtin ?? 'custom',
      tvTemplate,
      movieTemplate,
      appendFolderTmdbId: d.append_folder_tmdb_id === true,
    }
    applyUntouched(namingForm, savedNaming.value, loaded)
    savedNaming.value = loaded
  },
  { immediate: true },
)

function pickNamingStyle(preset: 'standard' | 'multi_version' | 'custom') {
  namingForm.preset = preset
  if (preset === 'standard') {
    activeCustomTemplateId.value = null
    namingForm.tvTemplate = BUILTIN_TEMPLATES.standard.tv
    namingForm.movieTemplate = BUILTIN_TEMPLATES.standard.movie
  } else if (preset === 'multi_version') {
    activeCustomTemplateId.value = null
    namingForm.tvTemplate = BUILTIN_TEMPLATES.multi_version.tv
    namingForm.movieTemplate = BUILTIN_TEMPLATES.multi_version.movie
  } else if (preset === 'custom' && !activeCustomTemplateId.value && customTemplates.value.length > 0) {
    const first = customTemplates.value[0]
    if (first) {
      selectCustomTemplate(first)
    }
  }
}

function selectCustomTemplate(tpl: CustomNamingTemplate) {
  namingForm.preset = 'custom'
  activeCustomTemplateId.value = tpl.id
  namingForm.tvTemplate = tpl.tv_template
  namingForm.movieTemplate = tpl.movie_template
}

async function persistCustomTemplates(nextList: CustomNamingTemplate[], nextActiveId: string | null) {
  savingCustomList.value = true
  try {
    const saved = await updateNamingCenterAdvanced({
      custom_naming_templates: nextList,
      active_custom_template_id: nextActiveId,
    })
    customTemplates.value = saved.custom_naming_templates || []
    activeCustomTemplateId.value = saved.active_custom_template_id ?? null
    savedTemplateId.value = activeCustomTemplateId.value
    void queryClient.invalidateQueries({ queryKey: ['naming-center', 'advanced'] })
    void queryClient.invalidateQueries({ queryKey: ['manual-organize', 'options'] })
  } finally {
    savingCustomList.value = false
  }
}

function openCreateCustomTemplate() {
  creatingCustomTpl.value = true
  newCustomTplName.value = `自定义模板 ${customTemplates.value.length + 1}`
}

async function confirmCreateCustomTemplate() {
  const name = newCustomTplName.value.trim()
  if (!name) {
    toast.error('请填写自定义模板名称')
    return
  }
  const tvTpl = namingForm.tvTemplate.trim() || BUILTIN_TEMPLATES.standard.tv
  const mvTpl = namingForm.movieTemplate.trim() || BUILTIN_TEMPLATES.standard.movie
  const newItem: CustomNamingTemplate = {
    id: `tpl_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    name,
    tv_template: tvTpl,
    movie_template: mvTpl,
  }
  try {
    await persistCustomTemplates([...customTemplates.value, newItem], newItem.id)
    namingForm.preset = 'custom'
    creatingCustomTpl.value = false
    newCustomTplName.value = ''
    toast.success(`已添加自定义模板「${name}」`)
  } catch (error) {
    toast.error(extractErrorMessage(error, '添加自定义模板失败'))
  }
}

function startRenameCustomTemplate(tpl: CustomNamingTemplate) {
  renamingTplId.value = tpl.id
  renamingTplName.value = tpl.name
}

function cancelRenameCustomTemplate() {
  renamingTplId.value = null
  renamingTplName.value = ''
}

async function confirmRenameCustomTemplate(tpl: CustomNamingTemplate) {
  const nextName = renamingTplName.value.trim()
  if (!nextName) {
    toast.error('模板名称不能为空')
    return
  }
  const nextList = customTemplates.value.map((item) => (
    item.id === tpl.id ? { ...item, name: nextName } : item
  ))
  try {
    await persistCustomTemplates(nextList, activeCustomTemplateId.value)
    cancelRenameCustomTemplate()
    toast.success(`已重命名为「${nextName}」`)
  } catch (error) {
    toast.error(extractErrorMessage(error, '重命名自定义模板失败'))
  }
}

async function deleteCustomTemplate(tpl: CustomNamingTemplate) {
  const nextList = customTemplates.value.filter((item) => item.id !== tpl.id)
  const nextActive = activeCustomTemplateId.value === tpl.id ? null : activeCustomTemplateId.value
  try {
    await persistCustomTemplates(nextList, nextActive)
    if (renamingTplId.value === tpl.id) {
      cancelRenameCustomTemplate()
    }
    toast.success(`已删除自定义模板「${tpl.name}」`)
  } catch (error) {
    toast.error(extractErrorMessage(error, '删除自定义模板失败'))
  }
}

async function restoreBuiltinDefault(target: 'standard' | 'multi_version' = 'standard', autoSave = true) {
  if (namingDirty.value && !(await confirmSettingsReload('命名模板', '还原模板'))) return
  const def = BUILTIN_TEMPLATES[target]
  namingForm.preset = target
  activeCustomTemplateId.value = null
  namingForm.tvTemplate = def.tv
  namingForm.movieTemplate = def.movie
  if (!autoSave) {
    toast.success(`已还原编辑区为「${def.label}」内置默认模板`)
    return
  }
  restoringStyle.value = true
  try {
    await new Promise<void>((resolve, reject) => {
      tmdbMutation.mutate(
        {
          guessit_tmdb_tv_rename_template: def.tv,
          guessit_tmdb_movie_rename_template: def.movie,
        },
        { onSuccess: () => resolve(), onError: (err) => reject(err) },
      )
    })
    await updateNamingCenterAdvanced({
      naming_style_preset: target,
      active_custom_template_id: null,
    })
    savedNaming.value = { ...savedNaming.value, preset: target, tvTemplate: def.tv, movieTemplate: def.movie }
    savedTemplateId.value = null
    void queryClient.invalidateQueries({ queryKey: ['naming-center', 'advanced'] })
    void queryClient.invalidateQueries({ queryKey: ['manual-organize', 'options'] })
    toast.success(`已一键还原为「${def.label}」内置默认模板并保存生效`)
  } catch (error) {
    toast.error(extractErrorMessage(error, '还原内置默认模板失败'))
  } finally {
    restoringStyle.value = false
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
  for (const [k, v] of Object.entries({ tmdb_id: '', ...vars })) {
    out = out.split(`{${k}}`).join(v)
  }
  return out
    .replace(/\[tmdbid[=-]\]|\{tmdbid[=-]\}/gi, '')
    .replace(/\.+\s*-\s+/g, ' - ')
    .replace(/\s*\.\s*/g, '.')
    .replace(/\.{2,}/g, '.')
    .replace(/\s*-\s*(?=\.)/g, '')
    .replace(/\s+/g, ' ')
    .replace(/^[. -]+|[. -]+$/g, '')
}

const livePreviews = computed(() => {
  const movieSample = renderSample(namingForm.movieTemplate || '{title_dot}.{year}{ext}', {
    title: '沙丘2',
    title_dot: '沙丘2',
    tmdb_id: '693134',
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
    tmdb_id: '95594',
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
    tmdb_id: '258001',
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
  const movieFolder = namingForm.appendFolderTmdbId ? '沙丘2 (2024) [tmdbid=693134]' : '沙丘2 (2024)'
  const tvFolder = namingForm.appendFolderTmdbId ? '庆余年 (2019) [tmdbid=95594]' : '庆余年 (2019)'
  const varietyFolder = namingForm.appendFolderTmdbId ? '后会友期 (2026) [tmdbid=258001]' : '后会友期 (2026)'
  return [
    { label: '电影示例', path: `电影/华语与外语/${movieFolder}/${movieSample}` },
    { label: '剧集示例', path: `剧集/国产剧/${tvFolder}/Season 02/${tvSample}` },
    { label: '综艺分版示例', path: `剧集/综艺/${varietyFolder}/Season 01/${varietyBase} - 上 抢鲜版.mp4` },
  ]
})

const savingStyle = ref(false)
async function saveNamingStyle() {
  savingStyle.value = true
  try {
    const submitted = { ...namingForm }
    const templateId = submitted.preset === 'custom' ? activeCustomTemplateId.value : null
    const tvTpl = submitted.tvTemplate.trim() || BUILTIN_TEMPLATES.standard.tv
    const mvTpl = submitted.movieTemplate.trim() || BUILTIN_TEMPLATES.standard.movie
    await new Promise<void>((resolve, reject) => {
      tmdbMutation.mutate(
        {
          guessit_tmdb_tv_rename_template: tvTpl,
          guessit_tmdb_movie_rename_template: mvTpl,
          append_folder_tmdb_id: submitted.appendFolderTmdbId,
        },
        { onSuccess: () => resolve(), onError: (err) => reject(err) },
      )
    })
    let nextCustomList = customTemplates.value
    if (templateId) {
      nextCustomList = customTemplates.value.map((item) => (
        item.id === templateId
          ? { ...item, tv_template: tvTpl, movie_template: mvTpl }
          : item
      ))
    }
    const savedAdv = await updateNamingCenterAdvanced({
      naming_style_preset: submitted.preset,
      custom_naming_templates: nextCustomList,
      active_custom_template_id: templateId,
    })
    customTemplates.value = savedAdv.custom_naming_templates || []
    savedTemplateId.value = savedAdv.active_custom_template_id ?? null
    if (activeCustomTemplateId.value === templateId) activeCustomTemplateId.value = savedTemplateId.value
    savedNaming.value = { ...submitted, tvTemplate: tvTpl, movieTemplate: mvTpl }
    if (namingForm.tvTemplate === submitted.tvTemplate) namingForm.tvTemplate = tvTpl
    if (namingForm.movieTemplate === submitted.movieTemplate) namingForm.movieTemplate = mvTpl
    void queryClient.invalidateQueries({ queryKey: ['naming-center', 'advanced'] })
    void queryClient.invalidateQueries({ queryKey: ['manual-organize', 'options'] })
    toast.success('全站输出命名风格已保存（追剧任务、监控整理与手动整理立即同步生效）')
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
const savedPolicy = ref({ ...policyForm })
const policyDirty = computed(() => JSON.stringify(policyForm) !== JSON.stringify(savedPolicy.value))

// 画质面板自行加载和保存，不对外提供表单。只记录用户操作，保存失败时保留提醒。
const qualityDirty = ref(false)
watch(() => toasts?.value.length, (count, previous) => {
  if (count <= previous || !qualityDirty.value) return
  const item = toasts.value.at(-1)
  if (item?.variant === 'success' && item.title === '全局画质等待与洗版策略已保存生效') {
    qualityDirty.value = false
  }
}, { flush: 'sync' })

async function onQualityClick(event: MouseEvent) {
  const button = (event.target as Element).closest('button')
  if (!button || button.disabled) return
  if (button.getAttribute('role') === 'switch') qualityDirty.value = true
  if (!qualityDirty.value || button.textContent?.trim() !== '还原') return
  event.stopPropagation()
  if (await confirmSettingsReload('画质设置', '还原')) {
    qualityDirty.value = false
    button.click()
  }
}

registerSettingsDirtyChecker(
  () => namingDirty.value || policyDirty.value || qualityDirty.value
    || (creatingCustomTpl.value && !!newCustomTplName.value)
    || (renamingTplId.value !== null && renamingTplName.value !== customTemplates.value.find(t => t.id === renamingTplId.value)?.name),
  () => {
    Object.assign(namingForm, savedNaming.value)
    activeCustomTemplateId.value = savedTemplateId.value
    creatingCustomTpl.value = false
    newCustomTplName.value = ''
    cancelRenameCustomTemplate()
    Object.assign(policyForm, savedPolicy.value)
    qualityDirty.value = false
  },
)

async function loadPolicies() {
  loadingPolicy.value = true
  try {
    const [ep, adv] = await Promise.all([fetchEpisodeMode(), fetchNamingCenterAdvanced()])
    const loaded: typeof policyForm = {
      varietyMode: ep.mode || 'per_period',
      varietyExtraPolicy: ep.extra_policy || 'same_season',
      varietyExtraKeywordsText: (ep.extra_keywords || []).join(', '),
      tvSpecialPolicy: adv.tv_special_policy || 'season00',
      allowHdrCoexist: Boolean(adv.allow_hdr_variants_coexist),
      restoreDisguisedIso: Boolean(adv.restore_disguised_iso),
    }
    applyUntouched(policyForm, savedPolicy.value, loaded)
    savedPolicy.value = loaded
    customTemplates.value = adv.custom_naming_templates || []
    const preset = adv.naming_style_preset ?? savedNaming.value.preset
    if (!namingDirty.value) {
      namingForm.preset = preset
      activeCustomTemplateId.value = adv.active_custom_template_id ?? null
    }
    savedNaming.value.preset = preset
    savedTemplateId.value = adv.active_custom_template_id ?? null
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载分版与特别篇策略失败'))
  } finally {
    loadingPolicy.value = false
  }
}

async function savePolicies() {
  savingPolicy.value = true
  try {
    const submitted = { ...policyForm }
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
    savedPolicy.value = submitted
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
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">识别与命名中心</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        全站统一配置片名纠正词表、电影/剧集输出命名模板，以及综艺槽位与特别篇（Season 00）归类策略；追剧转存、监控整理与手动整理共用本套规则。
      </p>
    </div>

    <SettingsSubRail
      :items="CENTER_TABS"
      :model-value="activeTab"
      aria-label="识别与命名中心子设置"
      @update:model-value="switchTab($event as CenterTab)"
    >
      <!-- Step 1: 片名纠正 + 试认沙盒 -->
      <IdentifyWordsSection v-if="activeTab === 'identify_words'" />

      <!-- Step 4: 全局画质等待与自动洗版策略 -->
      <DramaQualityPolicyPanel
        v-else-if="activeTab === 'quality_policy'"
        @input="qualityDirty = true"
        @change="qualityDirty = true"
        @click.capture="onQualityClick"
      />

    <!-- Step 2: 输出命名风格（3 张人话卡片 + 3 条实时中文预览） -->
    <div v-else-if="activeTab === 'naming_style'" class="space-y-4">
      <div class="glass-panel p-4 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">全站输出命名风格（追剧任务、监控整理与手动整理共享同步）</h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              一次设定，全站通用；无需再分别配置追剧模板和整理模板。单文件最长自动安全截断在 220 字节以内。
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              class="h-8 gap-1 text-xs"
              :disabled="!canWrite || savingStyle || restoringStyle"
              title="将剧集与电影模板一键恢复为系统内置默认（标准简洁）并保存"
              @click="restoreBuiltinDefault('standard', true)"
            >
              <Loader2 v-if="restoringStyle" class="h-3.5 w-3.5 animate-spin" />
              <RotateCcw v-else class="h-3.5 w-3.5" />
              一键还原默认模板
            </Button>
            <Button size="sm" class="h-8 gap-1 text-xs" :disabled="!canWrite || savingStyle || restoringStyle" @click="saveNamingStyle">
              <Loader2 v-if="savingStyle" class="h-3.5 w-3.5 animate-spin" />
              <Save v-else class="h-3.5 w-3.5" />
              保存命名风格
            </Button>
          </div>
        </div>

        <!-- 3 张人话风格卡 -->
        <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
          <div
            role="button"
            tabindex="0"
            class="rounded-xl border p-3.5 text-left transition cursor-pointer"
            :class="namingForm.preset === 'standard' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] hover:border-[hsl(var(--primary)/0.5)]'"
            @click="pickNamingStyle('standard')"
            @keydown.enter.prevent="pickNamingStyle('standard')"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">标准简洁</span>
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  title="还原为「标准简洁」内置模板"
                  @click.stop="restoreBuiltinDefault('standard', false)"
                >
                  <RotateCcw class="h-2.5 w-2.5" />
                  还原
                </button>
                <Badge variant="outline" class="text-[10px]">Emby 推荐</Badge>
              </div>
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              干净利落，只保留片名、年份与标准季集号，最适合绝大多数家庭媒体库。
            </p>
            <div class="mt-2 font-mono text-[11px] text-[hsl(var(--primary))]">庆余年.S02E03.mkv</div>
          </div>

          <div
            role="button"
            tabindex="0"
            class="rounded-xl border p-3.5 text-left transition cursor-pointer"
            :class="namingForm.preset === 'multi_version' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] hover:border-[hsl(var(--primary)/0.5)]'"
            @click="pickNamingStyle('multi_version')"
            @keydown.enter.prevent="pickNamingStyle('multi_version')"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">多版本留画质</span>
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  title="还原为「多版本留画质」内置模板"
                  @click.stop="restoreBuiltinDefault('multi_version', false)"
                >
                  <RotateCcw class="h-2.5 w-2.5" />
                  还原
                </button>
                <Badge variant="outline" class="text-[10px]">MP 风格推荐</Badge>
              </div>
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              自动保留 4K / HDR / DV / 60fps / 编码 / 音轨标记，同集不同画质自动分开不撞名。
            </p>
            <div class="mt-2 font-mono text-[11px] text-[hsl(var(--primary))]">庆余年.S02E03.2160p.HDR.mkv</div>
          </div>

          <div
            role="button"
            tabindex="0"
            class="rounded-xl border p-3.5 text-left transition cursor-pointer"
            :class="namingForm.preset === 'custom' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] hover:border-[hsl(var(--primary)/0.5)]'"
            @click="pickNamingStyle('custom')"
            @keydown.enter.prevent="pickNamingStyle('custom')"
          >
            <div class="flex items-center justify-between">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">自定义模板</span>
              <div class="flex items-center gap-1.5">
                <Badge v-if="customTemplates.length > 0" variant="outline" class="text-[10px]">
                  已存 {{ customTemplates.length }} 套
                </Badge>
                <Check v-if="namingForm.preset === 'custom'" class="h-4 w-4 text-[hsl(var(--primary))]" />
              </div>
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              支持添加多套自定义方案并随时重命名切换，下方 3 条真实中文示例实时预览。
            </p>
            <div class="mt-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">多套方案 · 自由组合</div>
          </div>
        </div>

        <!-- 多套自定义模板方案管理区 -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-3 space-y-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-xs font-semibold text-[hsl(var(--foreground))]">我的自定义模板方案</span>
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
                可保存多套剧集/电影组合、点击切换、随时重命名；选中后修改下方输入框再点「保存命名风格」会同步更新该方案。
              </span>
            </div>
            <Button
              size="sm"
              variant="outline"
              class="h-7 gap-1 px-2.5 text-[11px]"
              :disabled="!canWrite || savingCustomList"
              @click="openCreateCustomTemplate"
            >
              <Plus class="h-3.5 w-3.5" />
              添加为新模板
            </Button>
          </div>

          <div
            v-if="creatingCustomTpl"
            class="flex flex-wrap items-center gap-2 rounded-lg border border-[hsl(var(--primary)/0.45)] bg-[hsl(var(--card))] p-2"
          >
            <Input
              v-model="newCustomTplName"
              class="h-7 max-w-xs text-xs"
              placeholder="输入模板名称，例如：动漫保留帧率版"
              @keyup.enter="confirmCreateCustomTemplate"
            />
            <Button size="sm" class="h-7 px-2.5 text-[11px]" :disabled="!canWrite || savingCustomList" @click="confirmCreateCustomTemplate">
              <Check class="mr-1 h-3 w-3" />
              保存此套模板
            </Button>
            <Button size="sm" variant="ghost" class="h-7 px-2 text-[11px]" @click="creatingCustomTpl = false">
              取消
            </Button>
          </div>

          <div v-if="customTemplates.length > 0" class="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
            <div
              v-for="tpl in customTemplates"
              :key="tpl.id"
              class="rounded-lg border p-2.5 transition cursor-pointer"
              :class="
                namingForm.preset === 'custom' && activeCustomTemplateId === tpl.id
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.7)] hover:border-[hsl(var(--primary)/0.45)]'
              "
              @click="selectCustomTemplate(tpl)"
            >
              <div class="flex items-center justify-between gap-1.5">
                <template v-if="renamingTplId === tpl.id">
                  <div class="flex flex-1 items-center gap-1" @click.stop>
                    <Input
                      v-model="renamingTplName"
                      class="h-6 flex-1 px-1.5 text-xs"
                      @keyup.enter="confirmRenameCustomTemplate(tpl)"
                      @keyup.esc="cancelRenameCustomTemplate"
                    />
                    <button
                      type="button"
                      class="rounded p-1 text-emerald-600 hover:bg-emerald-500/10 cursor-pointer"
                      title="确认重命名"
                      @click="confirmRenameCustomTemplate(tpl)"
                    >
                      <Check class="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
                      title="取消"
                      @click="cancelRenameCustomTemplate"
                    >
                      <X class="h-3.5 w-3.5" />
                    </button>
                  </div>
                </template>
                <template v-else>
                  <span class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ tpl.name }}</span>
                  <div v-if="canWrite" class="flex shrink-0 items-center gap-0.5" @click.stop>
                    <button
                      type="button"
                      class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                      title="重命名模板"
                      @click="startRenameCustomTemplate(tpl)"
                    >
                      <Pencil class="h-3 w-3" />
                    </button>
                    <button
                      type="button"
                      class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-rose-500/10 hover:text-rose-500 cursor-pointer"
                      title="删除模板"
                      @click="deleteCustomTemplate(tpl)"
                    >
                      <Trash2 class="h-3 w-3" />
                    </button>
                  </div>
                </template>
              </div>
              <div class="mt-1 space-y-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                <div class="truncate">剧：{{ tpl.tv_template }}</div>
                <div class="truncate">影：{{ tpl.movie_template }}</div>
              </div>
            </div>
          </div>
          <div v-else-if="!creatingCustomTpl" class="text-[11px] text-[hsl(var(--muted-foreground))]">
            暂无已保存的自定义方案。在下方编辑好剧集/电影模板后，点击右上角「添加为新模板」即可保存多套并命名复用。
          </div>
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

        <!-- v3.5.0-beta.4: 全局作品文件夹自动追加 [tmdbid=ID] 开关 -->
        <div
          data-testid="append-folder-tmdb-id-card"
          class="flex items-start justify-between gap-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] px-3.5 py-3"
        >
          <div class="min-w-0 space-y-0.5">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
              作品文件夹自动追加 <code>[tmdbid=ID]</code>
            </div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              开启后，新整理的作品会在最外层文件夹名末尾加上 <code>[tmdbid=ID]</code>，已有文件夹不变。想让视频文件名也带上 TMDB 编号，可以点击上方文件名模板下的「+ TMDB 编号」。
            </p>
          </div>
          <ToggleSwitch
            v-model="namingForm.appendFolderTmdbId"
            aria-label="作品文件夹自动追加 [tmdbid=ID]"
            :disabled="!canWrite || savingStyle"
          />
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
          <Button size="sm" class="h-8 gap-1 text-xs" :disabled="!canWrite || savingPolicy || loadingPolicy" @click="savePolicies">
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
                <option value="tmdb_season">TMDB 全季与特别篇精准对齐（正片归 Season XX、纯享/加更归 Season 00 绝对集号）</option>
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

      <!-- 仅当存在历史自定义/覆盖正则，或通过历史深链 ?sub=magic_regex 访问时按需浮现维护区，平时隐藏消除双入口 -->
      <div v-if="showLegacyRegexPanel" class="glass-panel overflow-hidden">
        <button
          type="button"
          class="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
          @click="showLegacyRegex = !showLegacyRegex"
        >
          <span class="inline-flex items-center gap-2">
            <Wand2 class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            历史高级正则规则（仅兼容维护，常规改名请用「2. 输出命名风格」）
          </span>
          <ChevronDown class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform" :class="showLegacyRegex ? 'rotate-180' : ''" />
        </button>
        <div v-if="showLegacyRegex" class="border-t border-[hsl(var(--border))] p-4">
          <MagicRegexSection />
        </div>
      </div>
    </div>
    </SettingsSubRail>
  </div>
</template>
