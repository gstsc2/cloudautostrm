<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Database, RefreshCw, ShieldCheck, Trash2, AlertTriangle, Loader2 } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { http } from '@/api/http'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'

interface CasAssetSummary {
  total_manifests: number
  multi_source_count: number
  single_source_count: number
  orphan_count: number
  coverage_ratio: number
  by_drive: Record<string, number>
  replica_by_drive: Record<string, number>
}

interface CasAssetItem {
  store_rel_path: string
  rel_path: string
  name: string
  size: number
  source_count: number
  active_source_count: number
  origin_drive: string
  drives: string[]
  replica_drives: string[]
  is_orphan: boolean
  orphan_reason: string
  updated_at: string | null
}

const props = defineProps<{ canWrite: boolean }>()
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const cleaning = ref(false)
const filterMode = ref<'all' | 'multi' | 'single' | 'orphan'>('all')
const query = ref('')
const summary = ref<CasAssetSummary | null>(null)
const items = ref<CasAssetItem[]>([])

const coveragePct = computed(() => {
  const ratio = Number(summary.value?.coverage_ratio || 0)
  return `${(ratio * 100).toFixed(1)}%`
})

const replicaDriveEntries = computed(() =>
  Object.entries(summary.value?.replica_by_drive || {}).sort((a, b) => b[1] - a[1]),
)

async function loadAssets() {
  loading.value = true
  try {
    const { data } = await http.get<{ summary: CasAssetSummary; items: CasAssetItem[] }>('/dl302/cas/assets', {
      params: { filter_mode: filterMode.value, q: query.value.trim() || undefined, limit: 80 },
    })
    summary.value = data.summary
    items.value = data.items || []
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载 CAS 灾备资产失败'))
  } finally {
    loading.value = false
  }
}

async function handleCleanupOrphans() {
  if (!props.canWrite || cleaning.value) return
  const count = summary.value?.orphan_count || 0
  if (count <= 0) return
  const ok = await confirmDialog({
    title: `清理 ${count} 份孤儿 CAS 清单`,
    description: '将删除本地 cas_store 中所有源账号均已删除/禁用或已损坏的 .cas 描述文件，不会删除网盘上的任何视频文件。',
    confirmText: '确认清理',
    variant: 'destructive',
  })
  if (!ok) return
  cleaning.value = true
  try {
    const { data } = await http.post<{ message?: string; deleted?: number }>('/dl302/cas/assets/cleanup', {
      dry_run: false,
    })
    toast.success(data.message || `已清理 ${data.deleted || 0} 份孤儿清单`)
    await loadAssets()
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理孤儿 CAS 清单失败'))
  } finally {
    cleaning.value = false
  }
}

onMounted(() => {
  void loadAssets()
})
</script>

<template>
  <SettingCard
    title="CAS 多源灾备资产与覆盖率看板"
    description="透明追踪本地 .cas 多源容灾覆盖率、各网盘秒传副本分布与孤儿清单；普通 /dl2/{drive}/... 存量 STRM 在主盘异常时亦自动利用此处备源透明切换。"
    :icon="ShieldCheck"
  >
    <template #actions>
      <div class="flex items-center gap-1.5">
        <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" :disabled="loading" @click="loadAssets">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
        <Button
          v-if="canWrite && (summary?.orphan_count || 0) > 0"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs text-rose-600 hover:bg-rose-500/10 dark:text-rose-400"
          :disabled="cleaning"
          @click="handleCleanupOrphans"
        >
          <Loader2 v-if="cleaning" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Trash2 v-else class="mr-1 h-3.5 w-3.5" />
          清理孤儿 ({{ summary?.orphan_count }})
        </Button>
      </div>
    </template>

    <div class="space-y-3 text-xs">
      <!-- KPI 摘要 -->
      <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">总 CAS 清单</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ summary?.total_manifests ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/8 px-3 py-2">
          <div class="text-[11px] text-emerald-700 dark:text-emerald-300">多源灾备覆盖率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-700 dark:text-emerald-300">
            {{ coveragePct }}（{{ summary?.multi_source_count ?? 0 }} 份）
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">单源清单</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ summary?.single_source_count ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">孤儿 / 损坏清单</div>
          <div
            class="mt-0.5 font-mono text-sm font-semibold"
            :class="(summary?.orphan_count || 0) > 0 ? 'text-amber-600 dark:text-amber-400' : 'text-[hsl(var(--foreground))]'"
          >
            {{ summary?.orphan_count ?? 0 }}
          </div>
        </div>
      </div>

      <!-- 各盘秒传副本分布 -->
      <div v-if="replicaDriveEntries.length" class="flex flex-wrap items-center gap-1.5 text-[11px]">
        <span class="text-[hsl(var(--muted-foreground))]">跨盘秒传备源分布：</span>
        <span
          v-for="[drv, cnt] in replicaDriveEntries"
          :key="drv"
          class="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 font-medium text-emerald-700 dark:text-emerald-300"
        >
          <Database class="h-3 w-3" />
          {{ drv }} · {{ cnt }}
        </span>
      </div>

      <!-- 筛选条 -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-1">
          <button
            v-for="tab in [
              { k: 'all', l: '全部' },
              { k: 'multi', l: '多源灾备' },
              { k: 'single', l: '单源待补' },
              { k: 'orphan', l: '孤儿清单' },
            ]"
            :key="tab.k"
            type="button"
            class="rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
            :class="
              filterMode === tab.k
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                : 'bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="filterMode = tab.k as any; loadAssets()"
          >
            {{ tab.l }}
          </button>
        </div>
        <div class="flex items-center gap-1.5">
          <Input
            v-model="query"
            placeholder="按片名/路径筛选..."
            class="h-8 w-44 text-xs sm:w-56"
            @keydown.enter="loadAssets"
          />
          <Button size="sm" variant="outline" class="h-8 text-xs" @click="loadAssets">搜索</Button>
        </div>
      </div>

      <!-- 明细列表 -->
      <div v-if="loading && !items.length" class="space-y-1.5">
        <div v-for="i in 3" :key="i" class="h-9 animate-pulse rounded-lg bg-[hsl(var(--muted)/0.55)]" />
      </div>
      <div
        v-else-if="!items.length"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-[11.5px] text-[hsl(var(--muted-foreground))]"
      >
        当前筛选下暂无 CAS 清单；在下方对任意网盘触发「生成 CAS 数据」或开启自动化增量即可积累多源灾备。
      </div>
      <div v-else class="max-h-64 overflow-auto rounded-xl border border-[hsl(var(--border))]">
        <table class="w-full text-left text-[11.5px]">
          <thead class="sticky top-0 bg-[hsl(var(--muted)/0.7)] text-[hsl(var(--muted-foreground))] backdrop-blur-sm">
            <tr>
              <th class="px-3 py-2 font-medium">影片 / 相对路径</th>
              <th class="px-3 py-2 font-medium">体积</th>
              <th class="px-3 py-2 font-medium">可用源 / 秒传备盘</th>
              <th class="px-3 py-2 font-medium">状态</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.7)]">
            <tr v-for="item in items" :key="item.store_rel_path" class="hover:bg-[hsl(var(--muted)/0.25)]">
              <td class="max-w-[260px] px-3 py-2">
                <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="item.name">{{ item.name }}</div>
                <div class="truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]" :title="item.rel_path">{{ item.rel_path }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2 font-mono text-[hsl(var(--muted-foreground))]">
                {{ item.size > 0 ? formatBytes(item.size) : '—' }}
              </td>
              <td class="px-3 py-2">
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="drv in item.drives"
                    :key="drv"
                    class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    :class="
                      item.replica_drives.includes(drv)
                        ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                        : 'bg-[hsl(var(--muted))] text-[hsl(var(--foreground))]'
                    "
                  >
                    {{ drv }}{{ item.replica_drives.includes(drv) ? ' (备)' : '' }}
                  </span>
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2">
                <span
                  v-if="item.is_orphan"
                  class="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400"
                >
                  <AlertTriangle class="h-3 w-3" />
                  {{ item.orphan_reason || '孤儿' }}
                </span>
                <span
                  v-else-if="item.active_source_count >= 2"
                  class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                >
                  {{ item.active_source_count }} 源灾备
                </span>
                <span
                  v-else
                  class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                >
                  单源
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </SettingCard>
</template>
