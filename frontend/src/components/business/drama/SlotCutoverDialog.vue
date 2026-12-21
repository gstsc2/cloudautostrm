<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useQueryClient } from '@tanstack/vue-query'
import { CircleCheck, CircleHelp, ListChecks, Loader2, RefreshCw } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { confirmSlotCutover, fetchSlotCutoverPreview, fetchSlotCutoverStatus, rollbackSlotCutover } from '@/api/tasks'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { parseServerDate } from '@/lib/datetime'
import { useAuthStore } from '@/stores/auth'
import type { SlotCutoverPreviewOut, SlotCutoverStatusOut, TaskItem } from '@/types/tasks'

const props = defineProps<{ open: boolean; task: Pick<TaskItem, 'id' | 'task_uid' | 'taskname'> }>()
const emit = defineEmits<{ close: [] }>()
const auth = useAuthStore()
const { toast } = useToast()
const queryClient = useQueryClient()
const status = ref<SlotCutoverStatusOut | null>(null)
const preview = ref<SlotCutoverPreviewOut | null>(null)
const loading = ref(false)
const submitting = ref(false)
const message = ref('')
const expired = ref(false)
let reqSeq = 0
let controller: AbortController | undefined
let expiryTimer: ReturnType<typeof setTimeout> | undefined

const blockerLabels = new Map([
  ['EVIDENCE_INCOMPLETE', '文件记录还不完整，请完成转存目录扫描后再核对。'],
  ['ORPHAN_TASK_ROW', '分集记录与当前任务不匹配，请检查分享链接。'],
  ['SLOT_IDENTITY_CONFLICT', '同一集的文件信息不一致。'],
  ['UNRESOLVED_CONFLICT', '还有分集记录互相冲突。'],
  ['AMBIGUOUS_ORDINAL_OR_S00_COLLISION', '部分文件的季数或集数无法确定。'],
  ['UNANCHORED_PATH_OR_NULL_FID', '部分记录找不到对应的网盘文件。'],
  ['STITCHED_QUALITY_FID_MISMATCH', '部分文件的大小或画质与原记录不符。'],
  ['SHARED_FID_POLLUTION', '同一个文件对应了不同的分集记录。'],
  ['COVERAGE_REGRESSION', '升级后可能少显示部分剧集。'],
])

const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const verification = computed(() => preview.value?.verification ?? status.value?.verification)
const blockers = computed(() => [...new Set(verification.value?.blockers?.map(code =>
  blockerLabels.get(code) ?? '部分分集记录暂时无法确认，请稍后重新核对。',
))])
const mode = computed(() => {
  switch (status.value?.read_route) {
    case 'v2': return '新版分集模式'
    case 'legacy': return '经典记录模式'
    case 'legacy_protected': return '经典记录模式（保护中）'
    default: return '待确认'
  }
})
const inProgress = computed(() => !!status.value?.active_op_id ||
  ['draining', 'frozen', 'verifying'].includes(status.value?.phase ?? ''))
const canRollback = computed(() => status.value?.read_route === 'v2' && status.value.phase === 'active' && !inProgress.value)
const canConfirm = computed(() => preview.value?.can_confirm === true && !!preview.value.preview_token?.trim()
  && preview.value.verification?.verified === true && !blockers.value.length && !expired.value)
const heading = computed(() => {
  if (message.value) return message.value
  if (loading.value) return '正在核对分集记录…'
  if (submitting.value || inProgress.value) return '正在切换模式，请稍后查看结果。'
  if (canRollback.value) return '新版分集记录已启用。切回后会按经典模式读取进度。'
  if (canConfirm.value) return '核对通过，可安全升级'
  if (expired.value) return '核对结果已过期，请重新核对。'
  if (blockers.value.length) return '发现以下问题，暂不可升级'
  if (status.value?.read_route === 'legacy_protected') return '经典模式下部分记录待核对，已暂停自动写入。'
  if (preview.value?.verification?.verified && !preview.value.can_confirm) return '记录核对一致，当前任务暂未开放升级。'
  return '这个任务暂不可升级，请稍后重新核对。'
})

function reset() {
  reqSeq++
  controller?.abort()
  clearTimeout(expiryTimer)
  loading.value = false
  submitting.value = false
  expired.value = false
  status.value = null
  preview.value = null
  message.value = ''
}

function matchesTask(data: { task_id: number; task_uid: string }) {
  return data.task_id === props.task.id && data.task_uid === props.task.task_uid
}

function expiresAt() {
  return parseServerDate(preview.value?.expires_at)?.getTime() ?? 0
}

async function load() {
  reset()
  if (!props.open) return
  const seq = reqSeq
  controller = new AbortController()
  const { signal } = controller
  loading.value = true
  try {
    const current = await fetchSlotCutoverStatus(props.task.id, signal)
    if (seq !== reqSeq) return
    if (!matchesTask(current)) {
      message.value = '任务已变更，请关闭后重新打开。'
      return
    }
    status.value = current
    // 切回只需要当前状态，不依赖升级核对是否可用。
    if (current.read_route !== 'legacy' || current.phase !== 'idle' || current.active_op_id) return
    const result = await fetchSlotCutoverPreview(current.task_id, signal)
    if (seq !== reqSeq) return
    if (!matchesTask(result) || result.read_route !== current.read_route || result.phase !== current.phase
      || result.active_op_id || result.route_epoch !== current.route_epoch || result.binding_version !== current.binding_version
      || result.data_epoch !== current.data_epoch || result.fence_epoch !== current.fence_epoch) {
      status.value = null
      message.value = '分集记录已变更，请重新核对。'
      return
    }
    preview.value = result
    if (result.can_confirm) {
      const remaining = expiresAt() - Date.now()
      if (remaining <= 0) expired.value = true
      else expiryTimer = setTimeout(() => { expired.value = true }, remaining)
    }
  } catch {
    if (seq === reqSeq) message.value = '暂时无法核对分集记录，请稍后重试。'
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

async function submit() {
  const current = status.value
  if (!current || !matchesTask(current) || !canWrite.value || submitting.value || loading.value || message.value) return
  const rollback = canRollback.value
  const checked = preview.value
  const seq = reqSeq
  submitting.value = true
  try {
    const input = { task_uid: current.task_uid, expected_route_epoch: current.route_epoch }
    let result
    if (rollback) {
      result = await rollbackSlotCutover(current.task_id, input)
    } else {
      if (!canConfirm.value || !checked?.preview_token) return
      if (expiresAt() <= Date.now()) {
        expired.value = true
        return
      }
      result = await confirmSlotCutover(current.task_id, {
        ...input, preview_token: checked.preview_token, expected_binding_version: checked.binding_version,
      })
    }
    if (seq !== reqSeq) return
    const switched = rollback ? ['legacy', 'legacy_protected'].includes(result.read_route) : result.read_route === 'v2'
    if (!matchesTask(result) || result.action !== (rollback ? 'rollback' : 'activate')
      || (result.status === 'committed' && !switched)) {
      message.value = '无法确认当前任务的切换结果，请重新核对。'
    } else if (result.status === 'running') {
      message.value = '正在切换模式，请稍后重新核对。'
      toast.info(message.value)
    } else if (result.status === 'committed') {
      if (result.read_route === 'legacy_protected') {
        toast.info('已切回经典模式，部分记录待核对，已暂停自动写入')
      } else toast.success(rollback ? '已切回经典记录模式' : '已升级到新版分集模式')
      void queryClient.invalidateQueries({ queryKey: ['tasks'] })
      await load()
    } else {
      message.value = '本次切换未完成，请重新核对。'
      toast.error(message.value)
    }
  } catch {
    if (seq !== reqSeq) return
    message.value = '未能确认切换结果，请重新核对当前模式。'
    toast.error(message.value)
  } finally {
    if (seq === reqSeq) submitting.value = false
  }
}

watch([() => props.open, () => props.task.id, () => props.task.task_uid], load, { immediate: true })
onBeforeUnmount(reset)
</script>

<template>
  <BaseModal
    :open="open"
    title="分集记录升级核对"
    :subtitle="task.taskname"
    :icon="ListChecks"
    size="sm"
    z-class="z-[80]"
    content-class="self-center"
    :show-close="!submitting"
    :close-on-backdrop="!submitting"
    :close-on-esc="!submitting"
    @close="emit('close')"
  >
    <div class="space-y-4 text-sm leading-relaxed">
      <p v-if="status && !message" class="font-medium">当前使用：{{ mode }}</p>
      <div class="modal-inset space-y-2 rounded-2xl p-4" role="status" aria-live="polite">
        <div class="flex items-start gap-2 font-medium">
          <Loader2 v-if="loading || submitting" class="mt-0.5 h-5 w-5 shrink-0 animate-spin" />
          <CircleCheck v-else-if="!message && (canConfirm || canRollback)" class="mt-0.5 h-5 w-5 shrink-0 text-emerald-600 dark:text-emerald-400" />
          <CircleHelp v-else class="mt-0.5 h-5 w-5 shrink-0 text-amber-600 dark:text-amber-300" />
          {{ heading }}
        </div>
        <template v-if="!loading && !submitting && !message">
          <p v-if="verification?.physical_files && verification.covered_pairs" class="text-xs text-[hsl(var(--muted-foreground))]">
            核对了 {{ verification.physical_files }} 个文件，涉及 {{ verification.covered_pairs }} 集
          </p>
          <ul v-if="blockers.length" class="list-disc space-y-1 pl-5 text-xs">
            <li v-for="item in blockers" :key="item">{{ item }}</li>
          </ul>
          <p v-if="blockers.length" class="pt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            暂不可升级不影响正常追剧与洗版，任务将继续按经典记录模式稳定运行；如提示文件记录不完整，可先点击卡片「运行」完成一次目录扫描后再点「重新核对」。
          </p>
        </template>
      </div>
      <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
        升级或切回只改变本地读取分集记录的方式，不会移动、重命名或删除网盘和本地的影片文件。
      </p>
      <p v-if="!canWrite" class="text-xs">你可以查看核对结果，切换模式需要任务编辑权限。</p>
    </div>
    <template #footer>
      <Button type="button" variant="outline" size="sm" class="rounded-full" :disabled="loading || submitting" @click="load">
        <RefreshCw class="mr-1.5 h-3.5 w-3.5" />重新核对
      </Button>
      <Button
        v-if="canWrite && !message && (canRollback || canConfirm)"
        type="button" size="sm" class="rounded-full" :disabled="submitting || loading" @click="submit"
      >
        {{ canRollback ? '一键切回经典模式' : '确认升级' }}
      </Button>
    </template>
  </BaseModal>
</template>
