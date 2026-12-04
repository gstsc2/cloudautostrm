<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Archive,
  ChevronRight,
  Clock,
  Eraser,
  File as FileIcon,
  Folder,
  FolderOpen,
  FolderPlus,
  FolderSync,
  Loader2,
  Pencil,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  Wand2,
  X,
} from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { Button } from '@/components/ui/button'
import ManualOrganizeDrawer, { type ManualOrganizeContext } from '@/components/business/organize/ManualOrganizeDrawer.vue'
import ThoroughDeleteDialog, { type ThoroughDeleteTarget } from '@/components/business/organize/ThoroughDeleteDialog.vue'
import LibraryRepairSection from '@/components/business/tools/LibraryRepairSection.vue'
import RedundantSection from '@/components/business/monitor/RedundantSection.vue'
import {
  browseStorageDir,
  evictGhostCache,
  fetchStorageSources,
  mkdirInStorage,
  renameInStorage,
  searchStorageFiles,
} from '@/api/organizeHub'
import { useToast } from '@/composables/useToast'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import type { StorageEntryItem, StorageSourceItem } from '@/types/organizeHub'

type FmTab = 'browse' | 'repair' | 'redundant'
const route = useRoute()
const router = useRouter()
const { toast } = useToast()

const activeTab = ref<FmTab>(
  route.query.tab === 'repair' || route.query.tab === 'redundant' ? (route.query.tab as FmTab) : 'browse',
)
const repairInitialMode = computed<'repair' | 'variety_renumber'>(() =>
  String(route.query.sub || '') === 'variety' ? 'variety_renumber' : 'repair',
)
const repairInitialAccountId = computed<number | null>(() => {
  const n = Number(route.query.account_id)
  return Number.isFinite(n) && n > 0 ? n : null
})
const repairInitialPath = computed<string>(() => String(route.query.path || '').trim())

watch(
  () => route.query.tab,
  (val) => {
    const s = String(val || '')
    if (s === 'browse' || s === 'repair' || s === 'redundant') activeTab.value = s
  },
)

function selectTab(tab: FmTab) {
  activeTab.value = tab
  void router.replace({ path: route.path, query: tab === 'browse' ? {} : { ...route.query, tab } })
}

// ---------------- 统一文件浏览 & 零风控两层搜索 ----------------
const sources = ref<StorageSourceItem[]>([])
const activeSourceKey = ref('')
const currentPath = ref('')
const breadcrumbs = ref<Array<{ name: string; path: string }>>([])
const fromCache = ref(false)
const cachedAt = ref<string | null>(null)
const entries = ref<StorageEntryItem[]>([])
const loading = ref(false)
const refreshing = ref(false)

// 第 1 层：当前目录瞬时过滤（0 网络请求）
const instantFilter = ref('')
const caseSensitive = ref(false)

// 第 2 层：跨子目录搜索（本地直搜 / 云盘默认搜本地缓存，显式点按钮才走云端单次搜）
const deepSearchMode = ref(false)
const deepSearchLoading = ref(false)
const deepSearchMessage = ref('')
const deepSearchItems = ref<StorageEntryItem[]>([])

// 选中项
const selectedPaths = ref<string[]>([])
const selectedSet = computed(() => new Set(selectedPaths.value))

// 抽屉与弹窗
const organizeDrawerOpen = ref(false)
const organizeContext = ref<ManualOrganizeContext | null>(null)
const deleteDialogOpen = ref(false)
const deleteTarget = ref<ThoroughDeleteTarget | null>(null)

const activeSource = computed(() => sources.value.find((s) => s.source_key === activeSourceKey.value) || null)

function wildcardMatch(name: string, query: string): boolean {
  const q = query.trim()
  if (!q) return true
  const hay = caseSensitive.value ? name : name.toLowerCase()
  const pat = caseSensitive.value ? q : q.toLowerCase()
  if (!pat.includes('*') && !pat.includes('?')) return hay.includes(pat)
  const escaped = pat.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.')
  try {
    return new RegExp(escaped).test(hay)
  } catch {
    return hay.includes(pat)
  }
}

const displayEntries = computed(() => {
  const base = deepSearchMode.value ? deepSearchItems.value : entries.value
  const q = instantFilter.value.trim()
  if (!q || deepSearchMode.value) return base
  return base.filter((it) => wildcardMatch(it.name, q))
})

async function loadSources() {
  try {
    sources.value = await fetchStorageSources()
    if (!activeSourceKey.value && sources.value.length > 0) {
      activeSourceKey.value = sources.value[0].source_key
      currentPath.value = sources.value[0].root_path
      await loadDir(false)
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载存储源列表失败'))
  }
}

async function loadDir(refresh = false, targetPath?: string) {
  if (!activeSourceKey.value) return
  if (refresh) refreshing.value = true
  else loading.value = true
  deepSearchMode.value = false
  deepSearchMessage.value = ''
  selectedPaths.value = []
  try {
    const pathArg = targetPath !== undefined ? targetPath : currentPath.value
    const res = await browseStorageDir({
      source_key: activeSourceKey.value,
      path: pathArg,
      refresh,
    })
    currentPath.value = res.path
    breadcrumbs.value = res.breadcrumbs || []
    fromCache.value = Boolean(res.from_cache)
    cachedAt.value = res.cached_at || null
    entries.value = res.items || []
    if (refresh) toast.success('已单层刷新当前目录并清理过期幽灵缓存')
  } catch (err) {
    toast.error(extractErrorMessage(err, '读取目录失败'))
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

function handleSwitchSource(key: string) {
  activeSourceKey.value = key
  const src = sources.value.find((s) => s.source_key === key)
  currentPath.value = src?.root_path || '/'
  instantFilter.value = ''
  void loadDir(false, currentPath.value)
}

async function runDeepSearch(cloudLive = false) {
  const q = instantFilter.value.trim()
  if (!q || !activeSourceKey.value) return
  deepSearchLoading.value = true
  selectedPaths.value = []
  try {
    const res = await searchStorageFiles({
      source_key: activeSourceKey.value,
      path: currentPath.value,
      q,
      case_sensitive: caseSensitive.value,
      cloud_live: cloudLive,
    })
    deepSearchMode.value = true
    deepSearchItems.value = res.items || []
    deepSearchMessage.value = res.message || `共命中 ${deepSearchItems.value.length} 项`
  } catch (err) {
    toast.error(extractErrorMessage(err, '搜索失败'))
  } finally {
    deepSearchLoading.value = false
  }
}

function exitDeepSearch() {
  deepSearchMode.value = false
  deepSearchItems.value = []
  deepSearchMessage.value = ''
}

function toggleSelect(path: string) {
  const next = new Set(selectedPaths.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  selectedPaths.value = Array.from(next)
}

function toggleSelectAll() {
  const all = displayEntries.value.map((e) => e.path)
  const allPicked = all.length > 0 && all.every((p) => selectedSet.value.has(p))
  selectedPaths.value = allPicked ? [] : all
}

function openOrganizeForEntries(list: StorageEntryItem[]) {
  if (!activeSource.value || !list.length) return
  organizeContext.value = {
    storage_kind: activeSource.value.storage_kind,
    storage_label: activeSource.value.label,
    account_id: activeSource.value.account_id,
    account_name: activeSource.value.account_name,
    target_root: currentPath.value,
    items: list.map((e) => ({
      path: e.path,
      origin_path: e.path,
      name: e.name,
      origin_name: e.name,
      fid: e.fid,
    })),
  }
  organizeDrawerOpen.value = true
}

function openDeleteForEntries(list: StorageEntryItem[]) {
  if (!activeSource.value || !list.length) return
  deleteTarget.value = {
    kind: 'files',
    source_key: activeSource.value.source_key,
    title: list.length === 1 ? list[0].name : `${list.length} 个项目`,
    files: list.map((e) => ({ path: e.path, name: e.name, fid: e.fid, is_dir: e.is_dir })),
  }
  deleteDialogOpen.value = true
}

async function handleMkdir() {
  if (!activeSourceKey.value) return
  const name = window.prompt('请输入新文件夹名称：')
  if (!name || !name.trim()) return
  try {
    await mkdirInStorage({ source_key: activeSourceKey.value, parent_path: currentPath.value, name: name.trim() })
    toast.success(`已创建文件夹「${name.trim()}」`)
    await loadDir(activeSource.value?.storage_kind === 'cloud')
  } catch (err) {
    toast.error(extractErrorMessage(err, '创建文件夹失败'))
  }
}

async function handleRename(entry: StorageEntryItem) {
  if (!activeSourceKey.value) return
  const nextName = window.prompt('请输入新名称：', entry.name)
  if (!nextName || !nextName.trim() || nextName.trim() === entry.name) return
  try {
    await renameInStorage({
      source_key: activeSourceKey.value,
      path: entry.path,
      fid: entry.fid,
      new_name: nextName.trim(),
    })
    toast.success(`已重命名为「${nextName.trim()}」`)
    await loadDir(activeSource.value?.storage_kind === 'cloud')
  } catch (err) {
    toast.error(extractErrorMessage(err, '重命名失败'))
  }
}

async function handleEvictGhost(entry: StorageEntryItem) {
  if (!activeSourceKey.value) return
  try {
    const res = await evictGhostCache({ source_key: activeSourceKey.value, path: entry.path })
    toast.success(`已从本地缓存清理 ${res.evicted} 条幽灵记录`)
    await loadDir(false)
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理缓存失败'))
  }
}

onMounted(() => {
  void loadSources()
})
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="文件管理"
      subtitle="统一管理 8 大网盘与授权本地媒体目录（默认零风控缓存秒开 + 单层按需刷新防幽灵），并集成批量重整、综艺重编与冗余区"
      :icon="FolderOpen"
    >
      <template #tabs>
        <div class="mp-tabs">
          <button type="button" class="mp-tab" :class="activeTab === 'browse' ? 'mp-tab--active' : ''" @click="selectTab('browse')">
            <FolderOpen class="h-3.5 w-3.5" />
            <span>目录浏览与整理</span>
          </button>
          <button type="button" class="mp-tab" :class="activeTab === 'repair' ? 'mp-tab--active' : ''" @click="selectTab('repair')">
            <FolderSync class="h-3.5 w-3.5" />
            <span>批量重整 / 综艺重编</span>
          </button>
          <button type="button" class="mp-tab" :class="activeTab === 'redundant' ? 'mp-tab--active' : ''" @click="selectTab('redundant')">
            <Archive class="h-3.5 w-3.5" />
            <span>整理冗余区</span>
          </button>
        </div>
      </template>
    </PageHeader>

    <div class="mx-auto w-full max-w-[1440px] flex-1 overflow-y-auto px-4 py-4 pb-24 sm:px-6 space-y-4">
      <!-- Tab 2: 批量重整 / 综艺重编（原「库内重整」无损融合） -->
      <LibraryRepairSection
        v-if="activeTab === 'repair'"
        :initial-mode="repairInitialMode"
        :initial-account-id="repairInitialAccountId"
        :initial-path="repairInitialPath"
      />

      <!-- Tab 3: 整理冗余区 -->
      <RedundantSection v-else-if="activeTab === 'redundant'" />

      <!-- Tab 1: 统一文件管理中心 -->
      <template v-else>
        <!-- 定位说明条（与「批量重整」风格统一） -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3.5 py-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] shadow-2xs">
          <span class="font-semibold text-[hsl(var(--foreground))]">定位说明：</span>
          「目录浏览与整理」是全站统一的<strong>云盘 + 授权本地目录（含 STRM 媒体库）</strong>文件工作台——默认走本地目录缓存 0 风控秒开、支持单层按需刷新与全盘搜索，适合临时勾选文件手动整理入库、建目录/改名，或对整部剧执行防复活三档彻底清理；持续自动监控入库请前往「系统设置 → 目录与监控」，存量整库纠偏请使用右侧「批量重整」。
        </div>

        <!-- 存储源切换 + 缓存新鲜度 + 操作 -->
        <div class="glass-card p-3.5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2.5">
            <div class="flex flex-wrap items-center gap-2">
              <select
                v-model="activeSourceKey"
                class="h-9 min-w-[200px] rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs font-medium"
                @change="handleSwitchSource(activeSourceKey)"
              >
                <option v-for="s in sources" :key="s.source_key" :value="s.source_key">
                  {{ s.storage_kind === 'cloud' ? '☁️ ' : '💾 ' }}{{ s.label }}
                </option>
              </select>

              <span
                v-if="activeSource?.storage_kind === 'cloud'"
                class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2.5 py-1 text-[11px] text-[hsl(var(--muted-foreground))]"
              >
                <Clock class="h-3 w-3" />
                {{ fromCache ? (cachedAt ? `本地缓存 · ${formatTime(cachedAt)}` : '本地缓存（0 风控）') : '刚刚实时刷新' }}
              </span>
            </div>

            <div class="flex flex-wrap items-center gap-1.5">
              <Button variant="outline" size="sm" class="h-8 text-xs" @click="handleMkdir">
                <FolderPlus class="mr-1 h-3.5 w-3.5" />
                新建文件夹
              </Button>
              <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="refreshing || loading" @click="loadDir(true)">
                <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': refreshing }" />
                {{ activeSource?.storage_kind === 'cloud' ? '刷新当前目录（1次请求）' : '刷新目录' }}
              </Button>
            </div>
          </div>

          <!-- 面包屑导航 -->
          <div class="flex flex-wrap items-center gap-1 rounded-xl bg-[hsl(var(--muted)/0.35)] px-3 py-1.5 text-xs">
            <template v-for="(crumb, idx) in breadcrumbs" :key="crumb.path">
              <ChevronRight v-if="idx > 0" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
              <button
                type="button"
                class="rounded px-1.5 py-0.5 transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                :class="idx === breadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                @click="loadDir(false, crumb.path)"
              >
                {{ crumb.name }}
              </button>
            </template>
          </div>

          <!-- 零风控两层搜索栏 -->
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative min-w-[220px] flex-1">
              <Search class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <input
                v-model="instantFilter"
                type="text"
                placeholder="当前目录秒滤（支持 * / ?，0 请求）；按回车可跨子目录检索..."
                class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-9 pr-14 text-xs focus:border-[hsl(var(--primary))] focus:outline-none"
                @keyup.enter="runDeepSearch(false)"
              />
              <div class="absolute right-2 top-1/2 flex -translate-y-1/2 items-center gap-1">
                <button
                  type="button"
                  class="rounded px-1.5 py-0.5 font-mono text-[10px] transition cursor-pointer"
                  :class="caseSensitive ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
                  title="区分大小写"
                  @click="caseSensitive = !caseSensitive"
                >
                  Aa
                </button>
                <button
                  v-if="instantFilter"
                  type="button"
                  class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  @click="instantFilter = ''; exitDeepSearch()"
                >
                  <X class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <Button variant="outline" size="sm" class="h-9 text-xs" :disabled="!instantFilter.trim() || deepSearchLoading" @click="runDeepSearch(false)">
              <Loader2 v-if="deepSearchLoading" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              {{ activeSource?.storage_kind === 'cloud' ? '缓存全盘搜（0风控）' : '递归子目录搜' }}
            </Button>
            <Button
              v-if="activeSource?.storage_kind === 'cloud'"
              variant="outline"
              size="sm"
              class="h-9 text-xs"
              :disabled="instantFilter.trim().length < 2 || deepSearchLoading"
              title="显式发起单次网盘原生搜索（含 5 秒冷却防风控）"
              @click="runDeepSearch(true)"
            >
              <Sparkles class="mr-1 h-3.5 w-3.5 text-[hsl(var(--primary))]" />
              云端实时搜
            </Button>
          </div>

          <div v-if="deepSearchMode" class="flex items-center justify-between rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-1.5 text-xs text-sky-700 dark:text-sky-300">
            <span>{{ deepSearchMessage }}</span>
            <button type="button" class="font-medium underline cursor-pointer" @click="exitDeepSearch">返回当前目录</button>
          </div>
        </div>

        <!-- 文件列表 -->
        <div v-if="loading" class="flex items-center justify-center py-16 text-xs text-[hsl(var(--muted-foreground))]">
          <Loader2 class="mr-2 h-4 w-4 animate-spin" />
          加载目录中...
        </div>

        <div v-else-if="!displayEntries.length" class="glass-card py-16 text-center space-y-2">
          <FolderOpen class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground)/0.5)]" />
          <div class="text-sm font-medium">当前目录为空或无匹配项</div>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            若您刚在外部客户端上传了文件，请点击右上角「刷新当前目录」。
          </p>
        </div>

        <div v-else class="glass-card overflow-x-auto p-0 shadow-sm">
          <table class="w-full text-left text-xs">
            <thead class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="w-9 px-3 py-2.5">
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 accent-[hsl(var(--primary))] cursor-pointer"
                    :checked="displayEntries.length > 0 && displayEntries.every((e) => selectedSet.has(e.path))"
                    @change="toggleSelectAll"
                  />
                </th>
                <th class="px-3 py-2.5 font-medium">名称</th>
                <th class="hidden px-3 py-2.5 font-medium sm:table-cell">大小</th>
                <th class="hidden px-3 py-2.5 font-medium md:table-cell">更新时间</th>
                <th class="px-3 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
              <tr
                v-for="entry in displayEntries"
                :key="entry.path"
                class="transition hover:bg-[hsl(var(--muted)/0.35)]"
                :class="selectedSet.has(entry.path) ? 'bg-[hsl(var(--primary)/0.07)]' : ''"
              >
                <td class="px-3 py-2.5">
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 accent-[hsl(var(--primary))] cursor-pointer"
                    :checked="selectedSet.has(entry.path)"
                    @change="toggleSelect(entry.path)"
                  />
                </td>
                <td class="max-w-[440px] px-3 py-2.5">
                  <button
                    type="button"
                    class="flex max-w-full items-center gap-2 text-left"
                    :class="entry.is_dir ? 'font-semibold text-[hsl(var(--foreground))] hover:text-[hsl(var(--primary))] cursor-pointer' : 'text-[hsl(var(--foreground))] cursor-default'"
                    @click="entry.is_dir && loadDir(false, entry.path)"
                  >
                    <Folder v-if="entry.is_dir" class="h-4 w-4 shrink-0 text-amber-500" />
                    <FileIcon v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <div class="min-w-0">
                      <div class="truncate">{{ entry.name }}</div>
                      <div v-if="deepSearchMode" class="truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ entry.path }}</div>
                    </div>
                  </button>
                </td>
                <td class="hidden whitespace-nowrap px-3 py-2.5 text-[hsl(var(--muted-foreground))] sm:table-cell">
                  {{ entry.is_dir ? (entry.children_count != null ? `${entry.children_count} 项` : '目录') : formatBytes(entry.size) }}
                </td>
                <td class="hidden whitespace-nowrap px-3 py-2.5 text-[11px] text-[hsl(var(--muted-foreground))] md:table-cell">
                  {{ entry.updated_at ? formatTime(entry.updated_at) : '-' }}
                </td>
                <td class="whitespace-nowrap px-3 py-2.5 text-right">
                  <div class="inline-flex items-center gap-1">
                    <button
                      v-if="!entry.is_dir"
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] px-2 py-1 text-[11px] hover:bg-[hsl(var(--accent))] cursor-pointer"
                      @click="openOrganizeForEntries([entry])"
                    >
                      <Wand2 class="mr-0.5 inline h-3 w-3 text-[hsl(var(--primary))]" />
                      整理
                    </button>
                    <button
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                      title="重命名"
                      @click="handleRename(entry)"
                    >
                      <Pencil class="h-3.5 w-3.5" />
                    </button>
                    <button
                      v-if="entry.from_cache"
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                      title="若已在外部网盘删除，可点此清理幽灵缓存"
                      @click="handleEvictGhost(entry)"
                    >
                      <Eraser class="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] p-1 text-rose-500 hover:bg-rose-500/10 cursor-pointer"
                      title="删除 / 防复活清理"
                      @click="openDeleteForEntries([entry])"
                    >
                      <Trash2 class="h-3.5 w-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </div>

    <!-- 底部多选悬浮操作栏 -->
    <div
      v-if="activeTab === 'browse' && selectedPaths.length > 0"
      class="fixed bottom-20 left-1/2 z-40 flex -translate-x-1/2 items-center gap-2.5 rounded-full border border-[hsl(var(--primary)/0.45)] bg-[hsl(var(--card)/0.95)] px-4 py-2 shadow-xl backdrop-blur-md md:bottom-6"
    >
      <span class="text-xs font-semibold">已选 {{ selectedPaths.length }} 项</span>
      <Button
        size="sm"
        variant="outline"
        class="h-7 rounded-full text-xs"
        @click="openOrganizeForEntries(displayEntries.filter((e) => selectedSet.has(e.path) && !e.is_dir))"
      >
        <Wand2 class="mr-1 h-3.5 w-3.5" />
        手动整理
      </Button>
      <Button
        size="sm"
        variant="destructive"
        class="h-7 rounded-full text-xs"
        @click="openDeleteForEntries(displayEntries.filter((e) => selectedSet.has(e.path)))"
      >
        <Trash2 class="mr-1 h-3.5 w-3.5" />
        三档删除
      </Button>
      <button
        type="button"
        class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
        @click="selectedPaths = []"
      >
        <X class="h-3.5 w-3.5" />
      </button>
    </div>

    <ManualOrganizeDrawer
      v-model:open="organizeDrawerOpen"
      :context="organizeContext"
      @applied="loadDir(activeSource?.storage_kind === 'cloud')"
    />
    <ThoroughDeleteDialog
      v-model:open="deleteDialogOpen"
      :target="deleteTarget"
      @deleted="loadDir(false)"
    />
  </div>
</template>
