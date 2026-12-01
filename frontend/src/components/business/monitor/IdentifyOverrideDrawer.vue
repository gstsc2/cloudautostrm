<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { Check, Loader2, Search, Sparkles, X } from 'lucide-vue-next'

import { identifyOverridePlanItem, testIdentify } from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Sheet } from '@/components/ui/sheet'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { IdentifyCandidate, IdentifyTestResult, OrganizePlanItem } from '@/types/monitorOrganize'

const props = defineProps<{
  open: boolean
  item: OrganizePlanItem | null
}>()

const emit = defineEmits<{
  close: []
  saved: [item: OrganizePlanItem]
}>()

const { toast } = useToast()

const form = reactive({
  title: '',
  year: '' as string | number,
  media_type: 'tv' as 'movie' | 'tv',
  season: '' as string | number,
  episode: '' as string | number,
  tmdb_id: '' as string | number,
})

const searching = ref(false)
const saving = ref(false)
const searchResult = ref<IdentifyTestResult | null>(null)
const candidates = ref<IdentifyCandidate[]>([])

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
    searchResult.value = null
    candidates.value = []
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
  if (tid !== null) form.tmdb_id = tid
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
      tmdb_id: toOptInt(form.tmdb_id) ?? null,
      media_type: form.media_type,
      season: form.media_type === 'tv' ? toOptInt(form.season) ?? null : null,
      episode: form.media_type === 'tv' ? toOptInt(form.episode) ?? null : null,
    })
    const target = [updated.target_dir, updated.target_name].filter(Boolean).join('/')
    toast.success(target ? `已纠正并重算目标：${target}` : '人工识别纠正已保存')
    emit('saved', updated)
    emit('close')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存纠正失败'))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Sheet :open="open" :on-close="() => emit('close')" side="right" width-class="w-full max-w-[480px]">
    <header class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border))] px-5 py-4">
      <div class="min-w-0">
        <div class="flex items-center gap-1.5 text-sm font-semibold text-[hsl(var(--foreground))]">
          <Sparkles class="h-4 w-4 text-amber-500" />
          人工识别纠正
        </div>
        <p v-if="item" class="mt-1 truncate font-mono text-xs text-[hsl(var(--muted-foreground))]" :title="item.origin_name">
          {{ item.origin_name }}
        </p>
      </div>
      <button type="button" class="icon-action shrink-0" aria-label="关闭纠正抽屉" @click="emit('close')">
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
          <Input v-model="form.tmdb_id" type="number" placeholder="如 197067" class="mt-1" />
        </label>
      </div>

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
    </div>

    <footer class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
      <Button size="sm" variant="outline" @click="emit('close')">取消</Button>
      <Button size="sm" :disabled="saving || !form.title.trim()" @click="handleSave">
        <Loader2 v-if="saving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
        <Check v-else class="mr-1.5 h-3.5 w-3.5" />
        保存纠正
      </Button>
    </footer>
  </Sheet>
</template>
