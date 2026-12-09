<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { AlertTriangle, CheckCircle2, Loader2, RefreshCw, Sparkles, X } from 'lucide-vue-next'

import { applyScrapeAiFallback, previewScrapeAiFallback } from '@/api/strmScrape'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import { mediaTypeText } from '@/lib/monitorOrganize'
import type {
  StrmScrapeAiApplyResult,
  StrmScrapeAiApproval,
  StrmScrapeAiPreviewResult,
  StrmScrapeAiPreviewWork,
} from '@/types/strmScrape'

const props = defineProps<{
  open: boolean
  canWrite: boolean
  itemIds?: number[]
  dirPrefix?: string
  statuses?: string[]
  onlyMissingNfo?: boolean
  q?: string
  downloadImages: boolean
  downloadEpisodeThumbs: boolean
  notifyEmby: boolean
  concurrency: number
  tmdbQps: number
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'applied', res: StrmScrapeAiApplyResult): void
}>()

const router = useRouter()
const { toast } = useToast()

const maxWorks = ref<number>(10)
const lockAfterApply = ref<boolean>(true)
const loading = ref<boolean>(false)
const applying = ref<boolean>(false)
const errorText = ref<string>('')
const result = ref<StrmScrapeAiPreviewResult | null>(null)
const approvedKeys = ref<string[]>([])

let previewAbort: AbortController | null = null
let previewSeq = 0

function isAbortErr(err: unknown): boolean {
  const e = err as { code?: string; name?: string } | null | undefined
  return Boolean(e && (e.code === 'ERR_CANCELED' || e.name === 'CanceledError' || e.name === 'AbortError'))
}

function cancelInflight() {
  if (previewAbort) {
    previewAbort.abort()
    previewAbort = null
  }
}

const approvedSet = computed(() => new Set(approvedKeys.value))

const verifiableWorks = computed(() =>
  (result.value?.items || []).filter(
    (w) => w.verified && w.tmdb_id && (w.media_type === 'movie' || w.media_type === 'tv'),
  ),
)

const approvedWorks = computed(() =>
  verifiableWorks.value.filter((w) => approvedSet.value.has(w.work_key)),
)

const approvedItemCount = computed(() =>
  approvedWorks.value.reduce((acc, w) => acc + Number(w.item_count || 0), 0),
)

const allVerifiableSelected = computed(
  () => verifiableWorks.value.length > 0 && verifiableWorks.value.every((w) => approvedSet.value.has(w.work_key)),
)

function toggleSelectAllVerifiable() {
  if (applying.value || !props.canWrite) return
  if (allVerifiableSelected.value) {
    approvedKeys.value = []
  } else {
    approvedKeys.value = verifiableWorks.value.map((w) => w.work_key)
  }
}

function toggleWork(w: StrmScrapeAiPreviewWork) {
  if (applying.value || !props.canWrite) return
  if (!w.verified || !w.tmdb_id || (w.media_type !== 'movie' && w.media_type !== 'tv')) return
  if (approvedSet.value.has(w.work_key)) {
    approvedKeys.value = approvedKeys.value.filter((k) => k !== w.work_key)
  } else {
    approvedKeys.value = [...approvedKeys.value, w.work_key]
  }
}

function aiStatusLabel(status: StrmScrapeAiPreviewWork['ai_status']): string {
  if (status === 'ai_hit') return 'AI 救回'
  if (status === 'tmdb_hit') return 'TMDB 命中'
  return 'AI 未命中'
}

function aiStatusPillClass(status: StrmScrapeAiPreviewWork['ai_status']): string {
  if (status === 'ai_hit') {
    return 'border-violet-500/30 bg-violet-500/12 text-violet-700 dark:text-violet-300'
  }
  if (status === 'tmdb_hit') {
    return 'border-sky-500/30 bg-sky-500/12 text-sky-700 dark:text-sky-300'
  }
  return 'border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300'
}

async function runPreview() {
  cancelInflight()
  const seq = ++previewSeq
  const ctrl = new AbortController()
  previewAbort = ctrl
  loading.value = true
  errorText.value = ''
  result.value = null
  approvedKeys.value = []
  try {
    const res = await previewScrapeAiFallback(
      {
        item_ids: props.itemIds && props.itemIds.length > 0 ? props.itemIds : undefined,
        dir_prefix: props.itemIds && props.itemIds.length > 0 ? null : (props.dirPrefix || null),
        statuses: props.itemIds && props.itemIds.length > 0 ? undefined : props.statuses,
        only_missing_nfo: props.itemIds && props.itemIds.length > 0 ? false : Boolean(props.onlyMissingNfo),
        q: props.itemIds && props.itemIds.length > 0 ? null : (props.q || null),
        max_works: maxWorks.value,
      },
      ctrl.signal,
    )
    if (seq !== previewSeq || !props.open) return
    result.value = res
    approvedKeys.value = (res.items || [])
      .filter((w) => w.default_approved && w.verified && w.tmdb_id && (w.media_type === 'movie' || w.media_type === 'tv'))
      .map((w) => w.work_key)
  } catch (err) {
    if (seq !== previewSeq || isAbortErr(err)) return
    errorText.value = extractErrorMessage(err, 'AI 兜底预览失败，请稍后重试')
  } finally {
    if (previewAbort === ctrl) previewAbort = null
    if (seq === previewSeq) loading.value = false
  }
}

async function handleApply() {
  if (!props.canWrite || applying.value || loading.value || approvedWorks.value.length === 0) return
  applying.value = true
  try {
    const approvals: StrmScrapeAiApproval[] = approvedWorks.value.map((w) => ({
      item_ids: w.item_ids,
      media_type: w.media_type as 'movie' | 'tv',
      tmdb_id: Number(w.tmdb_id),
      title: w.title || null,
      year: w.year ?? null,
      lock: lockAfterApply.value,
      source: w.ai_status === 'tmdb_hit' ? 'tmdb_hit' : 'ai_hit',
      reason: w.reason ? w.reason.slice(0, 500) : null,
    }))
    const missedItemIds = (result.value?.items || [])
      .filter((w) => w.ai_status === 'ai_miss')
      .flatMap((w) => w.item_ids)
      .slice(0, 500)

    const res = await applyScrapeAiFallback({
      approvals,
      missed_item_ids: missedItemIds,
      download_images: props.downloadImages,
      download_episode_thumbs: props.downloadEpisodeThumbs,
      notify_emby: props.notifyEmby,
      concurrency: props.concurrency,
      tmdb_qps: props.tmdbQps,
      start_scrape: true,
    })
    if (res.deferred_rescrape) {
      toast.info(res.message || `已写回 ${res.applied_works} 部作品索引；因当前有刮削任务运行中，待完成后请手动补刮`)
    } else {
      toast.success(res.message || `已同意 ${res.applied_works} 部作品并启动补全`)
    }
    emit('applied', res)
    emit('close')
  } catch (err) {
    toast.error(extractErrorMessage(err, '应用 AI 兜底结果失败'))
  } finally {
    applying.value = false
  }
}

function goAiSettings() {
  emit('close')
  void router.push({ path: '/settings', query: { section: 'engines', sub: 'ai' } })
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.open && !applying.value) {
    emit('close')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      window.addEventListener('keydown', handleKeydown)
      void runPreview()
    } else {
      window.removeEventListener('keydown', handleKeydown)
      cancelInflight()
    }
  },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
  cancelInflight()
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[80] flex items-center justify-center bg-black/50 p-3 backdrop-blur-xs sm:p-5"
      role="dialog"
      aria-modal="true"
      aria-label="AI 兜底识别预览"
      @click.self="!applying && emit('close')"
    >
      <div
        class="modal-surface flex max-h-[90dvh] w-full max-w-4xl flex-col overflow-hidden rounded-[24px] border border-[hsl(var(--border))] shadow-2xl sm:rounded-[28px]"
      >
        <!-- 顶栏 -->
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5 py-4">
          <div class="flex min-w-0 items-center gap-2.5">
            <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-violet-500/12 text-violet-600 dark:text-violet-300">
              <Sparkles class="h-4.5 w-4.5" />
            </div>
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">AI 兜底识别预览</h3>
                <span
                  v-if="result?.ai_model"
                  class="rounded-full border border-violet-500/25 bg-violet-500/10 px-2 py-0.5 font-mono text-[11px] text-violet-700 dark:text-violet-300"
                >
                  {{ result.ai_model }}
                </span>
              </div>
              <p class="mt-0.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">
                纯只读演练：在点击「同意已选并补全」前，绝不修改任何本地 NFO 或数据库记录。
              </p>
            </div>
          </div>
          <button
            type="button"
            class="rounded-lg p-1.5 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            :disabled="applying"
            aria-label="关闭弹窗"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 控制栏 -->
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.22)] px-5 py-2.5 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <label class="flex items-center gap-1.5 text-[hsl(var(--muted-foreground))]">
              <span>单批上限</span>
              <select
                v-model.number="maxWorks"
                class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                :disabled="loading || applying"
                @change="runPreview"
              >
                <option :value="5">5 部作品</option>
                <option :value="10">10 部作品</option>
                <option :value="20">20 部作品</option>
              </select>
            </label>
            <Button variant="outline" size="sm" class="h-8 px-2.5 text-xs" :disabled="loading || applying" @click="runPreview">
              <Loader2 v-if="loading" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <RefreshCw v-else class="mr-1 h-3.5 w-3.5" />
              重新预览
            </Button>
          </div>
          <label
            class="flex items-center gap-1.5 text-xs text-[hsl(var(--foreground))] select-none"
            :class="applying || !canWrite ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'"
          >
            <input
              v-model="lockAfterApply"
              type="checkbox"
              class="h-3.5 w-3.5 cursor-pointer disabled:cursor-not-allowed"
              :disabled="applying || !canWrite"
            />
            <span>同意写入后自动锁定匹配（防下次全量覆盖）</span>
          </label>
        </div>

        <!-- 主内容区 -->
        <div class="flex-1 overflow-y-auto px-5 py-4">
          <!-- 加载中 -->
          <div v-if="loading" class="flex flex-col items-center justify-center py-14 text-center">
            <Loader2 class="mb-3 h-7 w-7 animate-spin text-violet-500" />
            <div class="text-sm font-medium text-[hsl(var(--foreground))]">正在调用 AI 兜底并经 TMDB 交叉核验…</div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              同剧多集自动按作品合并仅调用 1 次 AI，通常耗时 5–20 秒。
            </p>
          </div>

          <!-- 请求出错 -->
          <div v-else-if="errorText" class="rounded-xl border border-rose-500/30 bg-rose-500/10 p-4 text-xs text-rose-700 dark:text-rose-300">
            <div class="flex items-center gap-2 font-medium">
              <AlertTriangle class="h-4 w-4 shrink-0" />
              <span>{{ errorText }}</span>
            </div>
          </div>

          <!-- AI 未配置 -->
          <div
            v-else-if="result && !result.ai_configured"
            class="flex flex-col items-center justify-center gap-3 rounded-xl border border-amber-500/30 bg-amber-500/8 px-4 py-10 text-center"
          >
            <AlertTriangle class="h-7 w-7 text-amber-500" />
            <div class="text-sm font-medium text-[hsl(var(--foreground))]">{{ result.message }}</div>
            <Button size="sm" @click="goAiSettings">前往配置 AI 模型</Button>
          </div>

          <!-- 无候选 -->
          <div
            v-else-if="result && !result.items.length"
            class="flex flex-col items-center justify-center gap-2 py-12 text-center text-sm text-[hsl(var(--muted-foreground))]"
          >
            <CheckCircle2 class="h-7 w-7 text-emerald-500/80" />
            <div>{{ result.message || '当前筛选下没有需要 AI 兜底的条目' }}</div>
          </div>

          <!-- 预览结果表 -->
          <div v-else-if="result" class="space-y-3">
            <!-- 战绩汇总条 -->
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-medium text-[hsl(var(--foreground))]">
                  共评测 {{ result.total_works }} 部作品（{{ result.total_items }} 条 STRM）
                </span>
                <span class="rounded-full border border-violet-500/30 bg-violet-500/12 px-2 py-0.5 font-medium text-violet-700 dark:text-violet-300">
                  AI 救回 {{ result.ai_hit_works }}
                </span>
                <span
                  v-if="result.tmdb_hit_works > 0"
                  class="rounded-full border border-sky-500/30 bg-sky-500/12 px-2 py-0.5 font-medium text-sky-700 dark:text-sky-300"
                >
                  TMDB 命中 {{ result.tmdb_hit_works }}
                </span>
                <span class="rounded-full border border-amber-500/30 bg-amber-500/12 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-300">
                  未命中 {{ result.unmatched_works }}
                </span>
                <span
                  v-if="(result.skipped_locked || 0) > 0"
                  class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.7)] px-2 py-0.5 font-medium text-[hsl(var(--muted-foreground))]"
                >
                  已跳过锁定 {{ result.skipped_locked }}
                </span>
              </div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                耗时 {{ (result.elapsed_ms / 1000).toFixed(1) }}s
                <span v-if="result.truncated_works > 0" class="ml-1.5 text-amber-600 dark:text-amber-400">
                  · 另有 {{ result.truncated_works }} 部待处理（本批同意后可继续下一批）
                </span>
              </div>
            </div>

            <!-- 对照表格 -->
            <div class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]">
              <table class="w-full min-w-[640px] text-xs">
                <thead class="bg-[hsl(var(--muted)/0.6)] text-left text-[hsl(var(--muted-foreground))]">
                  <tr>
                    <th class="w-9 px-3 py-2.5">
                      <input
                        type="checkbox"
                        class="h-3.5 w-3.5 cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
                        :checked="allVerifiableSelected"
                        :disabled="applying || !canWrite || verifiableWorks.length === 0"
                        title="全选/取消已过核验作品"
                        @change="toggleSelectAllVerifiable"
                      />
                    </th>
                    <th class="px-3 py-2.5">原目录 / 样例文件</th>
                    <th class="px-3 py-2.5">AI 识别与 TMDB 核验结果</th>
                    <th class="w-24 px-3 py-2.5 text-right">来源 / 耗时</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="w in result.items"
                    :key="w.work_key"
                    class="border-t border-[hsl(var(--border))] transition hover:bg-[hsl(var(--muted)/0.2)]"
                    :class="approvedSet.has(w.work_key) ? 'bg-violet-500/[0.04]' : ''"
                  >
                    <td class="px-3 py-2.5 align-top">
                      <input
                        type="checkbox"
                        class="mt-0.5 h-3.5 w-3.5 cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
                        :checked="approvedSet.has(w.work_key)"
                        :disabled="applying || !canWrite || !w.verified || !w.tmdb_id"
                        @change="toggleWork(w)"
                      />
                    </td>
                    <td class="max-w-[270px] px-3 py-2.5 align-top">
                      <div class="truncate font-mono text-[11.5px] font-medium text-[hsl(var(--foreground))]" :title="w.dir_rel || w.rel_path">
                        {{ w.dir_rel || w.rel_path }}
                      </div>
                      <div class="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                        <span class="truncate max-w-[190px]" :title="w.file_name">{{ w.file_name }}</span>
                        <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.2 font-mono text-[10px]">{{ w.item_count }} 条</span>
                      </div>
                    </td>
                    <td class="px-3 py-2.5 align-top">
                      <div v-if="w.verified && w.tmdb_id" class="flex flex-wrap items-center gap-1.5">
                        <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10.5px] font-medium">
                          {{ mediaTypeText(w.media_type || '') }}
                        </span>
                        <span class="font-semibold text-[hsl(var(--foreground))]">{{ w.title || '—' }}</span>
                        <span v-if="w.year" class="text-[hsl(var(--muted-foreground))]">({{ w.year }})</span>
                        <span class="rounded border border-emerald-500/30 bg-emerald-500/10 px-1.5 py-0.2 font-mono text-[10.5px] text-emerald-700 dark:text-emerald-300">
                          TMDB #{{ w.tmdb_id }}
                        </span>
                        <span class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
                          置信 {{ Math.round(w.confidence * 100) }}%
                        </span>
                      </div>
                      <div v-else class="font-medium text-amber-700 dark:text-amber-300">
                        未能通过 TMDB 核验{{ w.title ? `（AI 猜测：${w.title}）` : '' }}
                      </div>
                      <div
                        v-if="w.reason"
                        class="mt-1 line-clamp-2 text-[11px] text-[hsl(var(--muted-foreground))]"
                        :title="w.reason"
                      >
                        {{ w.reason }}
                      </div>
                    </td>
                    <td class="whitespace-nowrap px-3 py-2.5 text-right align-top">
                      <span class="inline-flex items-center rounded-full border px-2 py-0.5 text-[10.5px] font-medium" :class="aiStatusPillClass(w.ai_status)">
                        {{ aiStatusLabel(w.ai_status) }}
                      </span>
                      <div class="mt-1 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                        {{ (w.elapsed_ms / 1000).toFixed(1) }}s
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <!-- 底栏 -->
        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-5 py-3.5 text-xs">
          <div class="text-[hsl(var(--muted-foreground))]">
            <template v-if="!canWrite">
              当前账号缺少写权限（tasks:write），仅支持只读预览
            </template>
            <template v-else-if="result && result.items.length">
              已同意 <span class="font-semibold text-[hsl(var(--foreground))]">{{ approvedWorks.length }}</span> / {{ verifiableWorks.length }} 部可写入作品（共 {{ approvedItemCount }} 条 STRM）
            </template>
          </div>
          <div class="flex items-center gap-2">
            <Button variant="outline" size="sm" :disabled="applying" @click="emit('close')">取消</Button>
            <Button
              size="sm"
              :disabled="!canWrite || loading || applying || approvedWorks.length === 0"
              :title="!canWrite ? '缺少写权限（tasks:write），无法写入 NFO' : undefined"
              @click="handleApply"
            >
              <Loader2 v-if="applying" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Sparkles v-else class="mr-1.5 h-3.5 w-3.5" />
              同意已选 ({{ approvedWorks.length }} 部) 并写入 NFO
            </Button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
