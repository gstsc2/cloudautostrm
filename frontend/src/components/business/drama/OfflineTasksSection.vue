<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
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
import {
  createOfflineTask,
  deleteOfflineTask,
  fetchOfflineTasks,
  pollOfflineTasksNow,
  submitOfflineTaskNow,
  type OfflineCapableAccount,
  type OfflineTaskItem,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'

const emit = defineEmits<{
  (e: 'updated', summary: { total: number; active: number }): void
}>()

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const polling = ref(false)
const creating = ref(false)
const submittingId = ref<number | null>(null)
const items = ref<OfflineTaskItem[]>([])
const accounts = ref<OfflineCapableAccount[]>([])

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
    const res = await fetchOfflineTasks()
    items.value = res.items || []
    accounts.value = res.accounts || []
    const active = items.value.filter((it) => {
      const st = String(it.offline_state?.status || 'pending').toLowerCase()
      return st === 'pending' || st === 'downloading' || st === 'running' || st === 'submitted'
    }).length
    emit('updated', { total: items.value.length, active })
    if (!form.account_name && accounts.value.length > 0) {
      form.account_name = accounts.value[0].name
    }
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '加载磁力离线任务失败'))
  } finally {
    loading.value = false
  }
}

async function handleCreate() {
  if (!form.taskname.trim()) {
    toast.error('请输入离线任务名称')
    return
  }
  if (!isValidOfflineUrl(form.shareurl)) {
    toast.error(
      supportsDirectLinks.value
        ? `请输入合法的离线下载链接（支持：${allowedSchemes.value.join(' / ')}）`
        : '请输入合法的 magnet:? 磁力链接',
    )
    return
  }
  creating.value = true
  try {
    const res = await createOfflineTask({
      taskname: form.taskname.trim(),
      shareurl: form.shareurl.trim(),
      savepath: form.savepath.trim() || '/离线下载',
      account_name: form.account_name || null,
      auto_submit: form.auto_submit,
    })
    if (res.submit_result && res.submit_result.ok === false) {
      toast.info('已创建离线任务，但网盘提交失败（可稍后重试）', {
        description: res.submit_result.error,
      })
    } else {
      toast.success(form.auto_submit ? '已创建并提交至网盘离线队列' : '已创建离线任务')
    }
    form.taskname = ''
    form.shareurl = ''
    await loadList()
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '创建磁力离线任务失败'))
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
          <label class="mb-1 block text-xs font-medium">任务名称</label>
          <Input v-model="form.taskname" placeholder="例如：沙丘2 2160p REMUX" />
        </div>
        <div class="md:col-span-2">
          <label class="mb-1 block text-xs font-medium">
            {{ supportsDirectLinks ? '离线链接（magnet:? / http(s):// / ed2k:// / ftp://）' : '磁力链接（magnet:?）' }}
          </label>
          <Input
            v-model="form.shareurl"
            :placeholder="supportsDirectLinks ? 'magnet:?xt=urn:btih:... 或 https://... / ed2k://...' : 'magnet:?xt=urn:btih:...'"
          />
        </div>
        <div>
          <label class="mb-1 block text-xs font-medium">离线保存目录</label>
          <div class="flex items-center gap-1.5">
            <Input v-model="form.savepath" placeholder="/离线下载" class="min-w-0 flex-1" />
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
      @select="(p: string) => { form.savepath = p }"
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
        「整理 → 监控与整理目录」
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
