<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  Activity,
  ArrowUpRight,
  Check,
  CheckCircle2,
  ChevronDown,
  Download,
  Eye,
  FileVideo,
  FolderOpen,
  Loader2,
  RefreshCw,
  ScanSearch,
  Sparkles,
  TrendingUp,
} from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import {
  downloadLibraryHealthExport,
  fetchLibraryHealthJob,
  fetchLibraryHealthLatest,
  startLibraryHealthScan,
  syncLibraryMediainfo,
  cancelMediainfoJob,
  fetchMediainfoJob,
  fetchMediainfoCacheConfig,
  updateMediainfoCacheConfig,
  type MediainfoCacheConfig,
  type MediainfoJob,
  type LibraryHealthCounts,
  type LibraryHealthLatestResult,
  type LibraryHealthSampleItem,
  type LibraryRootOption,
  type LibraryMediainfoSyncResult,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { formatTime } from '@/lib/monitorOrganize'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'

const router = useRouter()
const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const scanning = ref(false)
const syncingMediainfo = ref(false)
const previewingMediainfo = ref(false)
const probingMediainfo = ref(false)
const overwriteMediainfo = ref(false)
const exporting = ref(false)
const data = ref<LibraryHealthLatestResult | null>(null)
const scanRoot = ref('/')
const scanRootTouched = ref(false)
const rootPickerOpen = ref(false)
const customRootDraft = ref('')
const lastMediainfoSync = ref<LibraryMediainfoSyncResult | null>(null)
const activeCategory = ref<keyof LibraryHealthCounts>('duplicate')

const useSha1Cache = ref(true)
const useEmbySync = ref(true)
const cacheOpen = ref(false)
const cacheBusy = ref(false)
const cacheDraft = ref<MediainfoCacheConfig | null>(null)
const cacheToken = ref('')
const clearToken = ref(false)
let cacheOrigin = ''
const job = ref<MediainfoJob | null>(null)
const cancelling = ref(false)
const progressUnavailable = ref(false)
const jobLabels = {
  queued: '等待执行', running: '正在补齐', completed: '已完成',
  partial: '部分完成', failed: '补齐失败', cancelled: '已取消',
}
const busy = computed(() => syncingMediainfo.value || previewingMediainfo.value || probingMediainfo.value)
const progress = computed(() => Math.min(100, Math.max(0, job.value?.progress_pct ?? (job.value?.status === 'completed' ? 100 : 0))))
const lifetime = new AbortController()
let reqSeq = 0
let jobController: AbortController | undefined
let jobTimer: ReturnType<typeof setTimeout> | undefined

watch([scanRoot, overwriteMediainfo, useSha1Cache, useEmbySync], () => {
  lastMediainfoSync.value = null
  if (!busy.value) job.value = null
})

const syncResultClass = computed(() => {
  const result = lastMediainfoSync.value
  if (!result) return ''
  if (!result.ok || (result.write_failed > 0 && !result.written)) {
    return 'border-rose-500/35 bg-rose-500/5 text-rose-700 dark:text-rose-300'
  }
  if (result.partial || result.write_failed > 0) return 'border-amber-500/35 bg-amber-500/5 text-amber-700 dark:text-amber-300'
  return result.dry_run
    ? 'border-sky-500/35 bg-sky-500/5 text-[hsl(var(--foreground))]'
    : 'border-emerald-500/30 bg-emerald-500/5 text-[hsl(var(--foreground))]'
})

const rootGroups = computed(() => {
  const groups = data.value?.root_groups
  const all: LibraryRootOption = { path: '/', label: '/（全部媒体库）', badge: '推荐 · 仅读本地缓存', kind: 'all' }
  const legacy = (data.value?.available_roots ?? []).filter(path => path !== '/')
    .map((path): LibraryRootOption => ({ path, label: path, badge: '', kind: 'media_dir' }))
  return [
    { title: '全部媒体库', items: groups?.all?.length ? groups.all : [all] },
    { title: '按网盘筛选', items: groups?.drives ?? [] },
    { title: groups ? '媒体目录' : '可选目录', items: groups?.media_dirs ?? legacy },
  ].filter(group => group.items.length)
})

function openRootPicker() {
  if (scanning.value || busy.value) return
  customRootDraft.value = scanRoot.value === '/' ? '' : scanRoot.value
  rootPickerOpen.value = true
}

function selectScanRoot(path: string) {
  const parts = path.trim().replaceAll('\\', '/').split('/').filter(Boolean)
  if (!path.trim() || parts.some(part => part === '.' || part === '..' || part.includes(':'))) {
    return toast.info('请选择有效的媒体库目录')
  }
  scanRoot.value = '/' + parts.join('/')
  scanRootTouched.value = true
  rootPickerOpen.value = false
}

function applyCustomRoot() {
  if (!customRootDraft.value.trim()) return toast.info('请填写目录，或选择上方的全部目录')
  selectScanRoot(customRootDraft.value)
}

function effectiveScanRoot(): string {
  const cleaned = String(scanRoot.value || '').trim()
  return cleaned || '/'
}

let pollTimer: ReturnType<typeof setTimeout> | null = null

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

onBeforeUnmount(() => {
  lifetime.abort()
  stopPoll()
  stopJobPoll()
})

const CATEGORY_META: Array<{ key: keyof LibraryHealthCounts; label: string; desc: string; tone: string }> = [
  { key: 'duplicate', label: '重复文件', desc: '同作品同季集 >=2 或同体积高相似', tone: 'text-rose-600 dark:text-rose-400' },
  { key: 'low_bitrate', label: '低码率', desc: '按分辨率分档（FHD 8/4，SD 3/2 Mbps）', tone: 'text-amber-600 dark:text-amber-400' },
  { key: 'quality_unknown', label: '质量未知', desc: '缺 mediainfo，可点上方「补齐 MediaInfo」同步', tone: 'text-slate-600 dark:text-slate-300' },
  { key: 'no_subtitle', label: '无字幕', desc: '已检 mediainfo 确认无外挂/内嵌字幕', tone: 'text-sky-600 dark:text-sky-400' },
  { key: 'unknown_subtitle', label: '字幕未知', desc: '缺 mediainfo，可点上方「补齐 MediaInfo」同步', tone: 'text-slate-600 dark:text-slate-300' },
  { key: 'no_poster', label: '无封面', desc: '缺 poster/folder/fanart/<名>.jpg', tone: 'text-violet-600 dark:text-violet-400' },
  { key: 'bad_naming', label: '命名不规范', desc: '不符合 SxxExx / .YYYY. 规范', tone: 'text-orange-600 dark:text-orange-400' },
]

async function loadLatest() {
  loading.value = true
  try {
    const seq = reqSeq
    const latest = await fetchLibraryHealthLatest(8, lifetime.signal)
    if (lifetime.signal.aborted) return
    data.value = latest
    const activeId = latest.active_mediainfo_job_id
    if (activeId && !busy.value && seq === reqSeq && job.value?.job_id !== activeId) {
      resumeJob(activeId)
    }
    if (!scanRootTouched.value) {
      scanRoot.value = '/'
    }
    scanning.value = Boolean(data.value.running)
    if (data.value.running && data.value.job_id) {
      void pollScanJob(data.value.job_id)
    } else if (data.value.running) {
      stopPoll()
      pollTimer = setTimeout(() => void loadLatest(), 3000)
    }
  } catch (e: any) {
    if (!lifetime.signal.aborted) toast.error(extractErrorMessage(e, '加载媒体库健康报告失败'))
  } finally {
    loading.value = false
  }
}

async function pollScanJob(jobId: string) {
  stopPoll()
  try {
    const job = await fetchLibraryHealthJob(jobId)
    if (lifetime.signal.aborted) return
    if (job.status === 'completed') {
      scanning.value = false
      toast.success('媒体库健康扫描已完成')
      await loadLatest()
      return
    }
    if (job.status === 'failed') {
      scanning.value = false
      toast.error(job.error || '媒体库健康扫描失败')
      return
    }
    pollTimer = setTimeout(() => void pollScanJob(jobId), 2000)
  } catch (e: any) {
    scanning.value = false
    toast.error(e?.message || '查询扫描进度失败')
  }
}

async function handleScanNow() {
  scanning.value = true
  try {
    const res = await startLibraryHealthScan({ root: effectiveScanRoot(), send_notify: false })
    toast.info(`已启动后台只读健康扫描（目录：${effectiveScanRoot()}）`)
    void pollScanJob(res.job_id)
  } catch (e: any) {
    scanning.value = false
    toast.error(extractErrorMessage(e, '启动库健康扫描失败'))
  }
}

function stopJobPoll() {
  reqSeq++
  clearTimeout(jobTimer)
  jobController?.abort()
}

function resetBusy() {
  syncingMediainfo.value = previewingMediainfo.value = probingMediainfo.value = false
  cancelling.value = progressUnavailable.value = false
}

function showResult(res: LibraryMediainfoSyncResult) {
  lastMediainfoSync.value = res
  if (res.write_failed > 0) {
    const message = `已写入 ${res.written} 项，${res.write_failed} 项写入失败，请检查目录权限和剩余空间`
    if (res.written > 0 && res.ok) toast.info(message)
    else toast.error(message)
  } else if (!res.ok) toast.error(res.message || '同步 MediaInfo 失败')
  else if (res.dry_run || res.partial) toast.info(res.message || '请查看补齐结果')
  else toast.success(res.message || 'MediaInfo 已补齐')
  if (!res.dry_run && res.rescanned) void loadLatest()
}

function resumeJob(id: string, initial?: MediainfoJob) {
  stopJobPoll()
  jobController = new AbortController()
  lastMediainfoSync.value = null
  if (!busy.value) syncingMediainfo.value = true
  job.value = initial ?? { ok: true, job_id: id, status: 'queued' }
  void pollJob(id, reqSeq, jobController.signal)
}

async function pollJob(id: string, seq: number, signal: AbortSignal, cancel = false) {
  try {
    const snapshot = cancel ? await cancelMediainfoJob(id, signal) : await fetchMediainfoJob(id, signal)
    if (seq !== reqSeq || signal.aborted) return
    progressUnavailable.value = false
    if (snapshot.status) job.value = {
      ...job.value, ...snapshot, job_id: id,
      progress_pct: snapshot.progress_pct ?? (['completed', 'partial'].includes(snapshot.status) ? 100 : job.value?.progress_pct),
    }
    if (snapshot.status && snapshot.status !== 'queued' && snapshot.status !== 'running') {
      resetBusy()
      if (snapshot.status === 'failed' && snapshot.result?.write_failed) showResult({ ...snapshot.result, ok: false })
      else if (snapshot.status === 'failed') toast.error(snapshot.error || snapshot.message || '同步 MediaInfo 失败')
      else if (snapshot.status === 'cancelled') toast.info('已取消 MediaInfo 补齐')
      else if (snapshot.result) showResult({
        ...snapshot.result,
        partial: snapshot.status === 'partial' || snapshot.result.partial,
      })
      else if (snapshot.status === 'partial') toast.info(snapshot.message || 'MediaInfo 部分完成')
      else toast.success(snapshot.message || 'MediaInfo 已补齐')
      return
    }
  } catch (err: any) {
    if (seq !== reqSeq || signal.aborted) return
    if (cancel) {
      cancelling.value = false
      toast.error('取消请求失败，正在重新查询进度')
    } else if ([401, 403, 404].includes(err?.response?.status)) {
      resetBusy()
      job.value = null
      toast.error('无法访问补齐任务，请刷新后重试')
      return
    } else progressUnavailable.value = true
  }
  jobTimer = setTimeout(() => void pollJob(id, seq, signal), progressUnavailable.value ? 5000 : 2000)
}

function cancelJob() {
  if (!canWrite.value || !busy.value || !job.value || cancelling.value) return
  cancelling.value = true
  stopJobPoll()
  jobController = new AbortController()
  void pollJob(job.value.job_id, reqSeq, jobController.signal, true)
}

async function handleSyncMediainfo(probeMissing = false, dryRun = false) {
  if (!canWrite.value || busy.value || scanning.value) return
  if (!useSha1Cache.value && !useEmbySync.value) return toast.info('请至少选择一种补齐来源')
  stopJobPoll()
  const seq = reqSeq
  jobController = new AbortController()
  job.value = null
  lastMediainfoSync.value = null
  if (dryRun) previewingMediainfo.value = true
  else if (probeMissing) probingMediainfo.value = true
  else syncingMediainfo.value = true
  try {
    const res = await syncLibraryMediainfo({
      root: effectiveScanRoot(),
      overwrite: overwriteMediainfo.value,
      probe_missing: !dryRun && probeMissing && useEmbySync.value,
      max_probe: 15,
      rescan_health: !dryRun,
      dry_run: dryRun,
      async_job: !dryRun,
      use_sha1_cache: useSha1Cache.value,
      use_emby_sync: useEmbySync.value,
      signal: jobController.signal,
    })
    if (seq !== reqSeq) return
    if ('job_id' in res) resumeJob(res.job_id, res)
    else showResult(res)
  } catch (e: any) {
    if (seq !== reqSeq) return
    const body = e?.response?.data
    const id = body?.job_id ?? body?.detail?.job_id ?? body?.data?.job_id
    if (e?.response?.status === 409 && id) {
      toast.info('已有补齐任务，已显示其进度')
      resumeJob(id)
    } else toast.error(extractErrorMessage(e, '同步 MediaInfo 失败'))
  } finally {
    if (seq === reqSeq) resetBusy()
  }
}

function origin(url: string) {
  try { return new URL(url).origin } catch { return '' }
}

async function openCacheConfig() {
  if (cacheBusy.value || !canWrite.value) return
  cacheBusy.value = true
  try {
    const cfg = await fetchMediainfoCacheConfig(lifetime.signal)
    if (lifetime.signal.aborted) return
    cacheOrigin = origin(cfg.custom_ff_base_url)
    cacheDraft.value = {
      enabled: cfg.enabled, provider_mode: cfg.provider_mode, custom_ff_base_url: cfg.custom_ff_base_url || '',
      official_pro_enabled: cfg.official_pro_enabled, batch_size: cfg.batch_size, timeout_sec: cfg.timeout_sec,
      local_head_probe_enabled: cfg.local_head_probe_enabled ?? false,
      local_head_probe_max_files: cfg.local_head_probe_max_files ?? 200,
      local_head_probe_skip_high_risk: cfg.local_head_probe_skip_high_risk ?? true,
    }
    cacheToken.value = ''
    clearToken.value = false
    cacheOpen.value = true
  } catch {
    if (!lifetime.signal.aborted) toast.error('读取缓存服务配置失败')
  } finally {
    cacheBusy.value = false
  }
}

async function saveCacheConfig() {
  const cfg = cacheDraft.value
  if (!canWrite.value || !cfg || cacheBusy.value) return
  const url = cfg.custom_ff_base_url.trim()
  if (cfg.enabled && cfg.provider_mode === 'custom_only' && !url) return toast.info('请填写自定义服务地址')
  const changed = cacheOrigin && origin(url) !== cacheOrigin
  cacheBusy.value = true
  try {
    await updateMediainfoCacheConfig({
      ...cfg, custom_ff_base_url: url,
      official_pro_enabled: cfg.provider_mode === 'official_pro' || cfg.official_pro_enabled,
      custom_ff_api_token: clearToken.value || changed ? '' : cacheToken.value.trim() || undefined,
    }, lifetime.signal)
    if (lifetime.signal.aborted) return
    cacheOpen.value = false
    cacheToken.value = ''
    useSha1Cache.value = cfg.local_head_probe_enabled || (cfg.enabled && cfg.provider_mode !== 'off')
    lastMediainfoSync.value = null
    toast.success('缓存服务配置已保存')
  } catch {
    if (!lifetime.signal.aborted) toast.error('保存失败，请检查服务地址和参数')
  } finally {
    cacheBusy.value = false
  }
}

function formatPlannedAction(action: string): string {
  if (action === 'create') return '新建'
  if (action === 'merge') return '按字段补全'
  if (action === 'overwrite') return '强制覆盖'
  return action
}

async function handleExportCsv() {
  exporting.value = true
  try {
    const blob = await downloadLibraryHealthExport('csv', effectiveScanRoot())
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `library-health-${new Date().toISOString().slice(0, 10)}.csv`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    toast.success('库健康明细 CSV 已导出')
  } catch (e: any) {
    toast.error(e?.message || '导出库健康明细失败')
  } finally {
    exporting.value = false
  }
}

const currentSamples = computed(() => {
  const latest = data.value?.latest
  if (!latest) return []
  return latest.samples?.[activeCategory.value] || []
})

function extractParentDir(filePath: string): string {
  const clean = String(filePath || '').trim().replace(/\\/g, '/').replace(/\/+$/, '')
  if (!clean) return '/'
  const idx = clean.lastIndexOf('/')
  if (idx <= 0) return '/'
  return clean.slice(0, idx)
}

function getCategoryFixAction(cat: keyof LibraryHealthCounts): { label: string; go: () => void } | null {
  const root = effectiveScanRoot()
  if (cat === 'no_poster') {
    return {
      label: '前往刮削补全海报 →',
      go: () => {
        const query: Record<string, string> = { section: 'media_library', sub: 'scrape' }
        if (root && root !== '/') query.dir_prefix = root
        void router.push({ path: '/settings', query })
      },
    }
  }
  if (cat === 'duplicate') {
    return {
      label: '前往重复影片去重 →',
      go: () => void router.push({ path: '/settings', query: { section: 'media_library', sub: 'dedup' } }),
    }
  }
  if (cat === 'bad_naming') {
    return {
      label: '前往文件管理处理 →',
      go: () => {
        const query: Record<string, string> = {}
        if (root && root !== '/') query.path = root
        void router.push({ path: '/organize/files', query })
      },
    }
  }
  return null
}

function extractLeafName(filePath: string): string {
  const clean = String(filePath || '').trim().replace(/\\/g, '/').replace(/\/+$/, '')
  if (!clean) return ''
  const idx = clean.lastIndexOf('/')
  return idx >= 0 ? clean.slice(idx + 1) : clean
}

function goFixSampleRow(item: LibraryHealthSampleItem) {
  if (activeCategory.value === 'no_poster') {
    const workName = extractLeafName(item.path)
    const query: Record<string, string> = { section: 'media_library', sub: 'scrape' }
    if (workName) query.q = workName
    void router.push({ path: '/settings', query })
    return
  }
  if (activeCategory.value === 'duplicate') {
    const query: Record<string, string> = {
      section: 'media_library', sub: 'dedup', from: 'health', dir: extractParentDir(item.path),
    }
    if (item.account_id != null) query.account_id = String(item.account_id)
    else if (item.account_name) query.account_name = item.account_name
    void router.push({ path: '/settings', query })
    return
  }
  const parentDir = extractParentDir(item.path)
  const query: Record<string, string> = { path: parentDir }
  if (item.account_name) query.account = item.account_name
  void router.push({ path: '/organize/files', query })
}

const activeCategoryFixAction = computed(() => getCategoryFixAction(activeCategory.value))

onMounted(() => {
  void loadLatest()
})
</script>

<template>
  <div class="space-y-4">
    <!-- 顶部控制栏 -->
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4">
      <div class="space-y-0.5">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <Activity class="h-4 w-4 text-emerald-500" />
          <span>媒体库健康周报（每周一 08:07 自动扫描并通知）</span>
        </div>
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          巡检重复文件、码率、字幕、封面和命名。补齐 MediaInfo 按所选来源读取媒体信息，预演时不会写入。
        </p>
        <div class="text-xs text-[hsl(var(--muted-foreground))]">
          <template v-if="data?.latest">
            最近扫描：{{ formatTime(data.latest.scanned_at) }} · 目录 <code class="font-mono">{{ data.latest.root }}</code>
            · 视频 {{ data.latest.total_videos }} 个 / 作品 {{ data.latest.total_works }} 部
            <template v-if="data.latest.ignored_count"> · 忽略 {{ data.latest.ignored_count }} 个</template>
            <template v-if="data.latest.severe_total !== undefined">
              · <span :class="data.latest.severe_total > 0 ? 'font-medium text-rose-600 dark:text-rose-400' : 'font-medium text-emerald-600 dark:text-emerald-400'">需处理 {{ data.latest.severe_total }} 项</span>
              / 仅提示 {{ data.latest.info_total ?? 0 }} 项
            </template>
            · 耗时 {{ (data.latest.duration_ms / 1000).toFixed(1) }}s（严格只读，不删不改）
          </template>
          <template v-else>
            尚无健康扫描记录，点击右侧「立即扫描」生成首份报告。
          </template>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs transition-colors hover:bg-[hsl(var(--accent))] disabled:opacity-50"
          title="选择巡检和补齐 MediaInfo 的目录"
          :disabled="scanning || busy"
          @click="openRootPicker"
        >
          <FolderOpen class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
          <span class="shrink-0 text-[hsl(var(--muted-foreground))]">目录</span>
          <span class="max-w-[9rem] truncate font-mono font-medium text-[hsl(var(--foreground))]">{{ scanRoot }}</span>
          <ChevronDown class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
        </button>
        <Button variant="outline" size="sm" :disabled="loading" @click="loadLatest">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
        <label
          v-if="canWrite"
          class="inline-flex cursor-pointer select-none items-center gap-1.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/35 px-2.5 py-1.5 text-xs text-[hsl(var(--foreground))]"
          title="默认关闭：已完整的配套信息文件直接跳过，缺失码率的文件按字段补全；开启后用所选来源覆盖匹配文件"
        >
          <input
            v-model="overwriteMediainfo"
            type="checkbox"
            class="h-3.5 w-3.5 rounded accent-[hsl(var(--primary))]"
            :disabled="busy || scanning"
          />
          <span>强制覆盖</span>
        </label>
        <Button
          variant="outline"
          size="sm"
          :disabled="!canWrite || busy || scanning"
          title="只读预演：统计预计新建、按字段补全与覆盖数量，不落盘、不触发 Emby 探测"
          @click="handleSyncMediainfo(false, true)"
        >
          <Loader2 v-if="previewingMediainfo" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Eye v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ previewingMediainfo ? '预演中...' : '预演补齐' }}
        </Button>
        <Button
          variant="outline"
          size="sm"
          :disabled="!canWrite || busy || scanning"
          title="按所选来源补齐分辨率、码率与字幕信息，写入本地 MediaInfo 文件"
          @click="handleSyncMediainfo(false, false)"
        >
          <Loader2 v-if="syncingMediainfo" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <FileVideo v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ syncingMediainfo ? '同步中...' : '补齐 MediaInfo' }}
        </Button>
        <Button size="sm" :disabled="!canWrite || scanning || busy" @click="handleScanNow">
          <ScanSearch class="mr-1.5 h-3.5 w-3.5" :class="scanning ? 'animate-pulse' : ''" />
          {{ scanning ? '后台扫描中...' : '立即扫描' }}
        </Button>
        <Button variant="outline" size="sm" :disabled="exporting || !data?.has_report" @click="handleExportCsv">
          <Download class="mr-1.5 h-3.5 w-3.5" />
          导出 CSV
        </Button>
      </div>
    </div>

    <div v-if="canWrite" class="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border bg-[hsl(var(--card))] px-4 py-2 text-xs">
      <strong>补齐来源</strong>
      <label class="flex items-center gap-1.5"><input v-model="useSha1Cache" type="checkbox" :disabled="busy" />SHA1 缓存与本地兜底</label>
      <label class="flex items-center gap-1.5"><input v-model="useEmbySync" type="checkbox" :disabled="busy" />Emby / Jellyfin</label>
      <Button size="sm" variant="outline" class="ml-auto" :disabled="busy || cacheBusy" @click="openCacheConfig">配置媒体探针缓存与本地备用方案</Button>
    </div>

    <div v-if="job" class="space-y-2 rounded-xl border bg-[hsl(var(--card))] p-4 text-xs tabular-nums">
      <div class="flex flex-wrap items-center gap-2">
        <strong role="status" :class="{ 'text-rose-600 dark:text-rose-400': job.status === 'failed' }">
          {{ cancelling ? '正在取消' : jobLabels[job.status] }} · {{ progress }}%
        </strong>
        <span class="break-all">{{ job.root }} · {{ job.total_strm ?? 0 }} 个文件</span>
        <Button v-if="canWrite && busy" class="ml-auto" variant="outline" size="sm" :disabled="cancelling" @click="cancelJob">取消补齐</Button>
      </div>
      <div role="progressbar" aria-label="补齐进度" :aria-valuenow="progress" class="h-1.5 rounded-full bg-[hsl(var(--muted))]">
        <div class="h-full rounded-full bg-[#E5B869] transition-all" :style="{ width: progress + '%' }" />
      </div>
      <div class="flex flex-wrap gap-x-4 gap-y-1 text-[hsl(var(--muted-foreground))]">
        <span>SHA1 匹配 {{ job.sha1_matched ?? 0 }}</span><span>缓存命中 {{ job.ff_cache_hits ?? 0 }}</span>
        <span>已过滤异常 {{ job.rejected_poisoned ?? 0 }}</span><span>媒体库匹配 {{ job.emby_matched ?? 0 }}</span>
        <span v-if="job.skipped_no_sha1">缺少 SHA1 {{ job.skipped_no_sha1 }}</span>
        <span v-if="job.cache_errors" class="text-amber-700 dark:text-[#E5B869]">缓存查询失败 {{ job.cache_errors }}</span>
        <span>已写入 {{ job.written ?? 0 }}</span><span>已跳过 {{ job.skipped_existing ?? 0 }}</span>
      </div>
      <p v-if="progressUnavailable">暂时无法获取进度，5 秒后自动重试。</p>
      <p v-else-if="job.status === 'failed'">{{ job.error || job.message }}</p>
    </div>

    <BaseModal :open="cacheOpen" title="MediaInfo 补齐设置" z-class="z-[90]" :before-close="() => !cacheBusy" @close="cacheOpen = false; cacheToken = ''">
      <form v-if="cacheDraft" @submit.prevent="saveCacheConfig">
        <fieldset class="space-y-4 text-sm" :disabled="cacheBusy">
          <p class="text-xs leading-5 text-[hsl(var(--muted-foreground))]">查询缓存只提交文件的 SHA1 和大小，不发送文件名、路径或网盘凭据。未命中时可继续从媒体库补齐。</p>
          <label class="flex items-center gap-2"><input v-model="cacheDraft.enabled" type="checkbox" />启用缓存服务</label>
          <label class="block">查询方式
            <select v-model="cacheDraft.provider_mode" class="mt-1 w-full rounded-lg border bg-[hsl(var(--background))] p-2">
              <option value="auto">自动选择（优先官方）</option>
              <option value="custom_only">仅自定义服务</option>
              <option value="official_pro">仅官方签名缓存（Pro）</option>
              <option value="off">关闭查询</option>
            </select>
          </label>
          <label v-if="cacheDraft.provider_mode === 'auto'" class="flex items-center gap-2">
            <input v-model="cacheDraft.official_pro_enabled" type="checkbox" />使用官方签名缓存（Pro）
          </label>
          <template v-if="['auto', 'custom_only'].includes(cacheDraft.provider_mode)">
            <label class="block">自定义服务地址
              <input v-model.trim="cacheDraft.custom_ff_base_url" type="url" placeholder="https://…" class="mt-1 w-full rounded-lg border bg-transparent p-2" />
            </label>
            <p v-if="cacheOrigin && origin(cacheDraft.custom_ff_base_url) !== cacheOrigin" class="text-xs text-amber-700 dark:text-[#E5B869]">更换服务地址后将清除旧令牌。请保存后重新配置令牌。</p>
            <template v-else>
              <label class="block">访问令牌
                <input v-model="cacheToken" type="password" autocomplete="new-password" placeholder="留空保留原令牌" :disabled="clearToken" class="mt-1 w-full rounded-lg border bg-transparent p-2" />
              </label>
              <label class="flex items-center gap-2 text-xs"><input v-model="clearToken" type="checkbox" />清除已保存的令牌</label>
            </template>
          </template>
          <div class="grid grid-cols-2 gap-3">
            <label>每批文件数<input v-model.number="cacheDraft.batch_size" type="number" min="1" max="500" required class="mt-1 w-full rounded-lg border bg-transparent p-2" /></label>
            <label>超时（秒）<input v-model.number="cacheDraft.timeout_sec" type="number" min="1" max="60" required class="mt-1 w-full rounded-lg border bg-transparent p-2" /></label>
          </div>
          <div class="space-y-2 border-t pt-3">
            <label class="flex items-center gap-2">
              <input v-model="cacheDraft.local_head_probe_enabled" type="checkbox" />在本地读取视频头补齐 MediaInfo（64 KiB）
            </label>
            <p class="text-xs leading-5 text-[hsl(var(--muted-foreground))]">
              缓存未命中或没有配置媒体探针时，服务器会从网盘逐个读取视频开头，确认编码、宽高和时长后才写入侧车。预演也会访问网盘，但不会写文件。
              监控整理遇到待确认的文件时，还可参考片名和同名字幕的前 20 行。
            </p>
            <template v-if="cacheDraft.local_head_probe_enabled">
              <label class="flex items-center gap-2">每次最多读取
                <input v-model.number="cacheDraft.local_head_probe_max_files" type="number" min="1" max="2000" required class="w-24 rounded-lg border bg-transparent p-2" />个文件
              </label>
              <label class="flex items-center gap-2 text-xs">
                <input v-model="cacheDraft.local_head_probe_skip_high_risk" type="checkbox" />跳过 115、阿里云盘和夸克，降低账号被限流的风险
              </label>
            </template>
          </div>
          <div class="flex justify-end"><Button type="submit" :disabled="cacheBusy">保存补齐设置</Button></div>
        </fieldset>
      </form>
    </BaseModal>

    <!-- MediaInfo 同步结果与按需低频探测引导 -->
    <div
      v-if="lastMediainfoSync"
      class="space-y-2 rounded-xl border px-4 py-2.5 text-xs"
      :class="syncResultClass"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="space-y-0.5">
          <div class="flex flex-wrap items-center gap-2 font-medium">
            <span
              v-if="lastMediainfoSync.dry_run"
              class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-300"
            >
              预览 · 未写入
            </span>
            <span class="break-all">目录 {{ lastMediainfoSync.root }} · {{ lastMediainfoSync.total_strm }} 个文件</span>
            <span>{{ lastMediainfoSync.message }}</span>
          </div>
          <div
            v-if="lastMediainfoSync.ok && lastMediainfoSync.dry_run"
            class="flex flex-wrap items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            <span>预计新建：{{ lastMediainfoSync.would_create ?? 0 }}</span>
            <span>预计按字段补全：{{ lastMediainfoSync.would_merge ?? 0 }}</span>
            <span>预计覆盖：{{ lastMediainfoSync.would_overwrite ?? 0 }}</span>
            <span>跳过已完整配套：{{ lastMediainfoSync.skipped_existing }}</span>
            <span>缺失字段待补全：{{ lastMediainfoSync.incomplete_existing ?? 0 }}</span>
          </div>
          <div
            v-if="useEmbySync && lastMediainfoSync.ok && (lastMediainfoSync.unprobed_in_emby > 0 || (lastMediainfoSync.incomplete_existing ?? 0) > 0)"
            class="text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            有 {{ lastMediainfoSync.unprobed_in_emby }} 项尚未在 Emby 中提取码率/媒体流信息；可点击右侧按 1.5s 间隔让 Emby 低频探测缺失项并自动按字段补全（每次最多 15 项，避免触发网盘限流）。
          </div>
        </div>
        <div class="flex shrink-0 items-center gap-2">
          <Button
            v-if="canWrite && lastMediainfoSync.ok && lastMediainfoSync.dry_run && ((lastMediainfoSync.would_create ?? 0) + (lastMediainfoSync.would_merge ?? 0) + (lastMediainfoSync.would_overwrite ?? 0)) > 0"
            size="sm"
            class="h-7 text-xs"
            :disabled="busy"
            @click="handleSyncMediainfo(false, false)"
          >
            <Loader2 v-if="syncingMediainfo" class="mr-1.5 h-3 w-3 animate-spin" />
            <FileVideo v-else class="mr-1.5 h-3 w-3" />
            确认执行写入
          </Button>
          <Button
            v-if="canWrite && useEmbySync && lastMediainfoSync.ok && (lastMediainfoSync.unprobed_in_emby > 0 || (lastMediainfoSync.incomplete_existing ?? 0) > 0)"
            size="sm"
            variant="outline"
            class="h-7 text-xs"
            :disabled="busy"
            @click="handleSyncMediainfo(true, false)"
          >
            <Loader2 v-if="probingMediainfo" class="mr-1.5 h-3 w-3 animate-spin" />
            <Sparkles v-else class="mr-1.5 h-3 w-3" />
            {{ probingMediainfo ? '低频探测中...' : '让 Emby 低频探测缺失项（限 15 项）' }}
          </Button>
        </div>
      </div>

      <div
        v-if="lastMediainfoSync.ok && lastMediainfoSync.planned_samples && lastMediainfoSync.planned_samples.length > 0"
        class="rounded-lg border border-[hsl(var(--border))]/70 bg-[hsl(var(--card))]/70 p-2.5"
      >
        <div class="mb-1.5 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
          {{ lastMediainfoSync.dry_run ? '预演拟变更样例' : '本次变更样例' }}（最多展示前 {{ lastMediainfoSync.planned_samples.length }} 条）
        </div>
        <div class="max-h-40 space-y-1 overflow-y-auto font-mono text-[11px]">
          <div
            v-for="(item, idx) in lastMediainfoSync.planned_samples"
            :key="`${item.path}-${idx}`"
            class="flex flex-wrap items-center gap-2"
          >
            <span
              class="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-sans font-medium"
              :class="
                item.action === 'overwrite'
                  ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                  : item.action === 'merge'
                    ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                    : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
              "
            >
              {{ formatPlannedAction(item.action) }}
            </span>
            <span class="min-w-0 flex-1 truncate text-[hsl(var(--foreground))]">{{ item.path }}</span>
            <span v-if="item.filled_fields?.length" class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">
              补全: {{ item.filled_fields.join(', ') }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <div v-if="loading && !data" class="grid grid-cols-2 gap-3 lg:grid-cols-5">
      <Skeleton v-for="i in 5" :key="i" class="h-24 rounded-xl" />
    </div>

    <template v-else-if="data?.latest">
      <!-- 七类汇总卡（含质量未知与字幕未知分桶） -->
      <div class="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-7">
        <button
          v-for="cat in CATEGORY_META"
          :key="cat.key"
          type="button"
          class="rounded-xl border p-3.5 text-left transition-all"
          :class="
            activeCategory === cat.key
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/8 shadow-xs'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted))]/35'
          "
          @click="activeCategory = cat.key"
        >
          <div class="text-xs font-medium text-[hsl(var(--muted-foreground))]">{{ cat.label }}</div>
          <div
            class="mt-1 text-2xl font-bold tabular-nums"
            :class="(data.latest.counts[cat.key] || 0) > 0 ? cat.tone : 'text-emerald-600 dark:text-emerald-400'"
          >
            {{ data.latest.counts[cat.key] || 0 }}
          </div>
          <div class="mt-1 text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ cat.desc }}</div>
        </button>
      </div>

      <!-- 明细表 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
          <span class="font-semibold">
            {{ CATEGORY_META.find((c) => c.key === activeCategory)?.label }} 明细样本（展示前 {{ currentSamples.length }} 条，完整明细可导出 CSV）
          </span>
          <Button
            v-if="activeCategoryFixAction && currentSamples.length > 0"
            size="sm"
            variant="outline"
            class="h-7 rounded-full px-2.5 text-[11px]"
            @click="activeCategoryFixAction.go()"
          >
            {{ activeCategoryFixAction.label }}
          </Button>
        </div>

        <div v-if="!currentSamples.length" class="flex items-center justify-center gap-1.5 py-8 text-xs text-emerald-600 dark:text-emerald-400">
          <CheckCircle2 class="h-4 w-4" />
          当前类别健康良好，无异常项
        </div>
        <div v-else class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
          <table class="w-full min-w-[640px] text-left text-xs">
            <thead class="bg-[hsl(var(--muted))]/50 text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">路径</th>
                <th class="px-3 py-2 whitespace-nowrap">账号</th>
                <th class="px-3 py-2 whitespace-nowrap">大小</th>
                <th class="px-3 py-2">判据说明</th>
                <th class="px-3 py-2 text-right whitespace-nowrap">快捷修复</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(item, idx) in currentSamples" :key="`${item.path}-${idx}`" class="border-t border-[hsl(var(--border))]">
                <td class="max-w-[440px] truncate px-3 py-2 font-mono" :title="item.path">{{ item.path }}</td>
                <td class="px-3 py-2 whitespace-nowrap text-[hsl(var(--muted-foreground))]">{{ item.account_name || '—' }}</td>
                <td class="px-3 py-2 whitespace-nowrap font-mono">{{ item.size != null ? formatBytes(item.size) : '—' }}</td>
                <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">
                  <span
                    v-if="item.severity === 'severe'"
                    class="mr-1.5 inline-block rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-300"
                  >需处理</span>
                  <span
                    v-else-if="item.severity === 'info'"
                    class="mr-1.5 inline-block rounded bg-slate-500/15 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300"
                  >仅提示</span>
                  {{ item.detail || item.reason || '—' }}
                  <span v-if="item.estimated" class="ml-1 rounded bg-amber-500/15 px-1 py-0.5 text-[10px] text-amber-600 dark:text-amber-300">粗判</span>
                </td>
                <td class="px-3 py-2 text-right whitespace-nowrap">
                  <button
                    type="button"
                    class="inline-flex items-center gap-0.5 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                    @click="goFixSampleRow(item)"
                  >
                    {{ activeCategory === 'no_poster' ? '去刮削' : activeCategory === 'duplicate' ? '去去重' : '打开目录' }}
                    <ArrowUpRight class="h-3 w-3" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 最近 8 周趋势 -->
      <div v-if="data.trend.length" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3">
        <div class="flex items-center gap-2 text-xs font-semibold">
          <TrendingUp class="h-4 w-4 text-sky-500" />
          <span>最近 {{ data.trend.length }} 次扫描趋势（来自运行日志）</span>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-left text-xs">
            <thead class="bg-[hsl(var(--muted))]/50 text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">扫描时间</th>
                <th class="px-3 py-2">触发</th>
                <th class="px-3 py-2">视频 / 作品</th>
                <th class="px-3 py-2">重复</th>
                <th class="px-3 py-2">低码率</th>
                <th class="px-3 py-2">无字幕</th>
                <th class="px-3 py-2">字幕未知</th>
                <th class="px-3 py-2">无封面</th>
                <th class="px-3 py-2">命名不规范</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="pt in data.trend" :key="pt.log_id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-1.5">{{ formatTime(pt.scanned_at) }}</td>
                <td class="px-3 py-1.5 text-[hsl(var(--muted-foreground))]">{{ pt.action === 'weekly' ? '每周自动' : '手动' }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.total_videos }} / {{ pt.total_works }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.duplicate }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.low_bitrate }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.no_subtitle }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.unknown_subtitle ?? 0 }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.no_poster }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.bad_naming }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- 扫描目录选择弹窗（z-[90] 嵌套在官方内建扩展弹窗之上，手机端免键盘点选） -->
    <BaseModal
      :open="rootPickerOpen"
      title="选择巡检扫描目录"
      subtitle="仅读取本地索引与 STRM 侧车，不联网请求网盘（0 风控）；巡检与补齐 MediaInfo 均限定在所选范围内。"
      size="sm"
      z-class="z-[90]"
      content-class="!max-h-[85dvh]"
      body-class="space-y-4 px-4 py-3"
      @close="rootPickerOpen = false"
    >
      <section v-for="group in rootGroups" :key="group.title" class="space-y-1.5">
        <h4 v-if="group.items[0]?.kind !== 'all'" class="px-1 text-xs font-medium text-muted-foreground">
          {{ group.title }}
        </h4>
        <button
          v-for="item in group.items"
          :key="item.path"
          type="button"
          :aria-pressed="scanRoot === item.path"
          class="flex min-h-11 w-full items-center gap-2 rounded-xl border px-3 py-2 text-left text-sm transition-colors"
          :class="scanRoot === item.path
            ? 'border-primary bg-primary/10 font-medium text-primary'
            : 'border-border bg-card text-foreground hover:bg-accent'"
          @click="selectScanRoot(item.path)"
        >
          <FolderOpen class="h-4 w-4 shrink-0 opacity-75" />
          <span class="flex min-w-0 flex-1 flex-wrap items-center justify-between gap-x-2 gap-y-1">
            <span class="break-all">{{ item.label }}</span>
            <span v-if="item.badge" class="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
              {{ item.badge }}
            </span>
          </span>
          <Check v-if="scanRoot === item.path" class="h-4 w-4 shrink-0" />
        </button>
      </section>
      <template #footer>
        <div class="flex w-full items-center gap-2">
          <input
            v-model="customRootDraft"
            type="text"
            placeholder="或输入自定义子目录，如 /Emby/电影"
            aria-label="自定义子目录"
            class="h-11 min-w-0 flex-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-base text-[hsl(var(--foreground))] outline-none focus:border-[hsl(var(--primary))] sm:text-sm"
            @keyup.enter="applyCustomRoot"
          />
          <Button size="sm" class="h-11" @click="applyCustomRoot">确定</Button>
        </div>
      </template>
    </BaseModal>
  </div>
</template>
