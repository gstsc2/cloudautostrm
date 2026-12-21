<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { fetchRoutingReplicaCleanupHistory, type ReplicaCleanupHistory } from '@/api/dl302'
import { parseServerDate } from '@/lib/datetime'
import { getDriveTypeLabel } from '@/utils/driveType'
import { Trash2 } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'

const props = defineProps<{ cleaning: boolean; locked?: boolean }>()
defineEmits<{ clean: [] }>()
const trigger = defineModel<number>('trigger')
const hotThreshold = defineModel<number>('hotThreshold')
const history = ref<ReplicaCleanupHistory>()
const failed = ref(false)
const loading = ref(false)
const account = ref<number>()
const rows = computed(() => (history.value?.items ?? []).filter(i => !account.value || i.account_id === account.value))
const reasons: Record<string, string> = {
  deleted: '已删除缓存影片', stale_deleted: '已删除失效的缓存影片',
  detached_borrowed_fid: '仅移除关联，保留原片', blocked_permanent_delete_drive: '仅移除记录，原片保留',
}
function bytes(size: number) {
  if (!size) return '0 B'
  const unit = Math.min(4, Math.floor(Math.log(size) / Math.log(1024)))
  return (size / 1024 ** unit).toFixed(unit ? 2 : 0) + ' ' + ['B', 'KB', 'MB', 'GB', 'TB'][unit]
}

let controller: AbortController | undefined
async function reload() {
  controller?.abort()
  controller = new AbortController()
  const { signal } = controller
  failed.value = false
  loading.value = true
  try {
    const data = await fetchRoutingReplicaCleanupHistory({ limit: 80 }, signal)
    if (signal.aborted) return
    history.value = data
    if (!data.by_account.some(row => row.account_id === account.value)) account.value = undefined
  } catch {
    if (!signal.aborted) failed.value = true
  } finally {
    if (!signal.aborted) loading.value = false
  }
}
onMounted(reload)
watch(() => props.cleaning, cleaning => { if (!cleaning) void reload() })
onBeforeUnmount(() => controller?.abort())
</script>

<template>
  <div
    data-testid="workbench-replica-gc-card"
    class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.16)] p-4 space-y-3.5"
  >
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <div class="flex items-center gap-2">
          <Trash2 class="h-4 w-4 text-amber-500" />
          <h4 class="text-xs font-semibold text-[hsl(var(--foreground))]">自动清理条件（回主栏保存后生效）</h4>
        </div>
        <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
          空间不足时只清理缓存目录中的冷门影片，保留热门和近期观看的影片。光鸭、迅雷不执行远程删除。
        </p>
      </div>
    </div>
    <div class="grid grid-cols-1 gap-3.5 sm:grid-cols-2 text-xs">
      <label class="space-y-1.5">
        <span class="font-medium text-[hsl(var(--foreground))]">开始清理时的空间用量（已用 %，默认 80%）</span>
        <Input
          v-model.number="trigger"
          type="number"
          min="50"
          max="95"
          class="h-9 text-xs"
        />
        <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">
          例如设为 80%，用量达到八成时开始清理。
        </span>
      </label>
      <label class="space-y-1.5">
        <span class="font-medium text-[hsl(var(--foreground))]">近 30 天播放几次后保留</span>
        <Input
          v-model.number="hotThreshold"
          type="number"
          min="1"
          max="50"
          class="h-9 text-xs"
        />
        <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">
          近 30 天被播放达到此次数即视为热门影片，清理时会保留。
        </span>
      </label>
    </div>
    <div class="flex flex-wrap items-center justify-between gap-2 border-t pt-3 text-xs">
      <span class="text-muted-foreground">{{ locked && !cleaning ? '请先保存或放弃草稿，并确认规则版本。' : '立即清理时使用已保存的条件。' }}</span>
      <Button
        variant="outline"
        size="sm"
        data-testid="workbench-replica-cleanup-btn"
        :disabled="cleaning || locked"
        @click="$emit('clean')"
      >
        <Trash2 class="mr-1.5 h-3.5 w-3.5" />
        {{ cleaning ? '清理巡检中...' : '按已保存规则立即清理' }}
      </Button>
    </div>
    <section class="min-w-0 space-y-3 border-t pt-3 text-xs" :aria-busy="loading">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h4 class="font-semibold">最近清理记录</h4>
        <span v-if="history?.runs?.length" class="text-muted-foreground">
          上次巡检 {{ parseServerDate(history.runs[0].ts)?.toLocaleString() }} · 清理 {{ history.runs[0].evicted_count }} 份
        </span>
        <Button variant="outline" size="sm" :disabled="loading" @click="reload">刷新记录</Button>
      </div>
      <p v-if="failed" role="alert">清理记录暂时无法读取，请刷新重试。</p>
      <p v-else-if="!history?.items?.length" class="text-muted-foreground">{{ loading ? '正在读取…' : '暂无清理记录' }}</p>
      <template v-else>
        <div class="flex flex-wrap gap-2">
          <button type="button" class="summary-pill" :aria-pressed="!account" @click="account = undefined">
            全部 {{ history.total_items }} 份 · {{ bytes(history.total_freed_bytes) }}
          </button>
          <button v-for="row in history.by_account" :key="row.account_id" type="button"
            class="summary-pill" :aria-pressed="account === row.account_id" @click="account = row.account_id">
            {{ getDriveTypeLabel(row.drive_type) }} · {{ row.account_name || '未知子号' }} · {{ row.evicted_count }} 份 · {{ bytes(row.freed_bytes) }}
          </button>
        </div>
        <div class="max-h-72 overflow-x-auto rounded-xl border">
          <table class="w-full min-w-[540px] text-left tabular-nums">
            <thead class="sticky top-0 bg-[hsl(var(--card))] text-muted-foreground">
              <tr><th v-for="heading in ['时间', '网盘与子号', '清理影片', '释放空间', '说明']" :key="heading" class="p-2 font-medium">{{ heading }}</th></tr>
            </thead>
            <tbody>
              <tr v-for="(row, index) in rows" :key="index" class="border-t">
                <td class="p-2">{{ parseServerDate(row.ts)?.toLocaleString() || '—' }}</td>
                <td class="max-w-40 break-all p-2">{{ getDriveTypeLabel(row.drive_type) }} · {{ row.account_name || '未知子号' }}</td>
                <td class="max-w-64 break-all p-2 font-medium" :title="row.path">{{ row.title || row.path || '—' }}</td>
                <td class="whitespace-nowrap p-2 text-emerald-700 dark:text-emerald-300">{{ bytes(row.freed_bytes) }}</td>
                <td class="p-2">{{ reasons[row.reason] || '已清理' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </section>
  </div>
</template>

<style scoped>
.summary-pill { border: 1px solid hsl(var(--border)); border-radius: 999px; padding: 5px 10px; overflow-wrap: anywhere; }
.summary-pill[aria-pressed=true] { background: #e5b86924; border-color: #e5b869; }
</style>
