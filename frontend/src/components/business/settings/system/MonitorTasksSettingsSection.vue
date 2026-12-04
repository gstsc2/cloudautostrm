<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  BookmarkPlus,
  ChevronDown,
  ChevronRight,
  Copy,
  FileText,
  Folder,
  FolderOpen,
  FolderTree,
  HardDrive,
  Loader2,
  MoreHorizontal,
  Plus,
  Radar,
  RefreshCw,
  X,
} from 'lucide-vue-next'
import DriveIcon from '@/components/business/drive/DriveIcon.vue'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import CategoryRulesSection from '@/components/business/monitor/CategoryRulesSection.vue'
import MonitorSourcesSection from '@/components/business/monitor/MonitorSourcesSection.vue'
import ItemTemplatesSection from '@/components/business/monitor/ItemTemplatesSection.vue'
import { Button } from '@/components/ui/button'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { browseStorageDir, fetchStorageSources } from '@/api/organizeHub'
import type { StorageEntryItem, StorageSourceItem } from '@/types/organizeHub'
import { formatBytes } from '@/lib/capacity'
import { useToast } from '@/composables/useToast'

type ModalKind = 'rules' | 'sources' | 'templates' | null

const route = useRoute()
const router = useRouter()
const { toast } = useToast()
const { data: driveAccounts } = useDriveAccountsQuery()

const organizeRef = ref<InstanceType<typeof OrganizeTasksSection> | null>(null)
const activeModal = ref<ModalKind>(null)
const moreMenuOpen = ref(false)

function syncModalFromQuery(val: unknown) {
  const s = String(val || '')
  if (s === 'rules' || s === 'sources' || s === 'templates') {
    activeModal.value = s
  }
}

syncModalFromQuery(route.query.sub)

watch(
  () => route.query.sub,
  (val) => syncModalFromQuery(val),
)

function openModal(kind: Exclude<ModalKind, null>) {
  moreMenuOpen.value = false
  activeModal.value = kind
}

function closeModal() {
  activeModal.value = null
  if (route.query.sub) {
    void router.replace({ path: route.path, query: { ...route.query, sub: undefined } })
  }
}

const modalMeta = computed(() => {
  if (activeModal.value === 'rules') {
    return {
      title: '影视分类规则',
      subtitle: '按 TMDB 类型、语种、产地自动分流到不同媒体库子目录（按顺序首条命中，无条件为兜底）',
      icon: FolderTree,
    }
  }
  if (activeModal.value === 'sources') {
    return {
      title: '底层监控源管理（高级维护）',
      subtitle: '日常新建或删除监控目录卡已自动联动管理监控源；仅在需要多任务共享同一源或清理历史孤立源时在此查看',
      icon: Radar,
    }
  }
  return {
    title: '整理任务模板',
    subtitle: '将常用监控目录配置另存为模板，一键复用',
    icon: BookmarkPlus,
  }
})

// A+B 融合：仅展示「已启用」网盘卡片，隐藏停用灰卡；修复 DriveIcon :code 属性
const enabledStorageCards = computed(() => {
  return (driveAccounts.value || [])
    .filter((acc: any) => acc.enabled !== false)
    .map((acc: any) => {
      const capTotal = Number(acc.capacity_total || acc.total_capacity || 0)
      const capUsed = Number(acc.capacity_used || acc.used_capacity || 0)
      const pct = capTotal > 0 ? Math.min(100, Math.round((capUsed / capTotal) * 100)) : null
      return {
        key: `drive-${acc.id || acc.name}`,
        accountId: Number(acc.id || 0),
        name: acc.name || acc.account_name || '未命名网盘',
        driveType: acc.drive_type || 'quark',
        subtitle: capTotal > 0 ? `${formatBytes(capUsed)} / ${formatBytes(capTotal)}` : '点击原地浏览目录',
        pct,
      }
    })
})

const disabledCount = computed(() =>
  (driveAccounts.value || []).filter((acc: any) => acc.enabled === false).length,
)

// ===== 原地目录浏览抽屉弹窗（点击本地或网盘卡不跳转页面，支持零风控浏览 + 一键设为监控目录） =====
const browserOpen = ref(false)
const browserLoading = ref(false)
const browserRefreshing = ref(false)
const browserError = ref('')
const browserKind = ref<'local' | 'cloud'>('cloud')
const browserTitle = ref('')
const browserAccountName = ref('')
const browserSources = ref<StorageSourceItem[]>([])
const browserSourceKey = ref('')
const browserPath = ref('/')
const browserEntries = ref<StorageEntryItem[]>([])
const browserFromCache = ref(false)

const browserBreadcrumbs = computed(() => {
  const cur = String(browserPath.value || '/').trim() || '/'
  if (cur === '/') return [{ name: '根目录', path: '/' }]
  const parts = cur.split('/').filter(Boolean)
  const out = [{ name: '根目录', path: '/' }]
  let acc = ''
  for (const p of parts) {
    acc += `/${p}`
    out.push({ name: p, path: acc })
  }
  return out
})

async function loadBrowserDir(path: string, refresh = false) {
  if (!browserSourceKey.value) return
  if (refresh) browserRefreshing.value = true
  else browserLoading.value = true
  browserError.value = ''
  try {
    const res = await browseStorageDir({
      source_key: browserSourceKey.value,
      path,
      refresh,
    })
    browserPath.value = res.path || path
    browserEntries.value = res.items || []
    browserFromCache.value = Boolean(res.from_cache)
  } catch (e: any) {
    browserError.value = e?.response?.data?.message || e?.message || '读取目录失败'
    browserEntries.value = []
  } finally {
    browserLoading.value = false
    browserRefreshing.value = false
  }
}

async function openStorageBrowser(target: { kind: 'local' } | { kind: 'cloud'; accountId: number; name: string }) {
  browserOpen.value = true
  browserLoading.value = true
  browserError.value = ''
  browserEntries.value = []
  browserKind.value = target.kind
  browserTitle.value = target.kind === 'local' ? '本地目录（挂载盘 / STRM）' : `${target.name} · 目录浏览`
  browserAccountName.value = target.kind === 'cloud' ? target.name : ''
  try {
    const allSources = await fetchStorageSources()
    if (target.kind === 'local') {
      const locals = allSources.filter((s) => s.storage_kind === 'local')
      browserSources.value = locals
      if (!locals.length) {
        browserError.value = '暂未检测到已授权的本地目录（可在「播放与 302」配置 STRM 根目录或设置 MONITOR_LOCAL_ALLOWED_ROOTS）'
        browserSourceKey.value = ''
        browserLoading.value = false
        return
      }
      browserSourceKey.value = locals[0].source_key
      await loadBrowserDir(locals[0].root_path || '/', false)
    } else {
      const matched = allSources.find(
        (s) => s.storage_kind === 'cloud' && (s.account_id === target.accountId || s.account_name === target.name),
      )
      browserSources.value = matched ? [matched] : []
      if (!matched) {
        browserError.value = `未在存储源中找到「${target.name}」，请确认该网盘账号已登录并启用`
        browserSourceKey.value = ''
        browserLoading.value = false
        return
      }
      browserSourceKey.value = matched.source_key
      await loadBrowserDir('/', false)
    }
  } catch (e: any) {
    browserError.value = e?.message || '加载存储源失败'
    browserLoading.value = false
  }
}

function handleSwitchLocalSource(key: string) {
  const found = browserSources.value.find((s) => s.source_key === key)
  browserSourceKey.value = key
  void loadBrowserDir(found?.root_path || '/', false)
}

async function copyBrowserPath(path: string) {
  try {
    await navigator.clipboard.writeText(path)
    toast.success(`已复制路径：${path}`)
  } catch {
    toast.error('复制失败')
  }
}

function setCurrentAsMonitorDir(dirPath?: string) {
  const chosenPath = String(dirPath || browserPath.value || '/').trim() || '/'
  const folderName = chosenPath.split('/').filter(Boolean).pop() || (browserKind.value === 'local' ? '本地目录' : browserAccountName.value)
  browserOpen.value = false
  organizeRef.value?.openCreateWithPreset({
    source_type: browserKind.value === 'local' ? 'local' : 'account',
    account_name: browserKind.value === 'cloud' ? browserAccountName.value : '',
    dir_path: chosenPath,
    name: `${browserKind.value === 'local' ? '本地' : browserAccountName.value} · ${folderName}`,
  })
}
</script>

<template>
  <div class="space-y-5">
    <!-- A+B 融合顶部：仅显示已启用存储卡，单击原地弹出目录浏览 + 一键设为监控目录 -->
    <section class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 class="text-sm font-semibold text-[hsl(var(--foreground))]">存储与网盘</h2>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            单击任意卡片可原地零风控浏览目录并一键「设为监控目录」；已隐藏 {{ disabledCount }} 个停用账号
          </p>
        </div>
        <Button
          size="sm"
          variant="outline"
          class="h-8 rounded-xl text-xs"
          @click="router.push('/drives')"
        >
          <Plus class="mr-1 h-3.5 w-3.5" />
          管理 / 添加存储
        </Button>
      </div>

      <div class="grid gap-2.5 grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5">
        <!-- 本地存储卡 -->
        <button
          type="button"
          class="group flex items-center gap-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] px-3.5 py-2.5 text-left transition hover:border-[hsl(var(--primary)/0.55)] hover:bg-[hsl(var(--card))] hover:shadow-xs cursor-pointer"
          @click="openStorageBrowser({ kind: 'local' })"
        >
          <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--muted)/0.7)] text-[hsl(var(--foreground))]">
            <HardDrive class="h-4.5 w-4.5" />
          </div>
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5">
              <span class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">本地目录</span>
              <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
            </div>
            <div class="mt-0.5 truncate text-[11px] text-[hsl(var(--muted-foreground))]">
              挂载盘 / STRM · 点此浏览
            </div>
          </div>
        </button>

        <!-- 已启用网盘账号状态方卡 -->
        <button
          v-for="card in enabledStorageCards"
          :key="card.key"
          type="button"
          class="group flex items-center gap-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] px-3.5 py-2.5 text-left transition hover:border-[hsl(var(--primary)/0.55)] hover:bg-[hsl(var(--card))] hover:shadow-xs cursor-pointer"
          @click="openStorageBrowser({ kind: 'cloud', accountId: card.accountId, name: card.name })"
        >
          <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--muted)/0.45)]">
            <DriveIcon :code="card.driveType" size="sm" />
          </div>
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5">
              <span class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ card.name }}</span>
              <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
            </div>
            <div class="mt-0.5 truncate text-[11px] text-[hsl(var(--muted-foreground))]">
              {{ card.subtitle }}
            </div>
            <div v-if="card.pct !== null" class="mt-1 h-1 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
              <div
                class="h-full rounded-full transition-all"
                :class="card.pct >= 90 ? 'bg-rose-500' : card.pct >= 75 ? 'bg-amber-500' : 'bg-emerald-500'"
                :style="{ width: `${card.pct}%` }"
              />
            </div>
          </div>
        </button>
      </div>
    </section>

    <!-- MP v2 风格主区：监控与整理目录（头部右侧收口「分类规则」与「更多 ▾」抽屉入口） -->
    <section class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 class="text-sm font-semibold text-[hsl(var(--foreground))]">监控与整理目录</h2>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            每个目录卡一体化配置源路径、入库目标库、整理动作与后处理（删除目录卡会自动清理未被其他任务共用的监控源）
          </p>
        </div>

        <div class="flex items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            class="h-8 rounded-xl text-xs"
            @click="openModal('rules')"
          >
            <FolderTree class="mr-1.5 h-3.5 w-3.5" />
            分类规则
          </Button>

          <!-- 更多 ▾ 下拉菜单（低频高级项：底层监控源管理 / 任务模板） -->
          <div class="relative">
            <Button
              size="sm"
              variant="outline"
              class="h-8 rounded-xl text-xs"
              @click="moreMenuOpen = !moreMenuOpen"
            >
              <MoreHorizontal class="mr-1 h-3.5 w-3.5" />
              更多
              <ChevronDown class="ml-1 h-3 w-3 opacity-70" />
            </Button>

            <div
              v-if="moreMenuOpen"
              class="fixed inset-0 z-30"
              @click="moreMenuOpen = false"
            />
            <div
              v-if="moreMenuOpen"
              class="absolute right-0 top-9 z-40 w-48 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-1.5 shadow-lg"
            >
              <button
                type="button"
                class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                @click="openModal('sources')"
              >
                <Radar class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                <span>底层监控源管理</span>
              </button>
              <button
                type="button"
                class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                @click="openModal('templates')"
              >
                <BookmarkPlus class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                <span>整理任务模板</span>
              </button>
            </div>
          </div>
        </div>
      </div>

      <OrganizeTasksSection ref="organizeRef" />
    </section>

    <!-- 原地存储目录浏览弹窗（A+B 融合 B 部分：不离页逛目录 + 一键设为监控目录） -->
    <Teleport to="body">
      <div
        v-if="browserOpen"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-3 backdrop-blur-xs sm:p-6"
        @click.self="browserOpen = false"
      >
        <div class="flex max-h-[84vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xl">
          <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5 py-3.5">
            <div class="flex min-w-0 items-center gap-2">
              <FolderOpen class="h-4.5 w-4.5 shrink-0 text-[hsl(var(--primary))]" />
              <h3 class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ browserTitle }}</h3>
              <span
                v-if="browserKind === 'cloud' && browserSourceKey"
                class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
              >
                {{ browserFromCache ? '本地缓存 0 风控' : '实时刷新' }}
              </span>
            </div>
            <div class="flex items-center gap-1.5">
              <Button
                v-if="browserSourceKey"
                variant="outline"
                size="sm"
                class="h-7 text-xs"
                :disabled="browserRefreshing || browserLoading"
                @click="loadBrowserDir(browserPath, true)"
              >
                <RefreshCw class="mr-1 h-3 w-3" :class="{ 'animate-spin': browserRefreshing }" />
                刷新当前层
              </Button>
              <Button variant="ghost" size="sm" class="h-7 w-7 p-0" @click="browserOpen = false">
                <X class="h-4 w-4" />
              </Button>
            </div>
          </div>

          <!-- 本地多根目录切换 -->
          <div v-if="browserKind === 'local' && browserSources.length > 1" class="flex flex-wrap items-center gap-1.5 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-5 py-2 text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">本地根目录：</span>
            <button
              v-for="src in browserSources"
              :key="src.source_key"
              type="button"
              class="rounded-lg px-2.5 py-1 text-xs transition cursor-pointer"
              :class="browserSourceKey === src.source_key ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--background))] text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))]'"
              @click="handleSwitchLocalSource(src.source_key)"
            >
              {{ src.label }}
            </button>
          </div>

          <!-- 面包屑 + 当前路径动作 -->
          <div v-if="browserSourceKey" class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] px-5 py-2 text-xs">
            <div class="flex flex-wrap items-center gap-0.5">
              <template v-for="(crumb, idx) in browserBreadcrumbs" :key="crumb.path">
                <ChevronRight v-if="idx > 0" class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
                <button
                  type="button"
                  class="rounded px-1.5 py-0.5 hover:bg-[hsl(var(--accent))] cursor-pointer"
                  :class="idx === browserBreadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="loadBrowserDir(crumb.path, false)"
                >
                  {{ crumb.name }}
                </button>
              </template>
            </div>
            <div class="flex items-center gap-1.5">
              <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="copyBrowserPath(browserPath)">
                <Copy class="mr-1 h-3 w-3" />
                复制路径
              </Button>
              <Button size="sm" class="h-7 px-2.5 text-xs" @click="setCurrentAsMonitorDir(browserPath)">
                <Plus class="mr-1 h-3 w-3" />
                设为监控目录
              </Button>
            </div>
          </div>

          <!-- 目录列表 -->
          <div class="flex-1 overflow-y-auto p-4 min-h-[260px]">
            <div v-if="browserLoading" class="flex items-center justify-center py-12 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="mr-2 h-4 w-4 animate-spin" />
              正在加载目录...
            </div>
            <div v-else-if="browserError" class="rounded-xl border border-amber-500/35 bg-amber-500/10 p-4 text-xs text-amber-700 dark:text-amber-300">
              {{ browserError }}
            </div>
            <div v-else-if="browserEntries.length === 0" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">
              当前目录为空（若刚上传文件可点击右上角「刷新当前层」）
            </div>
            <div v-else class="divide-y divide-[hsl(var(--border)/0.5)]">
              <div
                v-for="entry in browserEntries"
                :key="entry.path"
                class="flex items-center justify-between gap-2 px-2 py-2 text-xs rounded-lg transition hover:bg-[hsl(var(--muted)/0.45)]"
              >
                <button
                  type="button"
                  class="flex min-w-0 flex-1 items-center gap-2 text-left"
                  :class="entry.is_dir ? 'cursor-pointer font-medium text-[hsl(var(--foreground))]' : 'cursor-default text-[hsl(var(--muted-foreground))]'"
                  @click="entry.is_dir && loadBrowserDir(entry.path, false)"
                >
                  <Folder v-if="entry.is_dir" class="h-4 w-4 shrink-0 text-amber-500" />
                  <FileText v-else class="h-4 w-4 shrink-0 opacity-65" />
                  <span class="truncate">{{ entry.name }}</span>
                </button>
                <div class="flex shrink-0 items-center gap-2">
                  <span v-if="!entry.is_dir && entry.size" class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                    {{ formatBytes(entry.size) }}
                  </span>
                  <button
                    v-if="entry.is_dir"
                    type="button"
                    class="rounded-md border border-[hsl(var(--border))] px-2 py-0.5 text-[11px] text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.1)] cursor-pointer"
                    @click.stop="setCurrentAsMonitorDir(entry.path)"
                  >
                    + 监控此目录
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div class="flex items-center justify-between border-t border-[hsl(var(--border))] px-5 py-2.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>如需完整手动整理、重命名或批量删剧，可前往「整理 → 文件管理」</span>
            <Button variant="ghost" size="sm" class="h-7 text-xs" @click="browserOpen = false; router.push('/organize/files')">
              前往文件管理 →
            </Button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 分类规则 / 底层监控源 / 任务模板 统一抽屉弹窗 -->
    <Transition name="fade">
      <div
        v-if="activeModal"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-3 sm:p-6"
        @click.self="closeModal"
      >
        <div class="flex max-h-[90vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xl">
          <div class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border))] px-5 py-3.5">
            <div class="flex min-w-0 items-center gap-2.5">
              <div class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
                <component :is="modalMeta.icon" class="h-4 w-4" />
              </div>
              <div class="min-w-0">
                <h3 class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ modalMeta.title }}</h3>
                <p class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ modalMeta.subtitle }}</p>
              </div>
            </div>
            <Button variant="ghost" size="sm" class="h-8 w-8 rounded-lg p-0" @click="closeModal">
              <X class="h-4 w-4" />
            </Button>
          </div>
          <div class="flex-1 overflow-y-auto p-5">
            <CategoryRulesSection v-if="activeModal === 'rules'" />
            <MonitorSourcesSection v-else-if="activeModal === 'sources'" />
            <ItemTemplatesSection v-else-if="activeModal === 'templates'" />
          </div>
        </div>
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.15s ease;
}
.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>
