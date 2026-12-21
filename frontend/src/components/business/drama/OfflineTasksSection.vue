<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  Magnet,
  Plus,
  RefreshCw,
  Send,
  Trash2,
  CheckCircle2,
  AlertTriangle,
  Loader2,
  FolderOpen,
  HardDrive,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { fetchDriveAccounts } from '@/api/extensions'
import { fetchMonitorSources, fetchOrganizeTasks } from '@/api/monitorOrganize'
import {
  createOfflineTask,
  deleteOfflineTask,
  fetchOfflineTasks,
  pollOfflineTasksNow,
  submitOfflineTaskNow,
  type OfflineCapableAccount,
  type OfflineTaskItem,
} from '@/api/opsCenter'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'
import type { DriveAccountItem } from '@/types/extensions'

const emit = defineEmits<{
  (e: 'updated', summary: { total: number; active: number }): void
}>()

const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const polling = ref(false)
const creating = ref(false)
const submittingId = ref<number | null>(null)
const items = ref<OfflineTaskItem[]>([])
const accounts = ref<OfflineCapableAccount[]>([])
const driveAccounts = ref<DriveAccountItem[]>([])
const monitoredDirs = ref<Array<{ accountName: string; path: string; taskName: string }>>([])
const savepathTouched = ref(false)

const form = reactive({
  taskname: '',
  shareurl: '',
  savepath: '/离线下载',
  account_name: '',
  auto_submit: true,
})

const dirPicker = reactive<{ open: boolean; accountId: number | null; accountName: string }>({
  open: false,
  accountId: null,
  accountName: '',
})

function openSavepathPicker() {
  const target = selectedAccount.value
  if (!target) {
    toast.error('请先启用并登录 115 网盘账号后再选择云盘目录', {
      description: '当前未检测到已启用的 115 网盘账号，请先前往「网盘 → 网盘账号」启用并登录',
    })
    return
  }
  dirPicker.accountId = target.id
  dirPicker.accountName = target.name
  dirPicker.open = true
}

const selectedAccount = computed(() => {
  if (form.account_name) {
    return accounts.value.find((a) => a.name === form.account_name) || null
  }
  return accounts.value[0] || null
})

function normalizeCloudPath(p: string): string {
  const clean = String(p || '').trim().replace(/\\/g, '/').replace(/\/+$/, '')
  return clean || '/'
}

function isPathCoveredBy(targetPath: string, monitoredPath: string): boolean {
  const target = normalizeCloudPath(targetPath)
  const mon = normalizeCloudPath(monitoredPath)
  if (mon === '/') return true
  return target === mon || target.startsWith(`${mon}/`)
}

const matchingAccountMonitoredDirs = computed(() => {
  const accName = String(selectedAccount.value?.name || form.account_name || '').trim()
  return monitoredDirs.value.filter((d) => !accName || !d.accountName || d.accountName === accName)
})

const savepathCoveredByMonitor = computed(() => {
  const cur = normalizeCloudPath(form.savepath)
  if (!cur) return true
  return matchingAccountMonitoredDirs.value.some((d) => isPathCoveredBy(cur, d.path))
})

const recommendedMonitorDir = computed(() => matchingAccountMonitoredDirs.value[0] || null)

function applyAccountDefaultTransferDir(accName: string) {
  if (savepathTouched.value) return
  const matched = driveAccounts.value.find((a) => a.name === accName)
  const defDir = String(matched?.config?.default_transfer_dir || '').trim()
  if (defDir) {
    form.savepath = defDir
  }
}

watch(
  () => form.account_name,
  (nextName) => {
    if (nextName) applyAccountDefaultTransferDir(nextName)
  },
)

function switchToRecommendedMonitorDir() {
  if (!recommendedMonitorDir.value) return
  form.savepath = recommendedMonitorDir.value.path
  savepathTouched.value = true
  toast.success(`已切换离线保存目录至已监控目录：${recommendedMonitorDir.value.path}`)
}

function extractAutoTaskName(url: string, idx: number): string {
  const clean = url.trim()
  const low = clean.toLowerCase()
  if (low.startsWith('magnet:?')) {
    try {
      const qs = clean.slice(clean.indexOf('?') + 1)
      const params = new URLSearchParams(qs)
      const dn = params.get('dn')?.trim()
      if (dn) return dn.slice(0, 120)
      const xt = params.get('xt') || ''
      const m = xt.match(/btih:([A-Za-z0-9]+)/i)
      if (m?.[1]) return `磁力任务-${m[1].slice(0, 8)}`
    } catch {
      // ignore
    }
  }
  if (low.startsWith('ed2k://')) {
    const parts = clean.split('|')
    if (parts.length >= 3 && parts[2]) {
      try {
        return decodeURIComponent(parts[2]).slice(0, 120)
      } catch {
        return parts[2].slice(0, 120)
      }
    }
  }
  try {
    const parsed = new URL(clean)
    const seg = decodeURIComponent(parsed.pathname.split('/').filter(Boolean).pop() || '')
    if (seg) return seg.slice(0, 120)
  } catch {
    // ignore
  }
  return `离线下载-${idx + 1}`
}

const allowedSchemes = computed<string[]>(() => {
  const acc = selectedAccount.value
  if (acc?.supported_schemes && acc.supported_schemes.length > 0) {
    return acc.supported_schemes.map((s) => s.toLowerCase())
  }
  if (acc && String(acc.drive_type || '').toLowerCase() === '115') {
    return ['magnet', 'http', 'https', 'ed2k', 'ftp']
  }
  return ['magnet']
})

const supportsDirectLinks = computed(() =>
  allowedSchemes.value.some((s) => s === 'http' || s === 'https' || s === 'ed2k' || s === 'ftp'),
)

function isValidOfflineUrl(raw: string): boolean {
  const u = raw.trim()
  if (!u || /\s/.test(u)) return false
  const low = u.toLowerCase()
  if (low.startsWith('magnet:?')) return allowedSchemes.value.includes('magnet') && u.length > 8
  if (low.startsWith('ed2k://')) return allowedSchemes.value.includes('ed2k') && u.length > 8
  if (low.startsWith('http://') || low.startsWith('https://') || low.startsWith('ftp://')) {
    try {
      const parsed = new URL(u)
      const scheme = parsed.protocol.replace(':', '').toLowerCase()
      return allowedSchemes.value.includes(scheme) && Boolean(parsed.hostname)
    } catch {
      return false
    }
  }
  return false
}

async function loadList() {
  loading.value = true
  try {
    const [res, driveList, orgTasks, orgSources] = await Promise.all([
      fetchOfflineTasks(),
      fetchDriveAccounts().catch(() => [] as DriveAccountItem[]),
      fetchOrganizeTasks().catch(() => []),
      fetchMonitorSources().catch(() => []),
    ])
    items.value = res.items || []
    accounts.value = res.accounts || []
    driveAccounts.value = driveList || []
    const srcById = new Map((orgSources || []).map((s: any) => [Number(s.id), s]))
    const dirs: Array<{ accountName: string; path: string; taskName: string }> = []
    for (const t of (orgTasks || []) as any[]) {
      if (!t?.enabled) continue
      const src = srcById.get(Number(t.source_id))
      if (!src) continue
      if (String(src.source_type || '').toLowerCase() === 'local') continue
      const sp = String(src.dir_path || '').trim()
      const an = String(src.account_name || '').trim()
      if (sp) dirs.push({ accountName: an, path: sp, taskName: String(t.name || `监控任务 #${t.id}`) })
    }
    monitoredDirs.value = dirs

    const active = items.value.filter((it) => {
      const st = String(it.offline_state?.status || 'pending').toLowerCase()
      return st === 'pending' || st === 'downloading' || st === 'running' || st === 'submitted'
    }).length
    emit('updated', { total: items.value.length, active })
    if (!form.account_name && accounts.value.length > 0) {
      form.account_name = accounts.value[0].name
    }
    if (form.account_name) {
      applyAccountDefaultTransferDir(form.account_name)
    }
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '加载磁力离线任务失败'))
  } finally {
    loading.value = false
  }
}

const parsedLinks = computed(() =>
  form.shareurl
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean),
)

async function handleCreate() {
  const links = parsedLinks.value
  if (!links.length) {
    toast.error(
      supportsDirectLinks.value
        ? `请至少输入一条离线下载链接（支持：${allowedSchemes.value.join(' / ')}）`
        : '请至少输入一条 magnet:? 磁力链接',
    )
    return
  }
  const invalid = links.find((u) => !isValidOfflineUrl(u))
  if (invalid) {
    toast.error(
      supportsDirectLinks.value
        ? `存在非法离线链接（支持：${allowedSchemes.value.join(' / ')}）：${invalid.slice(0, 48)}`
        : `存在非法磁力链接（需以 magnet:? 开头）：${invalid.slice(0, 48)}`,
    )
    return
  }
  creating.value = true
  let okCount = 0
  let failCount = 0
  let lastSubmitErr = ''
  try {
    const manualName = form.taskname.trim()
    for (let i = 0; i < links.length; i += 1) {
      const url = links[i]
      const taskname = manualName
        ? (links.length > 1 ? `${manualName} (${i + 1})` : manualName)
        : extractAutoTaskName(url, i)
      try {
        const res = await createOfflineTask({
          taskname,
          shareurl: url,
          savepath: form.savepath.trim() || '/离线下载',
          account_name: form.account_name || null,
          auto_submit: form.auto_submit,
        })
        okCount += 1
        if (res.submit_result && res.submit_result.ok === false) {
          lastSubmitErr = String(res.submit_result.error || '')
        }
      } catch (e: any) {
        failCount += 1
        lastSubmitErr = extractErrorMessage(e, '提交失败')
      }
    }
    if (okCount > 0 && failCount === 0) {
      if (lastSubmitErr) {
        toast.info(`已创建 ${okCount} 条离线任务，部分网盘提交异常（可稍后重试）`, { description: lastSubmitErr })
      } else {
        toast.success(
          links.length > 1
            ? `已批量${form.auto_submit ? '创建并提交' : '创建'} ${okCount} 条离线任务`
            : form.auto_submit ? '已创建并提交至网盘离线队列' : '已创建离线任务',
        )
      }
      form.taskname = ''
      form.shareurl = ''
    } else if (okCount > 0) {
      toast.info(`批量提交完成：成功 ${okCount} 条，失败 ${failCount} 条`, { description: lastSubmitErr })
    } else {
      toast.error(lastSubmitErr || '创建离线任务失败')
    }
    await loadList()
  } finally {
    creating.value = false
  }
}

async function handleSubmit(item: OfflineTaskItem) {
  submittingId.value = item.id
  try {
    const res = await submitOfflineTaskNow(item.id)
    if (res.ok) {
      toast.success(`已提交离线任务「${item.taskname}」`)
    } else {
      toast.error(res.error || '提交离线任务失败')
    }
    await loadList()
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '提交离线任务失败'))
  } finally {
    submittingId.value = null
  }
}

async function handlePollAll() {
  polling.value = true
  try {
    const res = await pollOfflineTasksNow()
    toast.success('离线进度轮询完成', {
      description: `检查 ${res.checked} 项 · 完成 ${res.completed} 项 · 唤醒整理 ${res.organize_woken} 项`,
    })
    await loadList()
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '轮询进度失败'))
  } finally {
    polling.value = false
  }
}

async function handleDelete(item: OfflineTaskItem) {
  const ok = await confirmDialog({
    title: `确认删除离线任务「${item.taskname}」？`,
    description: '仅删除本站离线任务记录，不会删除已下载到网盘的视频文件。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    await deleteOfflineTask(item.id)
    toast.success(`已删除离线任务「${item.taskname}」`)
    await loadList()
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

function statusMeta(st?: string) {
  const s = String(st || 'pending').toLowerCase()
  if (s === 'completed') return { label: '已完成', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
  if (s === 'downloading' || s === 'running' || s === 'submitted') return { label: '离线下载中', cls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
  if (s === 'failed') return { label: '失败', cls: 'bg-rose-500/15 text-rose-700 dark:text-rose-300' }
  return { label: '待提交', cls: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
}

onMounted(() => {
  loadList()
})
</script>

<template>
  <div class="space-y-5">
    <!-- 创建离线磁力任务表单 -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-xs space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <Magnet class="h-4.5 w-4.5 text-amber-500" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">新建 115 离线下载任务</h3>
            <Badge variant="outline" class="text-[11px]">支持磁力与 HTTP(S)/ed2k/FTP 直链 · 每 5 分钟自动轮询</Badge>
          </div>
          <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
            提交至 115 云端离线后每 5 分钟自动查询进度；下载完成将先按规则清理广告小文件（若开启），若保存目录已配置监控整理任务，则自动唤醒即时扫描、识别改名入库并联动 STRM 刷库。
          </p>
        </div>
        <Button size="sm" variant="outline" :disabled="polling || loading" @click="handlePollAll">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="polling ? 'animate-spin' : ''" />
          {{ polling ? '轮询中...' : '立即轮询全部进度' }}
        </Button>
      </div>

      <div
        v-if="!loading && !accounts.length"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/8 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
      >
        <div class="flex items-center gap-2">
          <AlertTriangle class="h-4 w-4 shrink-0" />
          <span>当前没有已启用且支持磁力离线的网盘账号（请在「网盘账号」中添加并启用 115 网盘账号）。</span>
        </div>
        <RouterLink
          to="/drives"
          class="inline-flex shrink-0 items-center rounded-lg border border-amber-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 py-1 text-[11px] font-medium text-amber-800 transition hover:bg-amber-500/15 dark:text-amber-200"
        >
          前往启用 115 →
        </RouterLink>
      </div>

      <div class="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-4">
        <div>
          <label class="mb-1 block text-xs font-medium">任务名称（可选，留空自动提取）</label>
          <Input v-model="form.taskname" placeholder="留空自动从磁力 dn= 或链接提取" />
        </div>
        <div class="md:col-span-2">
          <label class="mb-1 block text-xs font-medium">
            {{ supportsDirectLinks ? '离线链接（支持多行批量：magnet:? / http(s):// / ed2k:// / ftp://）' : '磁力链接（支持多行批量，每行一条 magnet:?）' }}
          </label>
          <textarea
            v-model="form.shareurl"
            rows="2"
            :placeholder="supportsDirectLinks ? '每行粘贴一条链接，支持批量提交\nmagnet:?xt=urn:btih:... 或 https://... / ed2k://...' : '每行粘贴一条磁力链接，支持批量提交\nmagnet:?xt=urn:btih:...'"
            class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
          />
        </div>
        <div>
          <label class="mb-1 block text-xs font-medium">离线保存目录</label>
          <div class="flex items-center gap-1.5">
            <Input
              v-model="form.savepath"
              placeholder="/离线下载"
              class="min-w-0 flex-1"
              @input="savepathTouched = true"
            />
            <Button
              type="button"
              variant="outline"
              size="sm"
              class="h-9 shrink-0 px-2.5 text-xs"
              title="打开云盘目录选择器"
              @click="openSavepathPicker"
            >
              <FolderOpen class="mr-1 h-3.5 w-3.5" />
              选择
            </Button>
          </div>
        </div>
      </div>

      <!-- 目录未被监控整理覆盖时的提醒 + 一键切换 -->
      <div
        v-if="!loading && accounts.length > 0 && !savepathCoveredByMonitor"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2 text-xs text-amber-800 dark:text-amber-200"
      >
        <div class="flex items-center gap-2 min-w-0">
          <AlertTriangle class="h-4 w-4 shrink-0" />
          <span>
            当前离线目录 <code class="rounded bg-black/10 px-1 font-mono">{{ form.savepath || '/离线下载' }}</code>
            尚未被已启用的监控整理任务覆盖，下载完成后不会自动识别刮削入库。
          </span>
        </div>
        <div class="flex shrink-0 items-center gap-2">
          <Button
            v-if="recommendedMonitorDir"
            type="button"
            size="sm"
            variant="outline"
            class="h-7 border-amber-500/50 bg-[hsl(var(--background)/0.85)] px-2.5 text-[11px] font-medium text-amber-900 dark:text-amber-100"
            @click="switchToRecommendedMonitorDir"
          >
            一键切换到已监控目录（{{ recommendedMonitorDir.path }}）
          </Button>
          <RouterLink
            v-else
            to="/organize/directories"
            class="inline-flex items-center rounded-lg border border-amber-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 py-1 text-[11px] font-medium hover:bg-amber-500/15"
          >
            去配置监控目录 →
          </RouterLink>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-3 text-xs">
          <label class="flex items-center gap-2">
            <span class="text-[hsl(var(--muted-foreground))]">目标离线账号</span>
            <select
              v-model="form.account_name"
              class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs"
            >
              <option value="">按优先级自动选择</option>
              <option v-for="acc in accounts" :key="acc.id" :value="acc.name">
                {{ acc.name }}（{{ acc.drive_type }} · P{{ acc.priority }}）
              </option>
            </select>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="form.auto_submit" type="checkbox" class="rounded" />
            <span>创建后立即提交至网盘</span>
          </label>
        </div>

        <Button size="sm" :disabled="!canWrite || creating" @click="handleCreate">
          <Loader2 v-if="creating" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Plus v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ creating ? '提交中...' : '添加离线任务' }}
        </Button>
      </div>
    </div>

    <!-- 离线任务列表 -->
    <Cloud115DirPickerDialog
      :open="dirPicker.open"
      :account-id="dirPicker.accountId"
      :account-name="dirPicker.accountName"
      :initial-path="form.savepath || '/'"
      title="选择离线保存目录"
      @update:open="(v: boolean) => { dirPicker.open = v }"
      @select="(p: string) => { form.savepath = p; savepathTouched = true }"
    />
    <div v-if="loading && !items.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">
      加载磁力离线任务中...
    </div>

    <div
      v-else-if="!items.length"
      class="rounded-2xl border border-dashed border-[hsl(var(--border))] px-4 py-12 text-center text-xs leading-relaxed text-[hsl(var(--muted-foreground))]"
    >
      暂无离线下载任务；在上方粘贴 <code class="font-mono">magnet:?</code> 或 115 支持的 <code class="font-mono">http(s)://</code> / <code class="font-mono">ed2k://</code> / <code class="font-mono">ftp://</code> 链接即可提交。若需下载完成后自动整理入库，请先在
      <RouterLink
        to="/organize/directories"
        class="mx-0.5 font-medium text-[hsl(var(--foreground))] underline decoration-[hsl(var(--border))] underline-offset-4 transition hover:text-[hsl(var(--primary))]"
      >
        「整理 → 监控整理」
      </RouterLink>
      为同账号对应保存目录配置监控整理任务（支持普通网盘源或离线目录源，下载完成后自动唤醒即时扫描，不依赖 115 生活事件）。
    </div>

    <div v-else class="grid grid-cols-1 gap-3 lg:grid-cols-2">
      <div
        v-for="item in items"
        :key="item.id"
        class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-2.5"
      >
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ item.taskname }}</span>
              <span
                class="rounded-full px-2 py-0.5 text-[10.5px] font-semibold"
                :class="statusMeta(item.offline_state.status).cls"
              >
                {{ statusMeta(item.offline_state.status).label }}
                <template v-if="item.offline_state.status === 'downloading'">
                  {{ item.offline_state.percent }}%
                </template>
              </span>
              <span
                v-if="item.offline_state.linked_organize_triggered"
                class="inline-flex items-center gap-1 rounded-full bg-emerald-500/12 px-2 py-0.5 text-[10.5px] font-medium text-emerald-700 dark:text-emerald-300"
              >
                <CheckCircle2 class="h-3 w-3" />
                已唤醒监控整理
              </span>
            </div>
            <div class="mt-1 flex flex-wrap items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
              <span class="inline-flex items-center gap-1">
                <HardDrive class="h-3 w-3" />
                {{ item.account_name || '自动选择' }}
              </span>
              <span class="inline-flex items-center gap-1 font-mono">
                <FolderOpen class="h-3 w-3" />
                {{ item.savepath }}
              </span>
              <span v-if="item.offline_state.info_hash" class="font-mono opacity-75">
                {{ item.offline_state.info_hash.slice(0, 12) }}
              </span>
            </div>
          </div>

          <div class="flex items-center gap-1 shrink-0">
            <Button
              v-if="canWrite && item.offline_state.status !== 'completed'"
              size="sm"
              variant="outline"
              :disabled="submittingId === item.id"
              title="提交 / 重试离线"
              @click="handleSubmit(item)"
            >
              <Loader2 v-if="submittingId === item.id" class="h-3.5 w-3.5 animate-spin" />
              <Send v-else class="h-3.5 w-3.5" />
            </Button>
            <Button
              v-if="canWrite"
              size="sm"
              variant="ghost"
              class="text-[hsl(var(--destructive))]"
              title="删除任务"
              @click="handleDelete(item)"
            >
              <Trash2 class="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>

        <!-- 进度条 -->
        <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
          <div
            class="h-full rounded-full transition-all"
            :class="item.offline_state.status === 'completed' ? 'bg-emerald-500' : item.offline_state.status === 'failed' ? 'bg-rose-500' : 'bg-sky-500'"
            :style="{ width: `${Math.max(0, Math.min(100, Number(item.offline_state.percent || 0)))}%` }"
          />
        </div>

        <div
          v-if="item.offline_state.error"
          class="rounded-lg bg-rose-500/8 px-2.5 py-1.5 text-[11px] text-rose-600 dark:text-rose-300"
        >
          {{ item.offline_state.error }}
        </div>
      </div>
    </div>
  </div>
</template>
