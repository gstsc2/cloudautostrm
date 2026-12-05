<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { AlertTriangle, FileX2, Flame, Loader2, ShieldAlert, Trash2, X } from 'lucide-vue-next'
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
  files?: Array<{ path: string; name?: string; fid?: string; is_dir?: boolean }>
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
const loadingPreview = ref(false)
const executing = ref(false)
const preview = ref<ThoroughDeletePreviewResult | null>(null)

const isFilesMode = computed(() => props.target?.kind === 'files')

const modeOptions = computed(() =>
  isFilesMode.value
    ? [
        {
          value: 'record_only' as ThoroughDeleteMode,
          title: '仅清过期目录缓存（安全）',
          desc: '不删实际文件，仅移除本地目录缓存中的残留幽灵项。',
          tone: 'neutral',
          icon: FileX2,
        },
        {
          value: 'record_and_media' as ThoroughDeleteMode,
          title: '删云盘/本地媒体文件 + 清缓存',
          desc: '将所选文件移入网盘回收站（或删本地文件），并立即清本层缓存防残留。',
          tone: 'amber',
          icon: Trash2,
        },
        {
          value: 'thorough' as ThoroughDeleteMode,
          title: '彻底清理防复活（媒体 + STRM/NFO + 暂停追剧）',
          desc: '连根清理媒体文件与本地 .strm/.nfo，并可同步暂停关联追剧任务防止自动重拉。',
          tone: 'red',
          icon: Flame,
        },
      ]
    : [
        {
          value: 'record_only' as ThoroughDeleteMode,
          title: '① 仅删整理记录（默认最安全）',
          desc: '只从整理历史列表中移除记录，不碰任何云盘/本地媒体文件与 STRM。',
          tone: 'neutral',
          icon: FileX2,
        },
        {
          value: 'record_and_media' as ThoroughDeleteMode,
          title: '② 删记录 + 网盘/本地媒体文件',
          desc: '移除记录并把对应云盘文件移入回收站（或删本地文件），立即清理目录缓存。',
          tone: 'amber',
          icon: Trash2,
        },
        {
          value: 'thorough' as ThoroughDeleteMode,
          title: '③ 彻底清理防复活（连根清除 + 暂停关联追剧）',
          desc: '同步清除记录、云盘/本地媒体文件、本地 .strm/.nfo，并可暂停关联追剧任务防复活。',
          tone: 'red',
          icon: Flame,
        },
      ],
)

async function loadPreview() {
  if (!props.open || !props.target) return
  loadingPreview.value = true
  try {
    if (props.target.kind === 'records') {
      preview.value = await previewRecordDelete({
        record_ids: props.target.record_ids || [],
        mode: mode.value,
      })
    } else {
      preview.value = await previewStorageDelete({
        source_key: props.target.source_key || '',
        items: props.target.files || [],
        mode: mode.value,
      })
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '预览删除影响范围失败'))
  } finally {
    loadingPreview.value = false
  }
}

watch(
  () => [props.open, props.target],
  ([isOpen]) => {
    if (!isOpen || !props.target) return
    mode.value = props.target.kind === 'files' ? 'record_and_media' : 'record_only'
    pauseRelatedTasks.value = true
    preview.value = null
    void loadPreview()
  },
  { immediate: true },
)

watch(mode, () => {
  if (props.open && props.target) void loadPreview()
})

async function handleExecute() {
  if (!props.target) return
  executing.value = true
  try {
    const res =
      props.target.kind === 'records'
        ? await executeRecordDelete({
            record_ids: props.target.record_ids || [],
            mode: mode.value,
            pause_related_tasks: pauseRelatedTasks.value,
          })
        : await executeStorageDelete({
            source_key: props.target.source_key || '',
            items: props.target.files || [],
            mode: mode.value,
            pause_related_tasks: pauseRelatedTasks.value,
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
  } finally {
    executing.value = false
  }
}

function close() {
  emit('update:open', false)
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && target"
      class="fixed inset-0 z-[85] flex items-end justify-center bg-black/45 p-2 backdrop-blur-[4px] sm:items-center sm:p-5"
      @click.self="close"
    >
      <div class="modal-surface flex max-h-[91dvh] w-full max-w-xl flex-col overflow-hidden rounded-[24px] sm:max-h-[88vh] sm:rounded-[28px]">
        <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="flex items-center gap-2">
            <ShieldAlert class="h-4 w-4 text-rose-500" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">
              选择清理档位{{ target.title ? ` · ${target.title}` : '' }}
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

        <div class="max-h-[70vh] overflow-y-auto p-5 space-y-3.5">
          <!-- 三档单选卡片 -->
          <div class="space-y-2">
            <button
              v-for="opt in modeOptions"
              :key="opt.value"
              type="button"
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
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 text-xs space-y-2">
            <div class="flex items-center justify-between">
              <span class="font-semibold text-[hsl(var(--foreground))]">影响范围预览</span>
              <Loader2 v-if="loadingPreview" class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
            </div>
            <template v-if="preview">
              <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">选中条目</div>
                  <div class="mt-0.5 font-semibold">{{ preview.record_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">云盘媒体</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.cloud_file_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">本地媒体</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.local_file_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">本地 STRM</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'thorough' ? preview.strm_file_count : 0 }}</div>
                </div>
              </div>

              <div v-if="mode === 'thorough' && preview.related_tasks.length" class="rounded-lg border border-rose-500/30 bg-rose-500/8 p-2.5 space-y-1.5">
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="pauseRelatedTasks" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-rose-500" />
                  <span class="text-[11.5px] font-medium text-rose-700 dark:text-rose-300">
                    同时自动暂停关联的 {{ preview.related_tasks.length }} 个追剧任务（防止容器下次定时巡检重新转存复活）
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
            :variant="mode === 'thorough' ? 'destructive' : 'default'"
            :disabled="executing || loadingPreview"
            @click="handleExecute"
          >
            <Loader2 v-if="executing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            {{ mode === 'thorough' ? '确认彻底清理' : mode === 'record_and_media' ? '确认删除媒体' : '确认清理' }}
          </Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
