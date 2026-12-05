<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Save, Loader2, Clapperboard, BookOpen, Plus, Pencil, Trash2, Check, X } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { useTMDBConfigQuery } from '@/hooks/queries/settings'
import { usePatchTMDBConfigMutation } from '@/hooks/mutations/settings'
import { fetchNamingCenterAdvanced, updateNamingCenterAdvanced } from '@/api/monitorOrganize'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { CustomNamingTemplate } from '@/types/monitorOrganize'

const { toast } = useToast()

const { data: tmdbData } = useTMDBConfigQuery()
const mutation = usePatchTMDBConfigMutation()

const BUILTIN_SIMPLE = {
  tv: '{title}.S{season}E{episode}{ext}',
  movie: '{title_dot}.{year}{ext}',
}
const BUILTIN_MP_AUTO = {
  tv: '{title}.S{season}E{episode}.{media_tags}{ext}',
  movie: '{title_dot}.{year}.{media_tags}{ext}',
}

const form = reactive({
  apiKeyInput: '',
  language: 'zh-CN',
  posterLanguage: 'zh-CN',
  enableGuessitFallbackRename: true,
  tvRenameTemplate: BUILTIN_SIMPLE.tv,
  movieRenameTemplate: BUILTIN_SIMPLE.movie,
})

// 与「识别与命名中心 → 输出命名风格」共用同一套自定义模板库
const customTemplates = ref<CustomNamingTemplate[]>([])
const activeCustomTemplateId = ref<string | null>(null)
const showCustomPanel = ref(false)
const savingCustomList = ref(false)
const creatingCustomTpl = ref(false)
const newCustomTplName = ref('')
const renamingTplId = ref<string | null>(null)
const renamingTplName = ref('')

const activePresetKind = computed<'simple' | 'mp_auto' | 'custom'>(() => {
  if (showCustomPanel.value || activeCustomTemplateId.value) return 'custom'
  const tv = form.tvRenameTemplate.trim()
  const mv = form.movieRenameTemplate.trim()
  if (tv === BUILTIN_SIMPLE.tv && mv === BUILTIN_SIMPLE.movie) return 'simple'
  if (tv === BUILTIN_MP_AUTO.tv && mv === BUILTIN_MP_AUTO.movie) return 'mp_auto'
  return 'custom'
})

watch(tmdbData, (d) => {
  if (!d) return
  form.language = d.language || 'zh-CN'
  form.posterLanguage = d.poster_language || 'zh-CN'
  form.enableGuessitFallbackRename = !d.disable_guessit_tmdb_fallback_rename
  form.tvRenameTemplate = d.guessit_tmdb_tv_rename_template || BUILTIN_SIMPLE.tv
  form.movieRenameTemplate = d.guessit_tmdb_movie_rename_template || BUILTIN_SIMPLE.movie
}, { immediate: true })

async function loadCustomTemplates() {
  try {
    const adv = await fetchNamingCenterAdvanced()
    customTemplates.value = adv.custom_naming_templates || []
    activeCustomTemplateId.value = adv.active_custom_template_id ?? null
    if (activeCustomTemplateId.value) {
      showCustomPanel.value = true
    }
  } catch {
    // 非阻断，避免影响基础 TMDB 编辑
  }
}

onMounted(() => {
  void loadCustomTemplates()
})

const LANGS = [
  { value: 'zh-CN', label: '中文 (zh-CN)' },
  { value: 'en-US', label: 'English (en-US)' },
  { value: 'ja-JP', label: '日本語 (ja-JP)' },
  { value: 'ko-KR', label: '한국어 (ko-KR)' },
]

function applyPreset(preset: 'simple' | 'mp_auto' | 'custom') {
  if (preset === 'simple') {
    activeCustomTemplateId.value = null
    showCustomPanel.value = false
    form.tvRenameTemplate = BUILTIN_SIMPLE.tv
    form.movieRenameTemplate = BUILTIN_SIMPLE.movie
    toast.info('已切换为「标准简洁」模板，点击下方保存生效')
  } else if (preset === 'mp_auto') {
    activeCustomTemplateId.value = null
    showCustomPanel.value = false
    form.tvRenameTemplate = BUILTIN_MP_AUTO.tv
    form.movieRenameTemplate = BUILTIN_MP_AUTO.movie
    toast.info('已切换为「MoviePilot 自动多版本」模板（HDR/SDR/杜比自动分开），点击下方保存生效')
  } else {
    showCustomPanel.value = true
    if (!activeCustomTemplateId.value && customTemplates.value.length > 0) {
      selectCustomTemplate(customTemplates.value[0])
    } else if (customTemplates.value.length === 0) {
      openCreateCustomTemplate()
    }
  }
}

function selectCustomTemplate(tpl: CustomNamingTemplate) {
  showCustomPanel.value = true
  activeCustomTemplateId.value = tpl.id
  form.tvRenameTemplate = tpl.tv_template
  form.movieRenameTemplate = tpl.movie_template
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
  } finally {
    savingCustomList.value = false
  }
}

function openCreateCustomTemplate() {
  showCustomPanel.value = true
  creatingCustomTpl.value = true
  newCustomTplName.value = `自定义模板 ${customTemplates.value.length + 1}`
}

async function confirmCreateCustomTemplate() {
  const name = newCustomTplName.value.trim()
  if (!name) {
    toast.error('请填写自定义模板名称')
    return
  }
  const newItem: CustomNamingTemplate = {
    id: `tpl_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    name,
    tv_template: form.tvRenameTemplate.trim() || BUILTIN_SIMPLE.tv,
    movie_template: form.movieRenameTemplate.trim() || BUILTIN_SIMPLE.movie,
  }
  try {
    await persistCustomTemplates([...customTemplates.value, newItem], newItem.id)
    creatingCustomTpl.value = false
    newCustomTplName.value = ''
    toast.success(`已保存自定义模板「${name}」（与识别与命名中心自动同步）`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存自定义模板失败'))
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
  } catch (err) {
    toast.error(extractErrorMessage(err, '重命名自定义模板失败'))
  }
}

async function deleteCustomTemplate(tpl: CustomNamingTemplate) {
  const nextList = customTemplates.value.filter((item) => item.id !== tpl.id)
  const nextActive = activeCustomTemplateId.value === tpl.id ? null : activeCustomTemplateId.value
  try {
    await persistCustomTemplates(nextList, nextActive)
    if (renamingTplId.value === tpl.id) cancelRenameCustomTemplate()
    toast.success(`已删除自定义模板「${tpl.name}」`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '删除自定义模板失败'))
  }
}

function save() {
  const tvVal = form.tvRenameTemplate.trim() || BUILTIN_SIMPLE.tv
  const mvVal = form.movieRenameTemplate.trim() || BUILTIN_SIMPLE.movie
  const payload: Parameters<typeof mutation.mutate>[0] = {
    language: form.language.trim() || null,
    poster_language: form.posterLanguage.trim() || null,
    disable_guessit_tmdb_fallback_rename: !form.enableGuessitFallbackRename,
    guessit_tmdb_tv_rename_template: tvVal,
    guessit_tmdb_movie_rename_template: mvVal,
  }
  const apiKey = form.apiKeyInput.trim()
  if (apiKey) (payload as any).api_key = apiKey
  mutation.mutate(payload, {
    onSuccess: async () => {
      form.apiKeyInput = ''
      // 同步自定义模板激活态及修改后的模板内容
      try {
        let nextList = customTemplates.value
        if (activeCustomTemplateId.value) {
          nextList = customTemplates.value.map((item) => (
            item.id === activeCustomTemplateId.value
              ? { ...item, tv_template: tvVal, movie_template: mvVal }
              : item
          ))
        }
        await persistCustomTemplates(nextList, activeCustomTemplateId.value)
      } catch {
        // 非阻断
      }
      toast.success('TMDB 配置与全局重命名模板已保存（追剧任务、监控整理与手动整理同步生效）')
    },
    onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
  })
}
</script>

<template>
  <div class="w-full space-y-5">
    <SettingCard title="🎬 TMDB 配置" description="用于影视元数据刮削、海报与重命名" :icon="Clapperboard">
      <template #actions>
        <Badge v-if="tmdbData?.has_api_key" variant="outline" class="text-[10px]">API Key 已设置</Badge>
        <Badge v-else variant="destructive" class="text-[10px]">未设置</Badge>
      </template>

      <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
        <div class="space-y-4 xl:col-span-5">
          <div data-tour="tmdb-api-key">
            <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">API Key</label>
            <Input v-model="form.apiKeyInput" type="password" :placeholder="tmdbData?.has_api_key ? '已设置（留空不修改）' : '输入 TMDB API Key'" />
          </div>

          <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">语言</label>
              <select v-model="form.language" class="h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]">
                <option v-for="l in LANGS" :key="l.value" :value="l.value">{{ l.label }}</option>
              </select>
            </div>
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">海报语言</label>
              <select v-model="form.posterLanguage" class="h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]">
                <option v-for="l in LANGS" :key="l.value" :value="l.value">{{ l.label }}</option>
              </select>
            </div>
          </div>
        </div>

        <div class="space-y-4 xl:col-span-7">
          <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
            <div class="min-w-0">
              <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用 TMDB 智能兜底重命名</div>
              <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                当追剧任务已关联 TMDB 且未配置自定义正则时生效：常规剧集用 Guessit + 中文季集解析；<strong>综艺优先按 TMDB 播出日期（±2 天容差）与期数精准映射真实 SxxEyy</strong>，并对上/下/加更/纯享自动附加 Emby 多版本后缀（<code class="rounded bg-[hsl(var(--muted))] px-1">- 上</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">- 加更版</code>）防止同集覆盖。
              </p>
            </div>
            <ToggleSwitch v-model="form.enableGuessitFallbackRename" />
          </div>

          <div class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-sm font-medium text-[hsl(var(--foreground))]">全局重命名模板（追剧任务、监控整理与手动整理共享同步）</span>
              <div class="flex flex-wrap items-center gap-1.5">
                <Button
                  type="button"
                  :variant="activePresetKind === 'simple' ? 'default' : 'outline'"
                  size="sm"
                  class="h-7 text-[11px]"
                  @click="applyPreset('simple')"
                >
                  标准简洁
                </Button>
                <Button
                  type="button"
                  :variant="activePresetKind === 'mp_auto' ? 'default' : 'outline'"
                  size="sm"
                  class="h-7 text-[11px]"
                  @click="applyPreset('mp_auto')"
                >
                  ✨ MP 自动多版本（HDR/SDR/杜比分开）
                </Button>
                <Button
                  type="button"
                  :variant="activePresetKind === 'custom' ? 'default' : 'outline'"
                  size="sm"
                  class="h-7 text-[11px]"
                  @click="applyPreset('custom')"
                >
                  自定义模板{{ customTemplates.length ? ` (${customTemplates.length})` : '' }}
                </Button>
                <a
                  href="/docs#tmdb-variables"
                  target="_blank"
                  rel="noopener noreferrer"
                  title="查看模板变量说明（新页面打开）"
                  class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
                >
                  <BookOpen class="h-3 w-3" />
                  模板变量说明
                </a>
              </div>
            </div>

            <!-- 自定义模板管理条（与「识别与命名中心」实时共享） -->
            <div
              v-if="showCustomPanel || activePresetKind === 'custom'"
              class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] p-3 space-y-2.5"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                  我的自定义模板（与「识别与命名」共享，可存多套一键切换）
                </span>
                <Button
                  v-if="!creatingCustomTpl"
                  type="button"
                  variant="outline"
                  size="sm"
                  class="h-7 text-[11px]"
                  :disabled="savingCustomList"
                  @click="openCreateCustomTemplate"
                >
                  <Plus class="mr-1 h-3 w-3" />
                  将当前模板另存为
                </Button>
              </div>

              <div v-if="creatingCustomTpl" class="flex flex-wrap items-center gap-2">
                <Input
                  v-model="newCustomTplName"
                  placeholder="输入模板名称，如：4K 收藏版"
                  class="h-8 max-w-xs text-xs"
                  @keyup.enter="confirmCreateCustomTemplate"
                />
                <Button type="button" size="sm" class="h-8 text-xs" :disabled="savingCustomList" @click="confirmCreateCustomTemplate">
                  <Check class="mr-1 h-3.5 w-3.5" />
                  保存
                </Button>
                <Button type="button" variant="ghost" size="sm" class="h-8 text-xs" @click="creatingCustomTpl = false">
                  取消
                </Button>
              </div>

              <div v-if="customTemplates.length" class="flex flex-wrap gap-1.5">
                <div
                  v-for="tpl in customTemplates"
                  :key="tpl.id"
                  class="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs transition"
                  :class="
                    activeCustomTemplateId === tpl.id
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--foreground))] font-medium'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.75)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                  "
                >
                  <template v-if="renamingTplId === tpl.id">
                    <Input
                      v-model="renamingTplName"
                      class="h-6 w-28 px-1.5 text-xs"
                      @keyup.enter="confirmRenameCustomTemplate(tpl)"
                    />
                    <button type="button" class="p-0.5 text-emerald-600 hover:opacity-80 cursor-pointer" @click="confirmRenameCustomTemplate(tpl)">
                      <Check class="h-3 w-3" />
                    </button>
                    <button type="button" class="p-0.5 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer" @click="cancelRenameCustomTemplate">
                      <X class="h-3 w-3" />
                    </button>
                  </template>
                  <template v-else>
                    <button type="button" class="cursor-pointer" @click="selectCustomTemplate(tpl)">
                      {{ tpl.name }}
                    </button>
                    <button
                      type="button"
                      title="重命名模板"
                      class="ml-0.5 rounded p-0.5 opacity-65 hover:bg-[hsl(var(--accent))] hover:opacity-100 cursor-pointer"
                      @click.stop="startRenameCustomTemplate(tpl)"
                    >
                      <Pencil class="h-3 w-3" />
                    </button>
                    <button
                      type="button"
                      title="删除模板"
                      class="rounded p-0.5 opacity-65 hover:bg-rose-500/15 hover:text-rose-500 hover:opacity-100 cursor-pointer"
                      @click.stop="deleteCustomTemplate(tpl)"
                    >
                      <Trash2 class="h-3 w-3" />
                    </button>
                  </template>
                </div>
              </div>
              <p v-else-if="!creatingCustomTpl" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                直接在下方编辑剧集/电影模板后，可点击右上角「将当前模板另存为」保存为常用方案。
              </p>
            </div>

            <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div>
                <label class="mb-1.5 block text-xs text-[hsl(var(--muted-foreground))]">剧集模板</label>
                <Input v-model="form.tvRenameTemplate" placeholder="{title}.S{season}E{episode}.{media_tags}{ext}" />
              </div>
              <div>
                <label class="mb-1.5 block text-xs text-[hsl(var(--muted-foreground))]">电影模板</label>
                <Input v-model="form.movieRenameTemplate" placeholder="{title_dot}.{year}.{media_tags}{ext}" />
              </div>
            </div>
            <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              此模板同时作用于<strong>追剧任务 TMDB 兜底重命名</strong>、<strong>监控整理</strong>与<strong>手动整理</strong>默认文件名模板（三处自动共享同步）。支持
              <code class="rounded bg-[hsl(var(--muted))] px-1">{media_tags}</code>（自动提取分辨率/片源/HDR/SDR/DV/帧率/编码/音轨，自动分开多版本）、
              <code class="rounded bg-[hsl(var(--muted))] px-1">{hdr}</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">{fps}</code>、
              <code class="rounded bg-[hsl(var(--muted))] px-1">{screen_size}</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">{video_codec}</code> 等全部变量与 MoviePilot 别名。
            </p>
          </div>
        </div>
      </div>

      <template #footer>
        <Button :disabled="mutation.isPending.value" @click="save">
          <Loader2 v-if="mutation.isPending.value" class="mr-2 h-4 w-4 animate-spin" />
          <Save v-else class="mr-2 h-4 w-4" />
          保存 TMDB 配置
        </Button>
      </template>
    </SettingCard>
  </div>
</template>
