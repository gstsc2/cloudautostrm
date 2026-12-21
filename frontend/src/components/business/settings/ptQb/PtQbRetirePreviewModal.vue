<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CheckCircle2, Loader2, RefreshCw, ShieldAlert, Trash2 } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  extractPtQbErrorMessage,
  isPtQbAbortError,
  retirePtQbTorrents,
  type PtRetireCandidate,
} from '@/api/ptQbPlugin'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
  canRun: boolean
}>()

const emit = defineEmits<{
  close: []
  executed: []
}>()

const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const executing = ref(false)
const errorText = ref('')
const items = ref<PtRetireCandidate[]>([])

let reqSeq = 0
let abortController: AbortController | null = null

const willRetireItems = computed(() => items.value.filter((item) => item.will_retire))
const willDeleteFileCount = computed(() => items.value.filter((item) => item.will_retire && item.will_delete_files).length)
const keptCount = computed(() => items.value.length - willRetireItems.value.length)

function abortInFlight() {
  if (abortController) {
    abortController.abort()
    abortController = null
  }
}

async function runPreview() {
  abortInFlight()
  const seq = ++reqSeq
  const controller = new AbortController()
  abortController = controller
  loading.value = true
  errorText.value = ''
  try {
    const res = await retirePtQbTorrents(true, controller.signal)
    if (seq !== reqSeq) return
    items.value = res.items || []
  } catch (err) {
    if (seq !== reqSeq || isPtQbAbortError(err)) return
    errorText.value = extractPtQbErrorMessage(err, '获取退种预演结果失败')
  } finally {
    if (seq === reqSeq) {
      loading.value = false
    }
  }
}

async function handleExecuteRetire() {
  if (!props.canRun || executing.value || willRetireItems.value.length === 0) return
  const deleteNote =
    willDeleteFileCount.value > 0
      ? `其中 ${willDeleteFileCount.value} 条已确认全部视频存在媒体库硬链接，将同步清理下载目录源文件；其余仅从 qBittorrent 移除任务。`
      : '本次仅从 qBittorrent 移除达标任务，不会删除任何本地磁盘文件。'
  const confirmed = await confirmDialog({
    title: `确认执行达标退种（共 ${willRetireItems.value.length} 条）`,
    description: `${deleteNote}确认后将立即按预演策略执行，请核对列表明细。`,
    confirmText: '确认执行退种',
    variant: willDeleteFileCount.value > 0 ? 'destructive' : 'default',
  })
  if (!confirmed) return

  executing.value = true
  try {
    const res = await retirePtQbTorrents(false)
    items.value = res.items || []
    const retiredCount = items.value.filter((item) => item.will_retire).length
    toast.success(`已完成达标退种处理（命中 ${retiredCount} 条）`)
    emit('executed')
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '执行达标退种失败'))
  } finally {
    executing.value = false
  }
}

function handleClose() {
  abortInFlight()
  emit('close')
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      void runPreview()
    } else {
      abortInFlight()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  abortInFlight()
})
</script>

<template>
  <BaseModal
    :open="open"
    title="达标退种预演与确认执行"
    subtitle="先预演核对每一条种子的保种时长、分享率与硬链核验状态，确认后再执行真实退种"
    width="max-w-4xl"
    z-class="z-[90]"
    @close="handleClose"
  >
    <div class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200">
        <div class="flex items-start gap-2">
          <ShieldAlert class="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            双门锁保护：仅在达标且全部视频文件经系统核验存在媒体库硬链接时，才允许同步清理源文件；未确认硬链的任务自动拦截删文件。
          </span>
        </div>
        <Button type="button" variant="outline" size="sm" class="h-7 shrink-0 text-xs" :disabled="loading" @click="runPreview">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          重新预演
        </Button>
      </div>

      <div class="flex flex-wrap items-center gap-2 text-xs">
        <Badge variant="outline">评估任务 {{ items.length }} 条</Badge>
        <Badge :variant="willRetireItems.length > 0 ? 'default' : 'secondary'">
          预计退种 {{ willRetireItems.length }} 条
        </Badge>
        <Badge variant="secondary">保留保种 {{ keptCount }} 条</Badge>
        <Badge v-if="willDeleteFileCount > 0" variant="destructive">
          同步清理源文件 {{ willDeleteFileCount }} 条
        </Badge>
      </div>

      <div
        v-if="errorText"
        class="rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
      >
        {{ errorText }}
      </div>

      <div v-if="loading" class="flex items-center justify-center gap-2 py-12 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" />
        正在核验 qBittorrent 任务保种指标与硬链状态...
      </div>

      <div
        v-else-if="items.length === 0"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-10 text-center text-xs text-[hsl(var(--muted-foreground))]"
      >
        当前下载器中没有可评估的种子任务。
      </div>

      <div v-else class="overflow-x-auto rounded-xl border border-[hsl(var(--border)/0.8)]">
        <table class="w-full min-w-[680px] border-collapse text-left text-xs">
          <thead class="bg-[hsl(var(--muted)/0.45)] text-[11px] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2.5 font-medium">种子名称</th>
              <th class="px-3 py-2.5 font-medium">保种时长</th>
              <th class="px-3 py-2.5 font-medium">分享率</th>
              <th class="px-3 py-2.5 font-medium">硬链核验</th>
              <th class="px-3 py-2.5 font-medium">预演结论</th>
              <th class="px-3 py-2.5 font-medium">判定说明</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.55)]">
            <tr v-for="row in items" :key="row.infohash" class="hover:bg-[hsl(var(--muted)/0.2)]">
              <td class="max-w-[240px] px-3 py-2.5">
                <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="row.name">
                  {{ row.name }}
                </div>
                <div class="mt-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ row.infohash.slice(0, 12) }}
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 text-[hsl(var(--foreground))]">
                {{ row.seeding_hours.toFixed(1) }} 小时
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 font-mono text-[hsl(var(--foreground))]">
                {{ row.ratio.toFixed(2) }}
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <span
                  v-if="row.hardlink_verified"
                  class="inline-flex items-center gap-1 rounded-full bg-emerald-500/12 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                >
                  <CheckCircle2 class="h-3 w-3" />
                  已核验硬链
                </span>
                <span
                  v-else
                  class="inline-flex items-center rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
                >
                  未核验
                </span>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <Badge v-if="row.will_retire && row.will_delete_files" variant="destructive" class="text-[10px]">
                  退种并删源
                </Badge>
                <Badge v-else-if="row.will_retire" variant="default" class="text-[10px]">
                  仅移出任务
                </Badge>
                <Badge v-else variant="outline" class="text-[10px]">
                  继续保种
                </Badge>
              </td>
              <td class="px-3 py-2.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ row.reason }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <template #footer>
      <Button type="button" variant="outline" size="sm" @click="handleClose">关闭</Button>
      <Button
        type="button"
        size="sm"
        :variant="willDeleteFileCount > 0 ? 'destructive' : 'default'"
        :disabled="!canRun || loading || executing || willRetireItems.length === 0"
        @click="handleExecuteRetire"
      >
        <Loader2 v-if="executing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
        <Trash2 v-else class="mr-1.5 h-3.5 w-3.5" />
        确认立即退种（{{ willRetireItems.length }} 条）
      </Button>
    </template>
  </BaseModal>
</template>
