<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ChevronRight, Folder, FolderOpen, FolderPlus, Home, Loader2, RefreshCw, Search, X } from 'lucide-vue-next'
import { browseStorageDir, mkdirInStorage } from '@/api/organizeHub'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

interface DriveDirEntry {
  fid: string
  name: string
  path: string
  is_dir: boolean
}

const props = withDefaults(
  defineProps<{
    open: boolean
    accountId: number | null
    accountName: string
    initialPath?: string
    title?: string
  }>(),
  {
    initialPath: '/',
    title: '选择云盘目录',
  },
)

const emit = defineEmits<{
  (e: 'update:open', value: boolean): void
  (e: 'select', path: string): void
}>()

const { toast } = useToast()

const loading = ref(false)
const creatingDir = ref(false)
const showMkdirInput = ref(false)
const newFolderName = ref('')
const filterText = ref('')
const errorMsg = ref('')
const fromCache = ref(false)
const currentPath = ref('/')
const folders = ref<DriveDirEntry[]>([])

let loadSeq = 0
let loadAbort: AbortController | null = null

const sourceKey = computed(() => (props.accountId ? `account:${props.accountId}` : ''))

const breadcrumbs = computed(() => {
  const norm = normalizePath(currentPath.value)
  if (norm === '/') return [{ name: '根目录', path: '/' }]
  const segs = norm.split('/').filter(Boolean)
  const list = [{ name: '根目录', path: '/' }]
  let acc = ''
  for (const s of segs) {
    acc += `/${s}`
    list.push({ name: s, path: acc })
  }
  return list
})

const filteredFolders = computed(() => {
  const q = filterText.value.trim().toLowerCase()
  if (!q) return folders.value
  return folders.value.filter((it) => it.name.toLowerCase().includes(q))
})

function normalizePath(raw?: string): string {
  const s = String(raw || '/').trim().replace(/\\/g, '/')
  if (!s || s === '/') return '/'
  const parts = s.split('/').filter((p) => p && p !== '.')
  return '/' + parts.join('/')
}

async function loadDir(path: string, refresh = false, fallbackToRoot = false) {
  if (!sourceKey.value) return
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
  const seq = ++loadSeq
  const ctrl = new AbortController()
  loadAbort = ctrl
  loading.value = true
  errorMsg.value = ''
  filterText.value = ''
  const norm = normalizePath(path)
  try {
    const res = await browseStorageDir(
      {
        source_key: sourceKey.value,
        path: norm,
        refresh,
        intent: 'dir_picker',
      },
      ctrl.signal,
    )
    if (seq !== loadSeq) return
    currentPath.value = normalizePath(res?.path || norm)
    fromCache.value = Boolean(res?.from_cache)
    folders.value = (res?.items || [])
      .filter((it) => Boolean(it.is_dir))
      .map((it) => ({ fid: it.fid, name: it.name, path: it.path, is_dir: true }))
  } catch (e: any) {
    if (e?.code === 'ERR_CANCELED' || e?.name === 'CanceledError' || e?.name === 'AbortError' || seq !== loadSeq) {
      return
    }
    if (fallbackToRoot && norm !== '/') {
      await loadDir('/', false, false)
      return
    }
    const label = props.accountName || '当前网盘账号'
    errorMsg.value = extractErrorMessage(e, `加载「${label}」目录失败，请确认账号已启用且登录态有效`)
    folders.value = []
  } finally {
    if (loadAbort === ctrl) loadAbort = null
    if (seq === loadSeq) loading.value = false
  }
}

async function handleCreateFolder() {
  const name = newFolderName.value.trim()
  if (!name || !sourceKey.value || creatingDir.value) return
  if (name.includes('/') || name.includes('\\') || name === '.' || name === '..') {
    toast.error('文件夹名称不能包含斜杠或相对路径')
    return
  }
  creatingDir.value = true
  try {
    const res = await mkdirInStorage({
      source_key: sourceKey.value,
      parent_path: currentPath.value,
      name,
    })
    toast.success(`已新建文件夹「${name}」`)
    newFolderName.value = ''
    showMkdirInput.value = false
    const createdPath = res?.path ? normalizePath(res.path) : normalizePath(`${currentPath.value}/${name}`)
    await loadDir(createdPath, false, false)
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '新建文件夹失败'))
  } finally {
    creatingDir.value = false
  }
}

function enterFolder(item: DriveDirEntry) {
  const nextPath = item.path ? normalizePath(item.path) : normalizePath(`${currentPath.value}/${item.name}`)
  void loadDir(nextPath, false, false)
}

function jumpToBreadcrumb(path: string) {
  void loadDir(path, false, false)
}

function goUp() {
  const norm = normalizePath(currentPath.value)
  if (norm === '/') return
  const parts = norm.split('/').filter(Boolean)
  parts.pop()
  const parent = parts.length ? '/' + parts.join('/') : '/'
  void loadDir(parent, false, false)
}

function confirmSelection() {
  emit('select', normalizePath(currentPath.value))
  emit('update:open', false)
}

function close() {
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
  showMkdirInput.value = false
  newFolderName.value = ''
  emit('update:open', false)
}

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) {
    close()
  }
}

onMounted(() => window.addEventListener('keydown', handleKeydown))
onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
  loadAbort?.abort()
  loadAbort = null
})

watch(
  () => [props.open, props.accountId],
  ([isOpen, accId]) => {
    if (isOpen && accId) {
      showMkdirInput.value = false
      newFolderName.value = ''
      const start = normalizePath(props.initialPath || '/')
      void loadDir(start, false, true)
    }
  },
)
</script>

<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition duration-200 ease-out"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition duration-150 ease-in"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div
        v-if="open"
        class="modal-backdrop fixed inset-0 z-[70] flex items-center justify-center p-3 sm:p-6"
        @click.self="close"
      >
        <div
          class="modal-surface flex max-h-[82dvh] w-full max-w-xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]"
        >
          <!-- Header -->
          <div class="modal-header flex items-center justify-between gap-3 px-5 py-4">
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <FolderOpen class="h-4 w-4 shrink-0 text-amber-500" />
                <h3 class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">
                  {{ title }} · {{ accountName }}
                </h3>
                <span
                  v-if="!loading && !errorMsg"
                  class="shrink-0 rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
                >
                  {{ fromCache ? '缓存秒开' : '实时列表' }}
                </span>
              </div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                点击文件夹逐级进入，支持秒滤与原地新建子目录，确认后点右下角「选择当前目录」。
              </p>
            </div>
            <button
              type="button"
              class="rounded-full p-1.5 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="close"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <!-- Breadcrumb + filter toolbar -->
          <div class="space-y-2 border-b border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] px-4 py-2.5 text-xs">
            <div class="flex items-center justify-between gap-2">
              <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1">
                <button
                  v-for="(crumb, idx) in breadcrumbs"
                  :key="crumb.path"
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 transition hover:bg-[hsl(var(--accent))] cursor-pointer"
                  :class="idx === breadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="jumpToBreadcrumb(crumb.path)"
                >
                  <Home v-if="idx === 0" class="h-3 w-3" />
                  <ChevronRight v-else class="h-3 w-3 opacity-60" />
                  <span class="max-w-[140px] truncate">{{ crumb.name }}</span>
                </button>
              </div>
              <div class="flex shrink-0 items-center gap-1">
                <Button v-if="currentPath !== '/'" variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="loading" @click="goUp">
                  返回上级
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-xs"
                  title="在当前目录下新建子文件夹"
                  :disabled="loading || creatingDir"
                  @click="showMkdirInput = !showMkdirInput"
                >
                  <FolderPlus class="mr-1 h-3.5 w-3.5" />
                  新建
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  class="h-7 w-7 p-0"
                  title="实时刷新当前目录（1 次请求）"
                  :disabled="loading"
                  @click="loadDir(currentPath, true, false)"
                >
                  <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
                </Button>
              </div>
            </div>

            <!-- Inline mkdir -->
            <div v-if="showMkdirInput" class="flex items-center gap-2">
              <input
                v-model="newFolderName"
                type="text"
                placeholder="输入新子文件夹名称（如：4K 电影）..."
                class="h-8 flex-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs focus:border-[hsl(var(--primary))] focus:outline-none"
                @keyup.enter="handleCreateFolder"
              />
              <Button size="sm" class="h-8 text-xs" :disabled="creatingDir || !newFolderName.trim()" @click="handleCreateFolder">
                {{ creatingDir ? '创建中...' : '确定创建' }}
              </Button>
            </div>

            <!-- Quick filter -->
            <div v-if="folders.length > 6" class="relative">
              <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <input
                v-model="filterText"
                type="text"
                placeholder="筛选当前目录下的子文件夹（0 请求）..."
                class="h-7 w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-8 pr-7 text-xs focus:border-[hsl(var(--primary))] focus:outline-none"
              />
              <button
                v-if="filterText"
                type="button"
                class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="filterText = ''"
              >
                <X class="h-3 w-3" />
              </button>
            </div>
          </div>

          <!-- Folder list -->
          <div class="flex-1 overflow-y-auto px-4 py-3">
            <div v-if="loading && !folders.length" class="flex items-center justify-center gap-2 py-12 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="h-4 w-4 animate-spin" />
              正在读取云盘目录...
            </div>
            <div
              v-else-if="errorMsg"
              class="rounded-xl border border-rose-500/30 bg-rose-500/8 px-3.5 py-3 text-xs text-rose-600 dark:text-rose-300"
            >
              {{ errorMsg }}
            </div>
            <div
              v-else-if="!filteredFolders.length"
              class="flex flex-col items-center justify-center gap-1.5 py-10 text-xs text-[hsl(var(--muted-foreground))]"
            >
              <Folder class="h-6 w-6 opacity-50" />
              <span>{{ filterText ? '没有匹配的子文件夹' : '当前目录下没有子文件夹，可直接选择当前路径或点上方「新建」' }}</span>
            </div>
            <div
              v-else
              class="divide-y divide-[hsl(var(--border)/0.5)] rounded-xl border border-[hsl(var(--border)/0.7)] transition-opacity"
              :class="loading ? 'opacity-60 pointer-events-none' : ''"
            >
              <button
                v-for="item in filteredFolders"
                :key="item.fid || item.name"
                type="button"
                class="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left text-xs transition hover:bg-[hsl(var(--accent)/0.65)] cursor-pointer"
                @click="enterFolder(item)"
              >
                <span class="flex min-w-0 items-center gap-2">
                  <Folder class="h-4 w-4 shrink-0 text-amber-500" />
                  <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.name }}</span>
                </span>
                <ChevronRight class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
              </button>
            </div>
          </div>

          <!-- Footer -->
          <div class="modal-footer flex flex-wrap items-center justify-between gap-2 px-5 py-3">
            <div class="min-w-0 flex-1 truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]" :title="currentPath">
              当前路径：<span class="font-semibold text-[hsl(var(--foreground))]">{{ currentPath }}</span>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <Button variant="outline" size="sm" @click="close">取消</Button>
              <Button size="sm" :disabled="loading || Boolean(errorMsg)" @click="confirmSelection">
                选择当前目录
              </Button>
            </div>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
