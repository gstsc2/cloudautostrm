<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { AlertTriangle, FileX2, Flame, Info, Loader2, ShieldAlert, Trash2, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import {
  executeRecordDelete,
  executeStorageDelete,
  previewRecordDelete,
  previewStorageDelete,
} from '@/api/organizeHub'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type {
  ThoroughDeleteExecuteResult,
  ThoroughDeleteMode,
  ThoroughDeletePreviewResult,
} from '@/types/organizeHub'

export interface ThoroughDeleteTarget {
  kind: 'records' | 'files'
  record_ids?: string[]
  source_key?: string
  files?: Array<{ path: string; name?: string; fid?: string; is_dir?: boolean; size?: number; updated_at?: string | null }>
  title?: string
}

const props = defineProps<{
  open: boolean
  target: ThoroughDeleteTarget | null
}>()

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void
  (e: 'deleted', res: ThoroughDeleteExecuteResult): void
}>()

const { toast } = useToast()

const mode = ref<ThoroughDeleteMode>('record_only')
const pauseRelatedTasks = ref(true)
const confirmNonEmptyDir = ref(false)
const allowPermanentDelete = ref(false)
const loadingPreview = ref(false)
const executing = ref(false)
type DeletePreview = ThoroughDeletePreviewResult & { eligible_record_ids?: string[]; preview_token?: string; truncated?: boolean }
const preview = ref<DeletePreview | null>(null)

let previewReqSeq = 0
let previewController: AbortController | null = null

const isFilesMode = computed(() => props.target?.kind === 'files')
const requestKey = computed(() => JSON.stringify([props.open, props.target, mode.value]))
let previewKey = ''
const noMedia = computed(() => !isFilesMode.value && isDestructiveMediaMode.value &&
  preview.value && preview.value.local_file_count + preview.value.cloud_file_count === 0)
const isDestructiveMediaMode = computed(() => mode.value !== 'record_only')

const isBlockedByProtection = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.blocked_by_protection))
const isExceedsBatchLimit = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.exceeds_batch_limit))
const needsNonEmptyDirConfirm = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.has_non_empty_dir))
const needsPermanentConfirm = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.requires_permanent_confirm))
const showsSoftDeleteHint = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.will_soft_delete))

const submitDisabled = computed(() => {
  if (executing.value || loadingPreview.value || !preview.value) return true
  if (previewKey !== requestKey.value || preview.value.mode !== mode.value || noMedia.value) return true
  if (!isFilesMode.value && !preview.value.eligible_record_ids?.length) return true
  if (isDestructiveMediaMode.value && (!preview.value.preview_token || preview.value.truncated)) return true
  if (isBlockedByProtection.value || isExceedsBatchLimit.value) return true
  if (needsNonEmptyDirConfirm.value && !confirmNonEmptyDir.value) return true
  if (needsPermanentConfirm.value && !allowPermanentDelete.value) return true
  return false
})

function formatBytes(bytes?: number): string {
  const b = Number(bytes || 0)
  if (!Number.isFinite(b) || b <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let idx = 0
  let v = b
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024
    idx += 1
  }
  return `${v >= 100 || idx === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[idx]}`
}

const modeOptions = computed(() =>
  isFilesMode.value
    ? [
        {
          value: 'record_only' as ThoroughDeleteMode,
          title: '只清理过期的目录缓存',
          desc: '保留实际文件，只移除目录里已经失效的条目。',
          tone: 'neutral',
          icon: FileX2,
        },
        {
          value: 'record_and_media' as ThoroughDeleteMode,
          title: '删除网盘或本地文件并清理缓存',
          desc: '删除所选文件，并清理对应的播放链接和目录缓存。',
          tone: 'amber',
          icon: Trash2,
        },
        {
          value: 'thorough' as ThoroughDeleteMode,
          title: '删除文件并清理已核实的播放链接',
          desc: '还可以暂停关联的追剧任务，避免再次自动转存。',
          tone: 'red',
          icon: Flame,
        },
      ]
    : [
        {
          value: 'record_only' as ThoroughDeleteMode,
          title: '只删记录',
          desc: '保留所有本地正片、网盘文件和播放链接。',
          tone: 'neutral',
          icon: FileX2,
        },
        {
          value: 'record_and_media' as ThoroughDeleteMode,
          title: '删除记录和对应的正片',
          desc: '仅删除下方核对成功的文件和对应记录。本地文件删除后无法恢复。',
          tone: 'amber',
          icon: Trash2,
        },
        {
          value: 'thorough' as ThoroughDeleteMode,
          title: '同时清理已核实的播放链接',
          desc: '删除核对成功的文件、对应记录和播放链接，还可以暂停关联的追剧任务。',
          tone: 'red',
          icon: Flame,
        },
      ],
)

function abortPendingPreview() {
  if (previewController) {
    previewController.abort()
    previewController = null
  }
}

async function loadPreview() {
  if (!props.open || !props.target) return
  abortPendingPreview()
  preview.value = null
  const key = requestKey.value
  const seq = ++previewReqSeq
  const ctrl = new AbortController()
  previewController = ctrl
  loadingPreview.value = true
  confirmNonEmptyDir.value = false
  allowPermanentDelete.value = false
  try {
    const data =
      props.target.kind === 'records'
        ? await previewRecordDelete(
            { record_ids: props.target.record_ids || [], mode: mode.value },
            ctrl.signal,
          )
        : await previewStorageDelete(
            { source_key: props.target.source_key || '', items: props.target.files || [], mode: mode.value },
            ctrl.signal,
          )
    if (seq !== previewReqSeq || key !== requestKey.value || ctrl.signal.aborted) return
    if (data.mode !== mode.value) throw new Error('删除方式已变化，请重新预览')
    previewKey = key
    preview.value = data
  } catch (err: unknown) {
    if (seq !== previewReqSeq || ctrl.signal.aborted) return
    const code = (err as { code?: string; name?: string })?.code || (err as { name?: string })?.name
    if (code === 'ERR_CANCELED' || code === 'AbortError' || code === 'CanceledError') return
    toast.error(extractErrorMessage(err, '预览删除影响范围失败'))
  } finally {
    if (seq === previewReqSeq) {
      loadingPreview.value = false
      previewController = null
    }
  }
}

watch(
  () => [props.open, props.target],
  ([isOpen]) => {
    if (!isOpen || !props.target) {
      abortPendingPreview()
      preview.value = null
      ++previewReqSeq
      return
    }
    mode.value = props.target.kind === 'files' ? 'record_and_media' : 'record_only'
    pauseRelatedTasks.value = true
    confirmNonEmptyDir.value = false
    allowPermanentDelete.value = false
    preview.value = null
    void loadPreview()
  },
  { immediate: true, deep: true },
)

watch(mode, () => {
  if (props.open && props.target) void loadPreview()
})

onBeforeUnmount(() => {
  abortPendingPreview()
})

async function handleExecute() {
  if (!props.target || submitDisabled.value) return
  executing.value = true
  try {
    const binding = { preview_token: preview.value?.preview_token, truncated: Boolean(preview.value?.truncated) }
    const res =
      props.target.kind === 'records'
        ? await executeRecordDelete({
            ...binding,
            record_ids: preview.value?.eligible_record_ids || [],
            mode: mode.value,
            pause_related_tasks: pauseRelatedTasks.value && Boolean(preview.value?.related_tasks.length),
            allow_permanent_delete: allowPermanentDelete.value,
          })
        : await executeStorageDelete({
            ...binding,
            source_key: props.target.source_key || '',
            items: props.target.files || [],
            mode: mode.value,
            pause_related_tasks: pauseRelatedTasks.value && Boolean(preview.value?.related_tasks.length),
            allow_permanent_delete: allowPermanentDelete.value,
          })

    const parts = [
      res.deleted_records ? `记录 ${res.deleted_records}` : '',
      res.deleted_cloud ? `云盘 ${res.deleted_cloud}` : '',
      res.deleted_local ? `本地 ${res.deleted_local}` : '',
      res.deleted_strm ? `STRM ${res.deleted_strm}` : '',
      res.paused_tasks?.length ? `已暂停追剧 ${res.paused_tasks.length}` : '',
    ].filter(Boolean)

    if (res.ok) {
      toast.success(`清理完成：${parts.join(' · ') || '已处理'}`)
    } else {
      toast.info(`部分完成（有 ${res.errors.length} 条错误）`, { description: res.errors[0] })
    }
    emit('deleted', res)
    emit('update:open', false)
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行清理失败'))
    if (props.open) void loadPreview()
  } finally {
    executing.value = false
  }
}

function close() {
  abortPendingPreview()
  emit('update:open', false)
}
</script>

<template>
  <BaseModal
      :open="Boolean(open && target)"
      hide-header
      width="max-w-xl"
      z-class="z-[85]"
      @close="close"
    >
      <template v-if="open && target">
        <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="flex items-center gap-2">
            <ShieldAlert class="h-4 w-4 text-rose-500" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">
              确认删除范围{{ target.title ? ` · ${target.title}` : '' }}
            </h3>
          </div>
          <button
            type="button"
            class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
            @click="close"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="max-h-[70dvh] overflow-y-auto p-5 space-y-3.5">
          <p v-if="!isFilesMode" class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            跳过、失败、待确认的记录，以及无法确认由本次整理写入的文件，只能选择“只删记录”清理。原有本地正片不会被删除。
          </p>
          <div class="space-y-2">
            <button
              v-for="opt in modeOptions"
              :key="opt.value"
              type="button"
              :disabled="executing"
              class="flex w-full items-start gap-3 rounded-xl border p-3 text-left transition cursor-pointer"
              :class="
                mode === opt.value
                  ? opt.tone === 'red'
                    ? 'border-rose-500 bg-rose-500/10 ring-1 ring-rose-500/40'
                    : opt.tone === 'amber'
                      ? 'border-amber-500 bg-amber-500/10 ring-1 ring-amber-500/40'
                      : 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.5)]'
              "
              @click="mode = opt.value"
            >
              <component
                :is="opt.icon"
                class="mt-0.5 h-4 w-4 shrink-0"
                :class="opt.tone === 'red' ? 'text-rose-500' : opt.tone === 'amber' ? 'text-amber-500' : 'text-[hsl(var(--muted-foreground))]'"
              />
              <div class="min-w-0 flex-1">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.title }}</div>
                <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
              </div>
            </button>
          </div>

          <!-- 影响范围实时预览 -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 text-xs space-y-2.5">
            <div class="flex items-center justify-between">
              <span class="font-semibold text-[hsl(var(--foreground))]">影响范围预览</span>
              <Loader2 v-if="loadingPreview" class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
            </div>
            <button v-if="!preview && !loadingPreview" type="button" class="underline" @click="loadPreview">
              还没有可用的预览，点击重试
            </button>
            <template v-if="preview">
              <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">选中条目</div>
                  <div class="mt-0.5 font-semibold">{{ preview.record_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">将删网盘文件</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.cloud_file_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">将删本地正片</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.local_file_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">将删播放链接</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.strm_file_count }}</div>
                </div>
              </div>
              <div v-if="!isFilesMode && isDestructiveMediaMode && preview.local_files.length" class="space-y-1">
                <strong>将删除以下本地正片，执行前会再次核对</strong>
                <ul class="max-h-32 overflow-y-auto break-all">
                  <li v-for="path in preview.local_files" :key="path">{{ path }}</li>
                </ul>
              </div>
              <div v-if="!isFilesMode && isDestructiveMediaMode && preview.cloud_files.length" class="space-y-1">
                <strong>将删除以下网盘文件</strong>
                <ul class="max-h-32 overflow-y-auto break-all">
                  <li v-for="file in preview.cloud_files" :key="file.account_name + file.fid">{{ file.account_name }} · {{ file.path }}</li>
                </ul>
              </div>
              <div
                v-if="isDestructiveMediaMode && ((preview.dir_count || 0) > 0 || (preview.recursive_total_bytes || 0) > 0)"
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--card))] px-2.5 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
              >
                <span>
                  涉及文件夹 <strong class="text-[hsl(var(--foreground))]">{{ preview.dir_count || 0 }}</strong> 个 ·
                  预计影响文件 <strong class="text-[hsl(var(--foreground))]">{{ preview.recursive_file_count || 0 }}</strong> 个
                </span>
                <span>
                  总体积 <strong class="text-[hsl(var(--foreground))]">{{ formatBytes(preview.recursive_total_bytes) }}</strong>
                </span>
              </div>

              <!-- 受保护目录红色阻断 -->
              <div
                v-if="isBlockedByProtection"
                data-testid="delete-protection-blocked"
                class="rounded-lg border border-rose-500/40 bg-rose-500/12 p-2.5 text-[11.5px] text-rose-700 dark:text-rose-300 space-y-1"
              >
                <div class="flex items-center gap-1.5 font-semibold">
                  <ShieldAlert class="h-4 w-4 shrink-0" />
                  <span>选中了受保护的目录或它的上级目录，无法删除</span>
                </div>
                <ul class="list-disc pl-5 space-y-0.5 text-[11px]">
                  <li v-for="(c, idx) in preview.protected_conflicts || []" :key="idx">
                    {{ c.path }} 属于受保护目录“{{ c.protected_root }}”（{{ c.reason }}）
                  </li>
                </ul>
              </div>

              <p v-if="isDestructiveMediaMode && preview.truncated" role="alert" class="text-sm text-rose-600">
                预览已截断，文件超过 5,000 个。请缩小范围后重新预览。
              </p>
              <!-- 超过单批上限阻断 -->
              <div
                v-if="isExceedsBatchLimit"
                data-testid="delete-batch-limit-blocked"
                class="flex items-start gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-2.5 text-[11.5px] text-rose-700 dark:text-rose-300"
              >
                <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
                <span>单次最多删除 {{ preview.max_batch || 50 }} 项（当前已选 {{ preview.record_count }} 项），请分批勾选后再执行。</span>
              </div>

              <!-- 软删除隔离区友好提示（如天翼云盘） -->
              <div
                v-if="showsSoftDeleteHint && !isBlockedByProtection"
                data-testid="delete-soft-recycle-hint"
                class="flex items-start gap-2 rounded-lg border border-sky-500/35 bg-sky-500/10 p-2.5 text-[11.5px] text-sky-700 dark:text-sky-300"
              >
                <Info class="mt-0.5 h-4 w-4 shrink-0" />
                <span>文件会移入网盘的 /_回收 目录，保留 30 天，期间可以还原。</span>
              </div>

              <!-- 含非空文件夹二次确认 -->
              <div
                v-if="needsNonEmptyDirConfirm && !isBlockedByProtection && !isExceedsBatchLimit"
                data-testid="delete-non-empty-dir-confirm"
                class="rounded-lg border border-amber-500/35 bg-amber-500/10 p-2.5"
              >
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="confirmNonEmptyDir" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-amber-500" />
                  <span class="flex items-center gap-1 text-[11.5px] font-medium text-amber-800 dark:text-amber-300">
                    <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
                    我已核对文件夹内的 {{ preview.recursive_file_count || 0 }} 个文件（{{ formatBytes(preview.recursive_total_bytes) }}），确认全部删除
                  </span>
                </label>
              </div>

              <!-- 无回收站的网盘需再次确认 -->
              <div
                v-if="needsPermanentConfirm && !isBlockedByProtection && !isExceedsBatchLimit"
                data-testid="delete-permanent-confirm"
                class="rounded-lg border border-rose-500/40 bg-rose-500/12 p-2.5"
              >
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="allowPermanentDelete" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-rose-600" />
                  <span class="text-[11.5px] font-semibold text-rose-700 dark:text-rose-300">
                    所选网盘没有回收站，我确认删除这些文件，删除后无法恢复
                  </span>
                </label>
              </div>

              <div v-if="mode === 'thorough' && preview.related_tasks.length" class="rounded-lg border border-rose-500/30 bg-rose-500/8 p-2.5 space-y-1.5">
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="pauseRelatedTasks" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-rose-500" />
                  <span class="text-[11.5px] font-medium text-rose-700 dark:text-rose-300">
                    同时暂停关联的 {{ preview.related_tasks.length }} 个追剧任务，避免再次转存
                  </span>
                </label>
                <div class="flex flex-wrap gap-1 pl-5">
                  <span
                    v-for="t in preview.related_tasks"
                    :key="t.id"
                    class="rounded-full bg-[hsl(var(--card))] px-2 py-0.5 text-[10.5px] text-[hsl(var(--foreground))]"
                  >
                    #{{ t.id }} {{ t.taskname }} ({{ t.enabled ? '运行中' : '已暂停' }})
                  </span>
                </div>
              </div>

              <div v-for="(w, i) in preview.warnings" :key="i" class="flex items-start gap-1.5 text-[11px] text-amber-700 dark:text-amber-300">
                <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{{ w }}</span>
              </div>
            </template>
          </div>
        </div>

        <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button type="button" variant="outline" size="sm" @click="close">取消</Button>
          <Button
            type="button"
            size="sm"
            :variant="mode === 'thorough' || needsPermanentConfirm ? 'destructive' : 'default'"
            :disabled="submitDisabled"
            @click="handleExecute"
          >
            <Loader2 v-if="executing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            {{ noMedia ? '没有可删除的文件' : mode === 'record_only' ? (isFilesMode ? '确认清理缓存' : '确认只删记录') : '确认删除所列文件' }}
          </Button>
        </div>
      </template>
    </BaseModal>
</template>
