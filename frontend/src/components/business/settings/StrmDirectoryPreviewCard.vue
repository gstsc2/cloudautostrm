<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Database,
  ExternalLink,
  HardDrive,
  Loader2,
  RefreshCw,
  Search,
} from 'lucide-vue-next'
import {
  fetchStrmDirectoryPreview,
  type StrmDirectoryPreviewResult,
  type StrmPreviewAccountCacheItem,
} from '@/api/dl302'
import { refreshDriveAccountLsdirCache } from '@/api/extensions'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { DRIVE_ACCOUNT_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

const emit = defineEmits<{
  (e: 'cache-updated', accounts: StrmPreviewAccountCacheItem[]): void
  (e: 'jump-sync'): void
  (e: 'jump-config'): void
}>()

const router = useRouter()
const { toast } = useToast()
const auth = useAuthStore()
const canWriteDrive = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_WRITE))

const loading = ref(false)
const data = ref<StrmDirectoryPreviewResult | null>(null)
const refreshingAccountId = ref<number | null>(null)
const filterText = ref('')
const onlyIssue = ref(false)

const filteredAccounts = computed(() => {
  const list = data.value?.accounts_cache || []
  const q = filterText.value.trim().toLowerCase()
  return list.filter((acc) => {
    if (onlyIssue.value && acc.status === 'ready') return false
    if (!q) return true
    return (
      acc.account_name.toLowerCase().includes(q)
      || String(acc.route_tag || '').toLowerCase().includes(q)
      || acc.scan_base_paths.some((p) => p.toLowerCase().includes(q))
    )
  })
})

let pollTimer: ReturnType<typeof setTimeout> | null = null
let previewAbort: AbortController | null = null
let previewInFlight = false

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

onBeforeUnmount(() => {
  stopPoll()
  previewAbort?.abort()
  previewAbort = null
})

const hasRefreshingAccount = computed(() =>
  Boolean(data.value?.accounts_cache.some((a) => a.status === 'refreshing')),
)

async function loadCacheStatus(opts?: { silent?: boolean }) {
  if (opts?.silent) {
    if (previewInFlight) return
  } else {
    previewAbort?.abort()
    loading.value = true
  }
  const controller = new AbortController()
  previewAbort = controller
  previewInFlight = true
  try {
    const res = await fetchStrmDirectoryPreview(
      { accounts_only: true, limit: 10 },
      controller.signal,
    )
    if (controller.signal.aborted) return
    data.value = res
    emit('cache-updated', res.accounts_cache)
    stopPoll()
    if (res.accounts_cache.some((a) => a.status === 'refreshing')) {
      pollTimer = setTimeout(() => void loadCacheStatus({ silent: true }), 2500)
    }
  } catch (err) {
    if (controller.signal.aborted) return
    if (!opts?.silent) toast.error(extractErrorMessage(err, '加载各网盘目录缓存状态失败'))
  } finally {
    if (previewAbort === controller) {
      previewInFlight = false
      previewAbort = null
      if (!opts?.silent) loading.value = false
    }
  }
}

async function handleRefreshAccountCache(acc: StrmPreviewAccountCacheItem) {
  refreshingAccountId.value = acc.account_id
  try {
    const res = await refreshDriveAccountLsdirCache(acc.account_id, { rescan_static: false })
    if (res.queued) {
      toast.success(`已触发「${acc.account_name}」目录缓存刷新，页面将自动更新状态`)
    } else {
      toast.info(res.reason || `「${acc.account_name}」缓存刷新未入队`)
    }
    await loadCacheStatus({ silent: true })
  } catch (err) {
    toast.error(extractErrorMessage(err, `刷新「${acc.account_name}」目录缓存失败`))
  } finally {
    refreshingAccountId.value = null
  }
}

function accountStatusBadge(status: string): { label: string; cls: string } {
  switch (status) {
    case 'ready':
      return { label: '缓存就绪', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    case 'refreshing':
      return { label: '刷新中', cls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
    case 'empty_scan_dir':
      return { label: '扫描目录为空', cls: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
    case 'empty_cache':
      return { label: '缓存为空', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'no_scan_path':
      return { label: '缺扫描路径', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'refresh_failed':
      return { label: '刷新失败', cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-300' }
    case 'unsupported_cookie':
      return { label: '缺网页 Cookie', cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-300' }
    default:
      return { label: status, cls: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
  }
}

function openStrmInFileManager() {
  void router.push({ path: '/organize/files', query: { source_key: 'local:1', path: '/strm' } })
}

onMounted(() => void loadCacheStatus())
</script>

<template>
  <SettingCard
    title="各网盘目录缓存状态"
    description="核对各网盘本地目录缓存条数与刷新状态（修改 STRM 配置后快速本地重写的数据来源）；浏览本地 /strm 文件与目录请直接使用「文件管理」。"
    :icon="Database"
  >
    <template #actions>
      <div class="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" :disabled="loading" @click="loadCacheStatus()">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading || hasRefreshingAccount ? 'animate-spin' : ''" />
          {{ loading ? '刷新中...' : '刷新状态' }}
        </Button>
        <Button size="sm" variant="outline" @click="openStrmInFileManager">
          <ExternalLink class="mr-1 h-3.5 w-3.5" />
          去文件管理看 /strm
        </Button>
      </div>
    </template>

    <!-- 当前配置快照条 -->
    <div
      v-if="data"
      class="flex flex-wrap items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
    >
      <span>
        根目录：<code class="font-mono text-[hsl(var(--foreground))]">{{ data.config_snapshot.strm_root_dir }}</code>
        <span
          class="ml-1 rounded px-1.5 py-0.5 text-[10px]"
          :class="data.config_snapshot.root_exists ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'"
        >
          {{ data.config_snapshot.root_exists ? '目录已存在' : '目录尚未创建' }}
        </span>
      </span>
      <span>·</span>
      <span>
        模式：<strong class="text-[hsl(var(--foreground))]">{{ data.config_snapshot.strm_mode === 'independent' ? '独立' : '自动' }}</strong>
        <template v-if="data.config_snapshot.strm_mode === 'independent'">
          / {{ data.config_snapshot.strm_layout === 'flat' ? '扁平目录' : '含账号目录' }}
        </template>
      </span>
      <span>·</span>
      <span class="max-w-full break-all sm:truncate">
        前缀：<code class="font-mono text-[hsl(var(--foreground))]">{{ data.config_snapshot.strm_prefix_url || '未配置（将按访问地址推断）' }}</code>
      </span>
      <span v-if="hasRefreshingAccount" class="ml-auto text-sky-600 dark:text-sky-400">
        检测到账号正在刷新缓存，每 2.5 秒自动更新…
      </span>
    </div>

    <!-- 各网盘账号目录缓存状态表 -->
    <div v-if="data" class="space-y-2">
      <div
        v-if="!data.accounts_cache.length"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] p-4 text-center text-xs text-[hsl(var(--muted-foreground))]"
      >
        暂无已启用的支持 302/STRM 的网盘账号
      </div>
      <div v-else class="space-y-2">
        <div v-if="data.accounts_cache.length >= 6" class="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div class="relative min-w-[180px] max-w-xs flex-1">
            <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
            <input
              v-model="filterText"
              type="text"
              placeholder="筛选账号名或扫描路径..."
              class="h-8 w-full rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-8 pr-3 text-xs"
            />
          </div>
          <label class="inline-flex items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))] cursor-pointer">
            <input v-model="onlyIssue" type="checkbox" class="rounded" />
            仅看未就绪账号
          </label>
        </div>
        <div class="max-h-[420px] overflow-auto rounded-xl border border-[hsl(var(--border))]">
          <table class="min-w-[640px] w-full text-left text-xs">
            <thead class="sticky top-0 z-10 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted))] text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-2.5 py-2 font-medium">账号 / 路由</th>
                <th class="px-2 py-2 font-medium">STRM 扫描路径</th>
                <th class="px-2 py-2 font-medium text-right">视频 / 总缓存</th>
                <th class="px-2 py-2 font-medium">最近缓存刷新</th>
                <th class="px-2 py-2 font-medium">状态</th>
                <th class="px-2.5 py-2 font-medium text-right">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.7)]">
              <tr v-for="acc in filteredAccounts" :key="acc.account_id" class="hover:bg-[hsl(var(--muted))]/25">
              <td class="px-2.5 py-2">
                <div class="flex items-center gap-1.5">
                  <HardDrive class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ acc.account_name }}</span>
                  <code v-if="acc.route_tag" class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ acc.route_tag }}
                  </code>
                </div>
              </td>
              <td class="max-w-[220px] px-2 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                <span v-if="acc.scan_base_paths.length" class="block truncate" :title="acc.scan_base_paths.join(', ')">
                  {{ acc.scan_base_paths.join(' , ') }}
                </span>
                <span v-else class="text-amber-600 dark:text-amber-400">未配置</span>
              </td>
              <td class="whitespace-nowrap px-2 py-2 text-right tabular-nums">
                <strong class="text-[hsl(var(--foreground))]">{{ acc.cache_media_count }}</strong>
                <span class="text-[hsl(var(--muted-foreground))]"> / {{ acc.cache_total_entries }}</span>
              </td>
              <td class="whitespace-nowrap px-2 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ acc.last_scanned_at ? formatTime(acc.last_scanned_at) : '从未扫描' }}
              </td>
              <td class="px-2 py-2">
                <div class="flex flex-col gap-0.5">
                  <span
                    class="inline-flex w-fit items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium"
                    :class="accountStatusBadge(acc.status).cls"
                  >
                    <Loader2 v-if="acc.status === 'refreshing'" class="h-2.5 w-2.5 animate-spin" />
                    {{ accountStatusBadge(acc.status).label }}
                  </span>
                  <span class="max-w-[240px] truncate text-[10px] text-[hsl(var(--muted-foreground))]" :title="acc.status_message">
                    {{ acc.status_message }}
                  </span>
                </div>
              </td>
              <td class="whitespace-nowrap px-2.5 py-2 text-right">
                <Button
                  size="sm"
                  variant="outline"
                  class="h-7 px-2 text-[11px]"
                  :disabled="!canWriteDrive || !acc.scan_base_paths.length || acc.status === 'refreshing' || refreshingAccountId === acc.account_id"
                  @click="handleRefreshAccountCache(acc)"
                >
                  <RefreshCw
                    class="mr-1 h-3 w-3"
                    :class="refreshingAccountId === acc.account_id || acc.status === 'refreshing' ? 'animate-spin' : ''"
                  />
                  刷新缓存
                </Button>
              </td>
            </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </SettingCard>
</template>
