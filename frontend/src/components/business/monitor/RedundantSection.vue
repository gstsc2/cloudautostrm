<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Archive, Loader2, RefreshCw, RotateCcw, Trash2 } from 'lucide-vue-next'
import {
  fetchRedundantItems,
  fetchRedundantStats,
  purgeRedundantItems,
  restoreRedundantItem,
  type RedundantItem,
  type RedundantStatsResult,
} from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { TASK_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWrite = computed(() => hasPermission(TASK_WRITE, auth.permissions))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const stats = ref<RedundantStatsResult | null>(null)
const items = ref<RedundantItem[]>([])
const total = ref(0)
const page = ref(1)
const keepDays = ref(30)
const actionId = ref<number | null>(null)
const purging = ref(false)

async function loadData() {
  loading.value = true
  try {
    const [st, list] = await Promise.all([fetchRedundantStats(), fetchRedundantItems(page.value, 20)])
    stats.value = st
    items.value = list.items
    total.value = list.total
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载冗余区台账失败'))
  } finally {
    loading.value = false
  }
}

async function handleRestore(item: RedundantItem) {
  actionId.value = item.id
  try {
    const res = await restoreRedundantItem(item.id)
    toast.success(res.message || '已还原至原路径')
    await loadData()
  } catch (err) {
    toast.error(extractErrorMessage(err, '还原失败'))
  } finally {
    actionId.value = null
  }
}

async function handlePurge(dryRun: boolean) {
  if (!dryRun) {
    const ok = await confirmDialog({
      title: '确认彻底清理冗余区文件',
      description: `将永久清理冗余区中超过 ${Number(keepDays.value) || 0} 天的旧版本媒体文件，操作不可撤销。建议先点击「预览可清理」核对清单。`,
      confirmText: '确认彻底清理',
      variant: 'destructive',
    })
    if (!ok) return
  }
  purging.value = true
  try {
    const res = await purgeRedundantItems({ keep_days: Number(keepDays.value) || 0, dry_run: dryRun })
    toast.success(res.message)
    if (!dryRun) await loadData()
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理冗余区失败'))
  } finally {
    purging.value = false
  }
}

onMounted(() => void loadData())
</script>

<template>
  <div class="space-y-4">
    <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
      <span class="font-medium text-[hsl(var(--foreground))]">用途说明：</span>
      「冗余区」集中展示监控整理在<strong>洗版替换或重复判定</strong>时自动移入的旧版本文件（默认隔离在 <code class="rounded bg-[hsl(var(--muted))] px-1">/冗余</code> 防止直接误删），确认无用后可在此批量清理释放网盘空间。
    </div>
    <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">默认冗余根目录</div>
        <div class="mt-1 truncate font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
          {{ stats?.root || '/冗余' }}
        </div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">待处理冗余文件</div>
        <div class="mt-1 text-lg font-bold text-[hsl(var(--foreground))]">{{ stats?.files ?? 0 }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">累计占用容量</div>
        <div class="mt-1 text-lg font-bold text-[hsl(var(--primary))]">{{ formatBytes(stats?.size_bytes ?? 0) }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">台账总记录</div>
        <div class="mt-1 text-lg font-bold text-[hsl(var(--foreground))]">{{ total }}</div>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
      <div class="flex flex-wrap items-center gap-2 text-xs">
        <span class="text-[hsl(var(--muted-foreground))]">按保留天数清理（天）：</span>
        <Input v-model.number="keepDays" type="number" min="0" max="3650" class="h-8 w-24" />
        <Button size="sm" variant="outline" :disabled="!canWrite || purging" @click="handlePurge(true)">
          预览可清理
        </Button>
        <Button size="sm" variant="destructive" :disabled="!canWrite || purging" @click="handlePurge(false)">
          <Trash2 class="mr-1 h-3.5 w-3.5" />
          彻底清理
        </Button>
      </div>
      <Button size="sm" variant="outline" :disabled="loading" @click="loadData">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新
      </Button>
    </div>

    <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="!items.length && !loading" class="px-4 py-14 text-center text-sm text-[hsl(var(--muted-foreground))]">
        <Archive class="mx-auto mb-2 h-8 w-8 opacity-60" />
        暂无冗余区移动记录（在整理任务中选择「冲突策略 = 移入冗余区」后自动记录）
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table w-full text-left text-xs">
          <thead class="bg-[hsl(var(--muted)/0.55)] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2.5">时间</th>
              <th class="px-3 py-2.5">原文件 / 源路径</th>
              <th class="px-3 py-2.5">冗余目标路径</th>
              <th class="px-3 py-2.5">体积</th>
              <th class="px-3 py-2.5">状态</th>
              <th class="px-3 py-2.5 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.6)]">
            <tr v-for="row in items" :key="row.id" class="hover:bg-[hsl(var(--accent)/0.35)]">
              <td class="whitespace-nowrap px-3 py-2.5 text-[hsl(var(--muted-foreground))]">{{ formatTime(row.created_at) }}</td>
              <td class="max-w-[260px] px-3 py-2.5">
                <div class="truncate font-medium text-[hsl(var(--foreground))]">{{ row.origin_name }}</div>
                <div class="truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ row.src_path }}</div>
              </td>
              <td class="max-w-[280px] px-3 py-2.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                <div class="truncate">{{ row.dst_path }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">{{ formatBytes(row.size) }}</td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <span v-if="row.restored" class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] text-emerald-500">已还原</span>
                <span v-else-if="row.purged" class="rounded-full bg-slate-500/15 px-2 py-0.5 text-[11px] text-slate-400">已清理</span>
                <span v-else class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-500">在冗余区</span>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 text-right">
                <Button
                  v-if="!row.restored && !row.purged"
                  size="sm"
                  variant="outline"
                  :disabled="!canWrite || actionId === row.id"
                  @click="handleRestore(row)"
                >
                  <Loader2 v-if="actionId === row.id" class="mr-1 h-3.5 w-3.5 animate-spin" />
                  <RotateCcw v-else class="mr-1 h-3.5 w-3.5" />
                  还原
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
