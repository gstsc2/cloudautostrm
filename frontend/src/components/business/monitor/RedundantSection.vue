<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Archive, FolderOpen, Loader2, RefreshCw, RotateCcw, Save, Trash2, X } from 'lucide-vue-next'
import {
  fetchRedundantItems,
  fetchRedundantSettings,
  fetchRedundantStats,
  purgeRedundantItems,
  restoreRedundantItem,
  updateRedundantSettings,
  type RedundantAccountItem,
  type RedundantAccountSettingsResult,
  type RedundantItem,
  type RedundantStatsResult,
} from '@/api/opsCenter'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { TASK_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

const emit = defineEmits<{
  (e: 'settings-updated'): void
}>()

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

// v2.60.0: 按云盘账号自定义整理冗余区目录配置
const settingsSnapshot = ref<RedundantAccountSettingsResult | null>(null)
const customEnabled = ref(false)
const accountItems = ref<RedundantAccountItem[]>([])
const draftPaths = reactive<Record<string, string>>({})
const savingSettings = ref(false)

const dirPicker = reactive({
  open: false,
  accountId: null as number | null,
  accountName: '',
  initialPath: '/',
})

function syncSettingsState(res: RedundantAccountSettingsResult) {
  settingsSnapshot.value = res
  customEnabled.value = Boolean(res.custom_enabled)
  accountItems.value = Array.isArray(res.account_items) ? res.account_items : []
  for (const key of Object.keys(draftPaths)) {
    delete draftPaths[key]
  }
  for (const [k, v] of Object.entries(res.accounts || {})) {
    draftPaths[k] = String(v || '')
  }
  for (const acc of accountItems.value) {
    const k = String(acc.account_id)
    if (!(k in draftPaths)) {
      draftPaths[k] = String(acc.custom_root || '')
    }
  }
}

const configuredCount = computed(() =>
  accountItems.value.filter((acc) => String(draftPaths[String(acc.account_id)] || '').trim().length > 0).length,
)

function openDirPicker(acc: RedundantAccountItem) {
  if (!canWrite.value) return
  dirPicker.accountId = acc.account_id
  dirPicker.accountName = acc.account_name
  dirPicker.initialPath = String(draftPaths[String(acc.account_id)] || '').trim() || '/'
  dirPicker.open = true
}

function handleDirSelected(path: string) {
  if (dirPicker.accountId === null) return
  const clean = String(path || '').trim()
  if (!clean || clean === '/') {
    toast.info('请选择具体的子目录（不能选择网盘根目录 /）')
    return
  }
  draftPaths[String(dirPicker.accountId)] = clean
}

function clearAccountPath(accountId: number) {
  if (!canWrite.value) return
  draftPaths[String(accountId)] = ''
}

async function handleSaveSettings() {
  if (!canWrite.value || !settingsSnapshot.value) return
  savingSettings.value = true
  try {
    // 严格保留后端快照中未在本视图展示的存量账号映射键，仅覆盖本次表单编辑的账号项
    const mergedAccounts: Record<string, string> = { ...(settingsSnapshot.value.accounts || {}) }
    for (const acc of accountItems.value) {
      const k = String(acc.account_id)
      const val = String(draftPaths[k] || '').trim()
      if (val) {
        mergedAccounts[k] = val
      } else {
        delete mergedAccounts[k]
      }
    }
    const res = await updateRedundantSettings({
      custom_enabled: Boolean(customEnabled.value),
      accounts: mergedAccounts,
    })
    syncSettingsState(res)
    stats.value = await fetchRedundantStats()
    emit('settings-updated')
    toast.success(
      res.custom_enabled
        ? '已保存按云盘账号自定义冗余目录配置'
        : '已关闭自定义冗余目录，全部账号回退默认 /冗余',
    )
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存冗余目录配置失败'))
  } finally {
    savingSettings.value = false
  }
}

async function loadData() {
  loading.value = true
  try {
    const [st, list, cfg] = await Promise.all([
      fetchRedundantStats(),
      fetchRedundantItems(page.value, 20),
      fetchRedundantSettings(),
    ])
    stats.value = st
    items.value = list.items
    total.value = list.total
    syncSettingsState(cfg)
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
      「冗余区」集中展示监控整理在<strong>洗版替换或重复判定</strong>时自动移入的旧版本文件（{{
        customEnabled
          ? '当前已开启按云盘账号自定义隔离目录，未配置账号自动回退 /冗余'
          : '默认隔离在 /冗余 防止直接误删'
      }}），确认无用后可在此批量清理释放网盘空间。
    </div>

    <!-- v2.60.0: 按云盘账号自定义整理冗余区目录（顶部常驻总开关，默认关闭） -->
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="min-w-[min(14rem,100%)] flex-1">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">按云盘账号自定义冗余目录</span>
            <span
              class="rounded-full px-2 py-0.5 text-[11px] font-medium"
              :class="
                customEnabled
                  ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
              "
            >
              {{ customEnabled ? `已开启（已配置 ${configuredCount} 个账号）` : '已关闭（使用默认 /冗余）' }}
            </span>
          </div>
          <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            开启后，为指定云盘账号设置的路径将<strong>强制接管</strong>该账号下全部监控整理任务的冗余根目录；未配置的账号继续沿用默认 <code class="rounded bg-[hsl(var(--muted))] px-1">/冗余</code>（首次移入时按需自动创建目录，不会预先建空文件夹）。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2.5">
          <ToggleSwitch
            :model-value="customEnabled"
            :disabled="!canWrite || savingSettings || !settingsSnapshot"
            @update:model-value="customEnabled = Boolean($event)"
          />
          <Button
            size="sm"
            :disabled="!canWrite || savingSettings || !settingsSnapshot"
            @click="handleSaveSettings"
          >
            <Loader2 v-if="savingSettings" class="mr-1 h-3.5 w-3.5 animate-spin" />
            <Save v-else class="mr-1 h-3.5 w-3.5" />
            保存配置
          </Button>
        </div>
      </div>

      <div v-if="customEnabled" class="space-y-2 border-t border-[hsl(var(--border)/0.7)] pt-3">
        <div
          v-if="!accountItems.length"
          class="rounded-lg border border-dashed border-[hsl(var(--border))] px-3 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          暂无已配置的云盘账号
        </div>
        <div
          v-for="acc in accountItems"
          :key="acc.account_id"
          class="flex flex-wrap items-center gap-2 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.18)] px-3 py-2"
        >
          <div class="flex min-w-[140px] items-center gap-2">
            <span class="rounded-md bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-[hsl(var(--primary))]">
              {{ acc.drive_type }}
            </span>
            <span class="truncate text-xs font-medium text-[hsl(var(--foreground))]">{{ acc.account_name }}</span>
            <span v-if="!acc.enabled" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
              停用
            </span>
          </div>
          <div class="flex min-w-[min(14rem,100%)] flex-1 flex-wrap items-center gap-2">
            <Input
              v-model="draftPaths[String(acc.account_id)]"
              :disabled="!canWrite || savingSettings"
              placeholder="留空默认 /冗余（例如 /隔离区/洗版冗余）"
              class="h-8 min-w-[180px] flex-1 font-mono text-xs"
            />
            <Button
              size="sm"
              variant="outline"
              class="h-8 text-xs"
              :disabled="!canWrite || savingSettings || !acc.enabled"
              @click="openDirPicker(acc)"
            >
              <FolderOpen class="mr-1 h-3.5 w-3.5" />
              选择目录
            </Button>
            <Button
              v-if="String(draftPaths[String(acc.account_id)] || '').trim()"
              size="sm"
              variant="ghost"
              class="h-8 px-2 text-xs text-[hsl(var(--muted-foreground))]"
              :disabled="!canWrite || savingSettings"
              title="清空并回退默认 /冗余"
              @click="clearAccountPath(acc.account_id)"
            >
              <X class="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
          安全护栏：禁止设为根目录 <code class="rounded bg-[hsl(var(--muted))] px-1">/</code>、包含 <code class="rounded bg-[hsl(var(--muted))] px-1">..</code>、系统保留目录或与该账号监控源/目标媒体库重叠；回收站防误删、精准去重及追剧自动洗版将同步感知自定义隔离目录。
        </p>
      </div>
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
        <table class="mp-table min-w-[640px] w-full text-left text-xs">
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

    <Cloud115DirPickerDialog
      v-model:open="dirPicker.open"
      :account-id="dirPicker.accountId"
      :account-name="dirPicker.accountName"
      :initial-path="dirPicker.initialPath"
      title="选择该账号的整理冗余区目录"
      @select="handleDirSelected"
    />
  </div>
</template>
