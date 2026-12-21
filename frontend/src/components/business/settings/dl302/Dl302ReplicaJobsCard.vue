<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { RefreshCw } from 'lucide-vue-next'
import { changeReplicaJob, fetchReplicaJobs, type ReplicaJobsPage } from '@/api/dl302'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import { replicaJobReason, replicaJobTypes } from './dl302Guides'
import { getDriveTypeLabel } from '@/utils/driveType'

const { toast } = useToast()
const data = ref<ReplicaJobsPage>()
const priority = ref('')
const state = ref('')
const inFlight = ref(false)
const failed = ref(false)
let refreshTimer: ReturnType<typeof setTimeout> | undefined
const controller = new AbortController()
const { signal } = controller
onBeforeUnmount(() => {
  controller.abort()
  clearTimeout(refreshTimer)
})
const counters = { pending: '待处理', blocked: '已暂停', running: '执行中', completed: '已完成', failed: '失败' }
const priorities = { '': '全部', ...replicaJobTypes }
const states = { '': '全部', failed: '失败', pending: '排队中', blocked: '已暂停', completed: '已完成', cancelled: '已取消' }
const labels: Record<string, string> = {
  discovered: '排队中', queued: '排队中', completed: '已完成', verified: '已完成', ready: '已完成',
  failed: '失败', cancelled: '已取消', uncertain: '待核对', blocked: '已暂停', planned: '已计划', retry_wait: '等待重试',
}

async function load(page = 1, action?: 'retry' | 'cancel' | 'run-once', id?: number) {
  if (inFlight.value || signal.aborted) return
  inFlight.value = true
  failed.value = false
  try {
    if (action) {
      await changeReplicaJob(action, signal, id)
      if (signal.aborted) return
      toast.success(action === 'run-once' ? '已提交后台任务' : action === 'cancel' ? '任务已取消' : '已重新排队')
    }
    const result = await fetchReplicaJobs({ page, state: state.value || undefined, priority: priority.value || undefined }, signal)
    if (signal.aborted) return
    data.value = result
    clearTimeout(refreshTimer)
    if (action === 'run-once' || result.summary.running > 0) {
      refreshTimer = setTimeout(() => load(result.page), 3000)
    }
  } catch {
    if (!signal.aborted) {
      failed.value = true
      toast.error('任务列表未更新，请刷新重试')
    }
  } finally {
    inFlight.value = false
  }
}
onMounted(() => load())
</script>

<template>
  <section class="min-w-0 space-y-3 rounded-2xl border bg-card p-4 text-xs" :aria-busy="inFlight">
    <div class="flex flex-wrap items-center gap-2">
      <h3 class="mr-auto text-sm font-semibold">子号复制队列</h3>
      <Button size="sm" variant="outline" :disabled="inFlight" @click="load(data?.page)">
        <RefreshCw class="mr-1 size-3.5" />刷新列表
      </Button>
      <Button size="sm" :disabled="inFlight" @click="load(1, 'run-once')">立即执行一批</Button>
    </div>
    <div class="flex flex-wrap gap-2">
      <span v-for="(label, key) in counters" :key="key" class="rounded-full bg-muted px-3 py-1.5">
        {{ label }} <b class="ml-1 tabular-nums">{{ data?.summary[key] ?? '—' }}</b>
      </span>
    </div>
    <div class="flex flex-wrap items-center gap-1">
      <span class="mr-2 text-muted-foreground">优先级</span>
      <Button v-for="(label, key) in priorities" :key="key" class="h-7 rounded-full px-2.5 text-xs"
        :variant="priority === key ? 'secondary' : 'ghost'" :aria-pressed="priority === key"
        :disabled="inFlight" @click="priority = key; load()">{{ label }}</Button>
    </div>
    <div class="flex flex-wrap items-center gap-1">
      <span class="mr-2 text-muted-foreground">状态</span>
      <Button v-for="(label, key) in states" :key="key" class="h-7 rounded-full px-2.5 text-xs"
        :variant="state === key ? 'secondary' : 'ghost'" :aria-pressed="state === key"
        :disabled="inFlight" @click="state = key; load()">{{ label }}</Button>
    </div>
    <p v-if="failed" role="alert">暂时无法获取任务，请刷新列表。</p>
    <p v-else-if="!data || !data.items.length" class="py-6 text-center text-muted-foreground">
      {{ inFlight ? '正在读取任务…' : priority || state ? '没有符合筛选条件的任务' : '暂无待处理的后台复制或影片核对任务' }}
    </p>
    <div v-else class="overflow-x-auto">
      <table class="w-full min-w-[640px] text-left">
        <thead class="text-muted-foreground">
          <tr><th v-for="label in ['优先级与类型', '网盘与路径', '状态与重试', '更新时间', '操作']" :key="label" class="p-2 font-medium">{{ label }}</th></tr>
        </thead>
        <tbody>
          <tr v-for="job in data.items" :key="job.id" class="border-t">
            <td class="p-2 font-medium">{{ replicaJobTypes[job.priority] || '后台复制' }}</td>
            <td class="max-w-64 p-2">
              <div class="truncate">{{ getDriveTypeLabel(job.drive_type) }} · {{ job.source_account_name }} → {{ job.target_account_name || '等待绑定' }}</div>
              <div class="mt-1 truncate text-muted-foreground" :title="job.rel_path">{{ job.rel_path || job.file_name || '影片名称未知' }}</div>
            </td>
            <td class="p-2">
              <span class="rounded-full bg-muted px-2 py-1" :class="{ 'text-destructive': job.state === 'failed' }">{{ labels[job.state] || '执行中' }}</span>
              <span class="ml-1 text-muted-foreground">重试 {{ Math.max(0, job.attempts - 1) }} 次</span>
              <p v-if="replicaJobReason(job)" class="mt-1 text-amber-700 dark:text-amber-300">原因：{{ replicaJobReason(job) }}</p>
            </td>
            <td class="p-2 tabular-nums">{{ parseServerDate(job.updated_at)?.toLocaleString() || '—' }}</td>
            <td class="p-2">
              <Button v-if="['cancelled', 'failed', 'blocked'].includes(job.state)" variant="outline" size="sm" :disabled="inFlight" @click="load(1, 'retry', job.id)">重试</Button>
              <Button v-if="['discovered', 'queued', 'blocked'].includes(job.state)" variant="ghost" size="sm" :disabled="inFlight" @click="load(1, 'cancel', job.id)">取消</Button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="data && data.total > data.page_size" class="flex items-center justify-end gap-3">
      <Button variant="ghost" size="sm" :disabled="inFlight || data.page <= 1" @click="load(data.page - 1)">上一页</Button>
      {{ data.page }} / {{ Math.ceil(data.total / data.page_size) }}
      <Button variant="ghost" size="sm" :disabled="inFlight || data.page * data.page_size >= data.total" @click="load(data.page + 1)">下一页</Button>
    </div>
  </section>
</template>
