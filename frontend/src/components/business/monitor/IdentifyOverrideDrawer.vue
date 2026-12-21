<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { episodeOrder, type EpisodeOrder } from '@/api/tmdb'
import { computed, defineAsyncComponent, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { AlertTriangle, Check, Eye, FileSearch, Loader2, Search, Sparkles, X } from 'lucide-vue-next'

import {
  fetchAIConfig,
  identifyOverridePlanItem,
  probePlanItemHeader,
  testIdentify,
  visionIdentifyPlanItem,
} from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type {
  AIConfigItem,
  IdentifyCandidate,
  IdentifyTestResult,
  MediaHeaderProbeResult,
  OrganizePlanItem,
  VisionIdentifyResult,
} from '@/types/monitorOrganize'

const TmdbEpisodeGroupSelect = defineAsyncComponent(() =>
  import('../drama/createTask/TmdbAndNamingSection.vue').then(m => m.TmdbEpisodeGroupSelect),
)

const props = defineProps<{
  initialOrder?: EpisodeOrder
  open: boolean
  item: OrganizePlanItem | null
}>()

const emit = defineEmits<{
  close: []
  saved: [item: OrganizePlanItem]
}>()

const router = useRouter()
const { toast } = useToast()

const form = reactive({
  title: '',
  year: '' as string | number,
  media_type: 'tv' as 'movie' | 'tv',
  season: '' as string | number,
  episode: '' as string | number,
  tmdb_id: '' as string | number,
  episodeOrder: episodeOrder(),
  save_as_identify_word: false,
  identify_word_pattern: '',
  archive_unindexed_as_is: false,
})

const searching = ref(false)
const probing = ref(false)
const visionLoading = ref(false)
const saving = ref(false)
const searchResult = ref<IdentifyTestResult | null>(null)
const probeResult = ref<MediaHeaderProbeResult | null>(null)
const visionResult = ref<VisionIdentifyResult | null>(null)
const visionErrorMsg = ref('')
const aiConfig = ref<AIConfigItem | null>(null)
const candidates = ref<IdentifyCandidate[]>([])

const isTextOnlyVision = computed(() => aiConfig.value?.vision_capable === 'unsupported')

function defaultPatternFromItem(item: OrganizePlanItem | null): string {
  if (!item) return ''
  const p = String(item.origin_path || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
  const segs = p.split('/').filter(Boolean)
  if (segs.length >= 2) return segs[segs.length - 2]
  return String(item.origin_name || '').replace(/\.[^.]+$/, '')
}

watch([() => form.media_type, () => form.tmdb_id], () => {
  form.episodeOrder = episodeOrder()
}, { flush: 'sync' })

watch(
  () => [props.open, props.item] as const,
  ([open, item]) => {
    if (!open || !item) return
    form.title = item.title || ''
    form.year = item.year ?? ''
    form.media_type = item.media_type === 'movie' ? 'movie' : 'tv'
    form.season = item.season ?? (form.media_type === 'tv' ? 1 : '')
    form.episode = item.episode ?? ''
    form.tmdb_id = item.tmdb_id ?? ''
    form.episodeOrder = episodeOrder(form.media_type === 'tv' ? props.initialOrder : undefined)
    form.save_as_identify_word = false
    form.identify_word_pattern = defaultPatternFromItem(item)
    form.archive_unindexed_as_is = false
    searchResult.value = null
    probeResult.value = null
    visionResult.value = null
    visionErrorMsg.value = ''
    candidates.value = []
    if (!aiConfig.value) {
      fetchAIConfig()
        .then((cfg) => { aiConfig.value = cfg })
        .catch(() => { /* ignore */ })
    }
  },
  { immediate: true },
)

function toOptInt(val: string | number): number | undefined {
  const text = String(val ?? '').trim()
  if (!text) return undefined
  const num = Number(text)
  return Number.isFinite(num) ? Math.trunc(num) : undefined
}

function candidateTitle(c: IdentifyCandidate): string {
  return String(c.title || c.name || c.original_title || c.original_name || '未命名')
}

function candidateYear(c: IdentifyCandidate): number | null {
  const raw = String(c.year || c.release_date || c.first_air_date || '').trim()
  const m = raw.match(/(19|20)\d{2}/)
  return m ? Number(m[0]) : null
}

function candidateMediaType(c: IdentifyCandidate): 'movie' | 'tv' {
  const raw = String(c.media_type || '').toLowerCase()
  return raw === 'movie' ? 'movie' : 'tv'
}

function candidateId(c: IdentifyCandidate): number | null {
  const n = Number(c.id ?? c.tmdb_id)
  return Number.isFinite(n) && n > 0 ? Math.trunc(n) : null
}

function applyCandidate(c: IdentifyCandidate) {
  form.title = candidateTitle(c)
  const y = candidateYear(c)
  if (y !== null) form.year = y
  const mt = candidateMediaType(c)
  form.media_type = mt
  const tid = candidateId(c)
  if (tid !== null) {
    form.tmdb_id = tid
    form.archive_unindexed_as_is = false
  }
  if (mt === 'tv' && form.season === '') {
    form.season = 1
  }
}

async function handleReidentify() {
  if (!props.item) return
  const queryTitle = form.title.trim() || props.item.origin_name
  if (!queryTitle) {
    toast.info('请先填写标题再检索')
    return
  }
  const yearVal = toOptInt(form.year)
  const seasonVal = toOptInt(form.season)
  const episodeVal = toOptInt(form.episode)
  let synthetic = queryTitle
  if (yearVal) synthetic += ` (${yearVal})`
  if (form.media_type === 'tv' && (seasonVal !== undefined || episodeVal !== undefined)) {
    const s = String(seasonVal ?? 1).padStart(2, '0')
    const e = String(episodeVal ?? 1).padStart(2, '0')
    synthetic += ` S${s}E${e}`
  }
  synthetic += '.mkv'

  searching.value = true
  try {
    const res = await testIdentify({
      filename: synthetic,
      media_type: form.media_type,
      use_tmdb: true,
      ai_enabled: false,
    })
    searchResult.value = res
    candidates.value = Array.isArray(res.candidates) ? res.candidates : []
    if (!candidates.value.length && res.tmdb_id) {
      candidates.value = [
        {
          id: Number(res.tmdb_id),
          title: res.title || queryTitle,
          year: res.year,
          media_type: res.media_type || form.media_type,
        },
      ]
    }
    if (!candidates.value.length) {
      toast.info('未检索到 TMDB 候选，请调整标题或年份后重试')
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, 'TMDB 重新检索失败'))
  } finally {
    searching.value = false
  }
}

async function handleProbeHeader() {
  if (!props.item) return
  probing.value = true
  probeResult.value = null
  try {
    const res = await probePlanItemHeader(props.item.id)
    probeResult.value = res
    if (res.embedded_title) {
      form.title = res.embedded_title
      toast.success(`文件头嗅探命中内嵌片名：${res.embedded_title}`)
    } else if (res.disguised_ext) {
      toast.info(`检测到伪装 .iso，真实容器为 ${res.disguised_ext}（未发现内嵌片名）`)
    } else if (res.ok) {
      toast.info('已探测前 512KB，视频未写入内嵌片名，可点击「AI 看图识片」进一步识别')
    } else {
      toast.error(res.error || '文件头探测失败')
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '文件头探测失败'))
  } finally {
    probing.value = false
  }
}

async function handleVisionIdentify() {
  if (!props.item) return
  visionLoading.value = true
  visionErrorMsg.value = ''
  visionResult.value = null
  try {
    const res = await visionIdentifyPlanItem(props.item.id)
    visionResult.value = res
    if (res.title) form.title = res.title
    if (res.year) form.year = res.year
    if (res.media_type === 'movie' || res.media_type === 'tv') {
      form.media_type = res.media_type
    }
    if (res.media_type === 'tv') {
      if (res.season !== null && res.season !== undefined) form.season = res.season
      if (res.episode !== null && res.episode !== undefined) form.episode = res.episode
    }
    if (Array.isArray(res.candidates) && res.candidates.length) {
      candidates.value = res.candidates
    }
    toast.success(res.title ? `AI 看图识别出「${res.title}」，请核对下方 TMDB 候选` : 'AI 看图完成，请核对结果')
  } catch (error: any) {
    const msg = extractErrorMessage(error, 'AI 看图识片失败')
    visionErrorMsg.value = msg
    if (error?.response?.data?.code === 'AI_VISION_NOT_SUPPORTED' && aiConfig.value) {
      aiConfig.value.vision_capable = 'unsupported'
    }
    toast.error(msg)
  } finally {
    visionLoading.value = false
  }
}

async function handleSave() {
  if (!props.item) return
  const title = form.title.trim()
  if (!title) {
    toast.info('请输入作品标题')
    return
  }
  saving.value = true
  try {
    const updated = await identifyOverridePlanItem(props.item.id, {
      title,
      year: toOptInt(form.year) ?? null,
      ...(form.archive_unindexed_as_is ? episodeOrder() : form.episodeOrder),
      tmdb_id: form.archive_unindexed_as_is ? null : (toOptInt(form.tmdb_id) ?? null),
      media_type: form.media_type,
      season: form.media_type === 'tv' ? toOptInt(form.season) ?? null : null,
      episode: form.media_type === 'tv' ? toOptInt(form.episode) ?? null : null,
      save_as_identify_word: Boolean(form.save_as_identify_word && !form.archive_unindexed_as_is && toOptInt(form.tmdb_id)),
      identify_word_pattern: form.save_as_identify_word ? form.identify_word_pattern.trim() || null : null,
      archive_unindexed_as_is: Boolean(form.archive_unindexed_as_is),
    })
    const target = [updated.target_dir, updated.target_name].filter(Boolean).join('/')
    const extraTip = form.save_as_identify_word && toOptInt(form.tmdb_id) ? '（已同步写入全局片名纠正规则）' : ''
    toast.success((target ? `已纠正并重算目标：${target}` : '人工识别纠正已保存') + extraTip)
    emit('saved', updated)
    emit('close')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存纠正失败'))
  } finally {
    saving.value = false
  }
}

function goAiSettings() {
  emit('close')
  void router.push('/settings?section=ai')
}
</script>

<template>
  <BaseModal
      :open="Boolean(open)"
      hide-header
      width="max-w-[600px]"
      z-class="z-[90]"
      @close="emit('close')"
    >
          <header class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.7)] px-5 py-4 sm:px-6">
            <div class="min-w-0">
              <div class="flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
                <span class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-amber-500/12 text-amber-600 dark:text-amber-400">
                  <Sparkles class="h-4 w-4" />
                </span>
                人工识别纠正
              </div>
              <p v-if="item" class="mt-1 truncate font-mono text-xs text-[hsl(var(--muted-foreground))]" :title="item.origin_name">
                {{ item.origin_name }}
              </p>
            </div>
            <button
              type="button"
              class="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))]"
              aria-label="关闭纠正弹窗"
              @click="emit('close')"
            >
              <X class="h-4 w-4" />
            </button>
          </header>

    <div class="flex-1 space-y-4 overflow-y-auto px-5 py-4 text-xs">
      <div
        v-if="item?.reason"
        class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300"
      >
        待确认原因：{{ item.reason }}
      </div>

      <!-- 深度辅助识别工具条：文件头 512KB 嗅探（0 Token）+ 按需 AI 看图识片 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-[11px] font-medium text-[hsl(var(--foreground))]">无规则文件辅助识片（仅手动点击触发）</span>
          <div class="flex flex-wrap items-center gap-1.5">
            <Button size="sm" variant="outline" class="h-7 px-2.5 text-[11px]" :disabled="probing" @click="handleProbeHeader">
              <Loader2 v-if="probing" class="mr-1 h-3 w-3 animate-spin" />
              <FileSearch v-else class="mr-1 h-3 w-3" />
              探测文件头
            </Button>
            <Button
              size="sm"
              variant="outline"
              class="h-7 px-2.5 text-[11px]"
              :disabled="visionLoading || isTextOnlyVision"
              :title="isTextOnlyVision ? '当前模型仅支持文本，请先前往设置配置支持视觉的模型' : '抽取 2~3 帧关键画面由视觉大模型识别片名并自动检索 TMDB'"
              @click="handleVisionIdentify"
            >
              <Loader2 v-if="visionLoading" class="mr-1 h-3 w-3 animate-spin" />
              <Eye v-else class="mr-1 h-3 w-3 text-[hsl(var(--primary))]" />
              AI 看图识片
            </Button>
          </div>
        </div>

        <div
          v-if="isTextOnlyVision"
          class="flex items-start justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
        >
          <span class="flex items-start gap-1.5">
            <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>当前 AI 模型「{{ aiConfig?.effective_vision_model || aiConfig?.model }}」仅支持文本、不支持看图。</span>
          </span>
          <button type="button" class="shrink-0 font-medium underline" @click="goAiSettings">去配置视觉模型</button>
        </div>

        <div
          v-if="visionErrorMsg && !isTextOnlyVision"
          class="rounded-lg border border-destructive/35 bg-destructive/10 px-2.5 py-1.5 text-[11px] text-destructive"
        >
          {{ visionErrorMsg }}
        </div>

        <div
          v-if="probeResult?.ok"
          class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
        >
          文件头探测（{{ Math.round(probeResult.bytes_read / 1024) }} KB · {{ probeResult.tool_used }}）：
          <strong v-if="probeResult.embedded_title" class="text-[hsl(var(--foreground))]">内嵌标题「{{ probeResult.embedded_title }}」</strong>
          <span v-else>未发现内嵌标题</span>
          <span v-if="probeResult.disguised_ext" class="ml-1.5 text-amber-600 dark:text-amber-400">· 疑似伪装 ISO（真实 {{ probeResult.disguised_ext }}）</span>
        </div>

        <div
          v-if="visionResult"
          class="rounded-lg border border-emerald-500/35 bg-emerald-500/10 px-2.5 py-1.5 text-[11px] text-emerald-800 dark:text-emerald-200 space-y-0.5"
        >
          <div>
            <strong>AI 看图结果（{{ visionResult.model_used }} · {{ visionResult.frames_used }} 帧）：</strong>
            {{ visionResult.title || '未辨认出片名' }}
            <span v-if="visionResult.year">({{ visionResult.year }})</span>
            · 置信度 {{ Math.round((visionResult.confidence || 0) * 100) }}%
          </div>
          <div v-if="visionResult.reason" class="opacity-90">依据：{{ visionResult.reason }}</div>
        </div>
      </div>

      <div class="grid gap-3 sm:grid-cols-2">
        <label class="block sm:col-span-2">
          <span class="text-[hsl(var(--muted-foreground))]">作品标题 *</span>
          <Input v-model="form.title" placeholder="输入规范中/英文片名" class="mt-1" />
        </label>

        <label class="block">
          <span class="text-[hsl(var(--muted-foreground))]">类型</span>
          <select
            v-model="form.media_type"
            class="mt-1 h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="tv">剧集 / 综艺 / 动漫 (tv)</option>
            <option value="movie">电影 (movie)</option>
          </select>
        </label>

        <label class="block">
          <span class="text-[hsl(var(--muted-foreground))]">年份</span>
          <Input v-model="form.year" type="number" placeholder="如 2024" class="mt-1" />
        </label>

        <label v-if="form.media_type === 'tv'" class="block">
          <span class="text-[hsl(var(--muted-foreground))]">季 (Season)</span>
          <Input v-model="form.season" type="number" min="0" placeholder="1" class="mt-1" />
        </label>

        <label v-if="form.media_type === 'tv'" class="block">
          <span class="text-[hsl(var(--muted-foreground))]">集 (Episode)</span>
          <Input v-model="form.episode" type="number" min="0" placeholder="1" class="mt-1" />
        </label>

        <label class="block sm:col-span-2">
          <span class="text-[hsl(var(--muted-foreground))]">TMDB ID（可选，点击下方候选自动回填）</span>
          <Input v-model="form.tmdb_id" type="number" placeholder="如 197067" :disabled="form.archive_unindexed_as_is" class="mt-1" />
        </label>
      </div>

      <TmdbEpisodeGroupSelect
        v-if="props.open && !form.archive_unindexed_as_is && form.media_type === 'tv' && Number(form.tmdb_id) > 0"
        v-model="form.episodeOrder" :tmdb-id="Number(form.tmdb_id)"
      />

      <div class="flex items-center justify-between gap-2 pt-1">
        <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
          可修改标题/年份后向 TMDB 重新检索并选择候选
        </span>
        <Button size="sm" variant="outline" :disabled="searching" @click="handleReidentify">
          <Loader2 v-if="searching" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Search v-else class="mr-1.5 h-3.5 w-3.5" />
          重新检索
        </Button>
      </div>

      <!-- 检索候选列表 -->
      <div v-if="candidates.length" class="space-y-2">
        <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
          TMDB 候选（点击选中）
        </div>
        <div class="space-y-1.5">
          <button
            v-for="(cand, idx) in candidates"
            :key="`${candidateId(cand) ?? idx}-${idx}`"
            type="button"
            class="flex w-full items-center justify-between gap-2 rounded-lg border px-3 py-2 text-left transition-colors"
            :class="
              String(form.tmdb_id || '') === String(candidateId(cand) ?? '')
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)]'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] hover:bg-[hsl(var(--muted)/0.5)]'
            "
            @click="applyCandidate(cand)"
          >
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="truncate font-medium text-[hsl(var(--foreground))]">
                  {{ candidateTitle(cand) }}
                </span>
                <span v-if="candidateYear(cand)" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  ({{ candidateYear(cand) }})
                </span>
                <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px]">
                  {{ candidateMediaType(cand) === 'movie' ? '电影' : '剧集' }}
                </span>
              </div>
              <div class="mt-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                TMDB #{{ candidateId(cand) ?? '—' }}
                <span v-if="cand.original_title || cand.original_name">
                  · {{ cand.original_title || cand.original_name }}
                </span>
              </div>
            </div>
            <Check
              v-if="String(form.tmdb_id || '') === String(candidateId(cand) ?? '') && candidateId(cand)"
              class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]"
            />
          </button>
        </div>
      </div>

      <div
        v-else-if="searchResult"
        class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        检索完成：{{ searchResult.reason || '无候选命中，可直接手动保存当前标题与类型' }}
      </div>

      <!-- 沉淀片名纠正规则 & TMDB 未收录原名归档 -->
      <div class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3">
        <label class="flex items-start gap-2 cursor-pointer">
          <input
            v-model="form.save_as_identify_word"
            type="checkbox"
            :disabled="!toOptInt(form.tmdb_id) || form.archive_unindexed_as_is"
            class="mt-0.5 h-3.5 w-3.5 accent-[hsl(var(--primary))]"
          />
          <div class="min-w-0 flex-1">
            <div class="font-medium text-[hsl(var(--foreground))]">同时存为全局「片名纠正」规则</div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              记住下方目录/关键词直绑当前 TMDB ID，以后同系列新集自动秒认，不再消耗 AI 也不再弹待确认。
            </p>
            <Input
              v-if="form.save_as_identify_word"
              v-model="form.identify_word_pattern"
              placeholder="匹配关键词（默认父目录名，如 庆余年 / 权力的游戏）"
              class="mt-1.5 h-8 text-xs"
            />
          </div>
        </label>

        <label class="flex items-start gap-2 cursor-pointer pt-1 border-t border-[hsl(var(--border)/0.6)]">
          <input
            v-model="form.archive_unindexed_as_is"
            type="checkbox"
            class="mt-0.5 h-3.5 w-3.5 accent-[hsl(var(--primary))]"
          />
          <div class="min-w-0 flex-1">
            <div class="font-medium text-[hsl(var(--foreground))]">TMDB 未收录，按原名规范集号归档</div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              适合短剧、演唱会、自制节目等 TMDB 查不到的内容，跳过 TMDB 绑定直接按上方标题与季集归档。
            </p>
          </div>
        </label>
      </div>
    </div>

          <footer class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] px-5 py-3.5 sm:px-6">
            <Button size="sm" variant="outline" :disabled="saving" @click="emit('close')">取消</Button>
            <Button size="sm" :disabled="saving" @click="handleSave">
              <Loader2 v-if="saving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Check v-else class="mr-1.5 h-3.5 w-3.5" />
              确认保存
            </Button>
          </footer>
        </BaseModal>
</template>
