<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { Eye, EyeOff, RefreshCw, ShieldAlert, Trash2 } from 'lucide-vue-next'
import {
  cleanupStrmGhostDeadlinks,
  dismissStrmGhostDeadlinks,
  fetchStrmGhostDeadlinks,
  type StrmGhostDeadlinkCleanupResult,
  type StrmGhostDeadlinkEntry,
  type StrmGhostDeadlinksResult,
} from '@/api/dl302'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import { getDriveTypeLabel } from '@/utils/driveType'

const props = defineProps<{
  canWrite: boolean
}>()

const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const acting = ref(false)
const includeObserving = ref(false)
const result = ref<StrmGhostDeadlinksResult | null>(null)
const lastCleanup = ref<StrmGhostDeadlinkCleanupResult | null>(null)
const selectedKeys = ref<string[]>([])
let activeAbort: AbortController | null = null
let loadSeq = 0

const entries = computed<StrmGhostDeadlinkEntry[]>(() => result.value?.entries || [])
const confirmedEntries = computed(() => entries.value.filter((item) => item.status === 'confirmed_dead'))
const cleanableEntries = computed(() =>
  confirmedEntries.value.filter((item) => item.owned_by_cloudautostrm === true),
)

const effectiveSelectedKeys = computed(() => {
  const valid = new Set(entries.value.map((e) => e.entry_key))
  return selectedKeys.value.filter((k) => valid.has(k))
})

const selectedCleanableKeys = computed(() => {
  const cleanableSet = new Set(cleanableEntries.value.map((e) => e.entry_key))
  return effectiveSelectedKeys.value.filter((k) => cleanableSet.has(k))
})

function reviewStatusMeta(entry: StrmGhostDeadlinkEntry): { label: string; tone: string } {
  if (entry.status !== 'confirmed_dead') {
    return { label: `观察中（已记录 ${entry.strike_count} 次 404）`, tone: 'bg-sky-500/12 text-sky-700 dark:text-sky-300' }
  }
  switch (String(entry.review_status || '')) {
    case 'cleanable':
      return { label: '可安全清理（自有 .strm）', tone: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    case 'not_located':
      return { label: '未定位到本地 .strm', tone: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
    case 'ambiguous':
      return { label: '存在多条同名匹配（已保护）', tone: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'blocked_unowned':
      return { label: '非本系统生成（已保护）', tone: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'blocked_mismatch':
      return { label: '链接指向已变化（已保护）', tone: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    default:
      return { label: '已保护拦截', tone: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
  }
}

function formatUnixTime(sec: number | undefined): string {
  if (!sec || !Number.isFinite(sec)) return '-'
  const d = new Date(sec * 1000)
  return d.toLocaleString('zh-CN', { hour12: false })
}

function toggleKey(key: string) {
  if (selectedKeys.value.includes(key)) {
    selectedKeys.value = selectedKeys.value.filter((k) => k !== key)
  } else {
    selectedKeys.value = [...selectedKeys.value, key]
  }
}

function selectAllCleanable() {
  selectedKeys.value = cleanableEntries.value.map((e) => e.entry_key)
}

async function loadEntries() {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
  const ctrl = new AbortController()
  activeAbort = ctrl
  const seq = ++loadSeq
  loading.value = true
  try {
    const data = await fetchStrmGhostDeadlinks(includeObserving.value, ctrl.signal)
    if (ctrl.signal.aborted || seq !== loadSeq) return
    result.value = data
    const valid = new Set((data.entries || []).map((e) => e.entry_key))
    selectedKeys.value = selectedKeys.value.filter((k) => valid.has(k))
  } catch (err) {
    if (ctrl.signal.aborted || seq !== loadSeq) return
    toast.error(extractErrorMessage(err, '加载疑似幽灵死链列表失败'))
  } finally {
    if (activeAbort === ctrl) activeAbort = null
    if (seq === loadSeq) loading.value = false
  }
}

function handleToggleObserving() {
  includeObserving.value = !includeObserving.value
  void loadEntries()
}

async function handleCleanup(isPreview: boolean) {
  if (!props.canWrite || acting.value) return
  const targetKeys =
    selectedCleanableKeys.value.length > 0
      ? selectedCleanableKeys.value
      : cleanableEntries.value.map((e) => e.entry_key)
  if (targetKeys.length === 0) {
    toast.info('当前没有可安全清理的自有 .strm 死链条目')
    return
  }
  if (!isPreview) {
    const ok = await confirmDialog({
      title: '确认安全清理自有 .strm 死链？',
      description: `将逐条复核归属后仅删除 ${targetKeys.length} 个本系统生成的失效 .strm 及同名 MediaInfo 侧车；外部非托管文件与云盘原片绝不触碰。`,
      confirmText: '确认安全清理',
      cancelText: '取消',
      variant: 'destructive',
    })
    if (!ok) return
  }
  acting.value = true
  try {
    const res = await cleanupStrmGhostDeadlinks({
      dry_run: isPreview,
      entry_keys: targetKeys,
    })
    lastCleanup.value = res
    if (res.ok === false && res.reason === 'sync_in_progress') {
      toast.info('当前有 STRM 同步正在进行，请稍候再试')
      return
    }
    if (isPreview) {
      toast.info(`预演完成：可安全清理 ${res.cleanable_count} 条，受保护拦截 ${res.blocked_count} 条`)
    } else {
      toast.success(`已安全清理 ${res.deleted_count} 条自有 .strm（受保护拦截 ${res.blocked_count} 条）`)
      await loadEntries()
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, isPreview ? '预演死链清理失败' : '安全清理死链失败'))
  } finally {
    acting.value = false
  }
}

async function handleDismiss(keys?: string[]) {
  if (!props.canWrite || acting.value) return
  const target = keys && keys.length > 0 ? keys : effectiveSelectedKeys.value
  if (target.length === 0) {
    toast.info('请先勾选需要忽略误报的条目')
    return
  }
  acting.value = true
  try {
    const res = await dismissStrmGhostDeadlinks(target)
    toast.success(`已忽略 ${res.dismissed_count} 条记录（后续若再次确认失效会重新记入）`)
    await loadEntries()
  } catch (err) {
    toast.error(extractErrorMessage(err, '忽略误报失败'))
  } finally {
    acting.value = false
  }
}

onMounted(() => {
  void loadEntries()
})

onBeforeUnmount(() => {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
})
</script>

<template>
  <div data-testid="strm-ghost-deadlinks-card" class="mt-3 space-y-3 text-xs">
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/30 bg-amber-500/[0.06] px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200">
      <div class="flex items-start gap-2">
        <ShieldAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <span>
          多次播放都提示找不到影片时，会记录可能失效的播放链接（115 网盘除外）。清理前逐一核对，只删除本系统管理的本地播放链接文件（<code>.strm</code>），保留网盘原片。
        </span>
      </div>
      <div class="flex flex-wrap items-center gap-1.5 shrink-0">
        <span class="rounded-full bg-[hsl(var(--background)/0.8)] px-2 py-0.5 text-[10.5px] font-medium tabular-nums text-[hsl(var(--foreground))]">
          已确认 {{ result?.confirmed_count ?? 0 }} · 可清理 {{ result?.cleanable_owned_count ?? 0 }} · 观察中 {{ result?.observing_count ?? 0 }}
        </span>
        <Button size="sm" variant="outline" class="h-6.5 px-2 text-[11px]" :disabled="loading" @click="loadEntries">
          <RefreshCw class="mr-1 h-3 w-3" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <Button
          size="sm"
          variant="outline"
          class="h-7 px-2.5 text-xs"
          :disabled="!canWrite || acting || cleanableEntries.length === 0"
          @click="handleCleanup(true)"
        >
          <Eye class="mr-1 h-3.5 w-3.5" />
          {{ selectedCleanableKeys.length > 0 ? `预演清理已选 (${selectedCleanableKeys.length})` : '预演清理全部可清理' }}
        </Button>
        <Button
          size="sm"
          variant="outline"
          class="h-7 border-rose-500/40 px-2.5 text-xs text-rose-600 hover:bg-rose-500/10 dark:text-rose-300"
          :disabled="!canWrite || acting || cleanableEntries.length === 0"
          @click="handleCleanup(false)"
        >
          <Trash2 class="mr-1 h-3.5 w-3.5" />
          {{ selectedCleanableKeys.length > 0 ? `安全清理已选 (${selectedCleanableKeys.length})` : '安全清理自有 .strm' }}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          class="h-7 px-2.5 text-xs"
          :disabled="!canWrite || acting || effectiveSelectedKeys.length === 0"
          @click="handleDismiss()"
        >
          <EyeOff class="mr-1 h-3.5 w-3.5" />
          忽略误报 ({{ effectiveSelectedKeys.length }})
        </Button>
      </div>
      <div class="flex items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
        <button
          v-if="cleanableEntries.length > 0"
          type="button"
          class="text-[hsl(var(--primary))] hover:underline cursor-pointer"
          @click="selectAllCleanable"
        >
          全选可清理
        </button>
        <label class="inline-flex items-center gap-1.5 cursor-pointer select-none">
          <input
            type="checkbox"
            class="rounded"
            :checked="includeObserving"
            @change="handleToggleObserving"
          />
          <span>同时查看观察中条目</span>
        </label>
      </div>
    </div>

    <div
      v-if="lastCleanup"
      data-testid="ghost-cleanup-result"
      class="rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2 text-[11px] text-sky-800 dark:text-sky-200"
    >
      {{ lastCleanup.dry_run ? '预演结果（未执行删除）' : '清理结果' }}：
      可清理 {{ lastCleanup.cleanable_count }} 条
      <template v-if="!lastCleanup.dry_run"> · 已清理 {{ lastCleanup.deleted_count }} 条</template>
      · 受保护拦截 {{ lastCleanup.blocked_count }} 条
    </div>

    <div v-if="!entries.length" class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-6 text-center text-[11px] text-[hsl(var(--muted-foreground))]">
      {{ loading ? '正在读取死链台账...' : '当前暂无待复核的疑似幽灵死链条目，媒体库状态干净。' }}
    </div>

    <div v-else class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]">
      <table class="w-full min-w-[640px] text-left text-xs">
        <thead class="border-b border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] text-[11px] text-[hsl(var(--muted-foreground))]">
          <tr>
            <th class="w-10 px-3 py-2 text-center">选</th>
            <th class="px-3 py-2 font-medium">网盘 / 远端路径与本地 .strm</th>
            <th class="px-3 py-2 font-medium">复核结论</th>
            <th class="px-3 py-2 font-medium">最近失效</th>
            <th class="px-3 py-2 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
          <tr v-for="entry in entries" :key="entry.entry_key" class="hover:bg-[hsl(var(--muted)/0.25)]">
            <td class="px-3 py-2 text-center">
              <input
                type="checkbox"
                class="rounded cursor-pointer"
                :aria-label="`选择死链 ${entry.rel_path}`"
                :checked="effectiveSelectedKeys.includes(entry.entry_key)"
                :disabled="!canWrite"
                @change="toggleKey(entry.entry_key)"
              />
            </td>
            <td class="max-w-[320px] px-3 py-2">
              <div class="flex items-center gap-1.5">
                <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] font-medium">
                  {{ getDriveTypeLabel(entry.drive_key) }}
                </span>
                <span class="truncate font-mono text-[11px] text-[hsl(var(--foreground))]" :title="entry.rel_path">
                  {{ entry.rel_path }}
                </span>
              </div>
              <div
                v-if="entry.strm_rel_path"
                class="mt-0.5 truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]"
                :title="entry.strm_rel_path"
              >
                本地：{{ entry.strm_rel_path }}
              </div>
            </td>
            <td class="whitespace-nowrap px-3 py-2">
              <span class="rounded-full px-2 py-0.5 text-[10.5px] font-medium" :class="reviewStatusMeta(entry).tone">
                {{ reviewStatusMeta(entry).label }}
              </span>
            </td>
            <td class="whitespace-nowrap px-3 py-2 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
              <div>{{ formatUnixTime(entry.last_404_at) }}</div>
              <div class="text-[10px]">累计 {{ entry.strike_count }} 次</div>
            </td>
            <td class="whitespace-nowrap px-3 py-2 text-right">
              <button
                type="button"
                class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:underline cursor-pointer disabled:opacity-50"
                :disabled="!canWrite || acting"
                @click="handleDismiss([entry.entry_key])"
              >
                忽略误报
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
