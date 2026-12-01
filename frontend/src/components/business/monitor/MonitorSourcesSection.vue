<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { BookmarkPlus, Loader2, Pencil, Plus, Radar, RefreshCw, Search, Trash2, TriangleAlert } from 'lucide-vue-next'

import { createItemTemplate } from '@/api/opsCenter'

import {
  createMonitorSource,
  deleteMonitorSource,
  fetchMonitorSources,
  scanMonitorSource,
  updateMonitorSource,
} from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useConfirm } from '@/composables/useConfirm'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime, pollText } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type {
  MonitorSourceItem,
  MonitorSourcePayload,
  MonitorSourceType,
  ScanPreviewResult,
} from '@/types/monitorOrganize'

import ConfirmDialog from './ConfirmDialog.vue'
import MonitorModal from './MonitorModal.vue'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()
const confirm = useConfirm()

const SOURCE_TYPE_OPTIONS: { value: MonitorSourceType; label: string }[] = [
  { value: 'account', label: '网盘账号' },
  { value: 'offline', label: '离线磁力目录' },
  { value: 'local', label: '本地目录' },
]

const OFFLINE_DEFAULT_EXCLUDES = '.td,.!qb,.!ut,.part,.downloading,.tmp,.bt.td,.xltd,.aria2,.cfg,.torrent,.bc!,.___'

const sources = ref<MonitorSourceItem[]>([])
const sourcesLoading = ref(false)
const sourceKeyword = ref('')

const sourceDialog = reactive({
  visible: false,
  submitting: false,
  isEdit: false,
  id: 0,
  form: {
    name: '',
    source_type: 'account' as MonitorSourceType,
    account_name: '',
    dir_path: '',
    recursive: true,
    poll_seconds: 600,
    settle_scans: 0,
    video_exts: '',
    exclude_keywords: '',
    enabled: true,
  },
})

/** 本地目录：不需要网盘账号，路径是容器内绝对路径 */
const isLocalSource = computed(() => sourceDialog.form.source_type === 'local')
const isOfflineSource = computed(() => sourceDialog.form.source_type === 'offline')

function selectSourceType(nextType: MonitorSourceType) {
  sourceDialog.form.source_type = nextType
  if (nextType === 'offline') {
    if (!sourceDialog.form.poll_seconds || sourceDialog.form.poll_seconds === 600) {
      sourceDialog.form.poll_seconds = 300
    }
    if (!sourceDialog.form.settle_scans || sourceDialog.form.settle_scans <= 0) {
      sourceDialog.form.settle_scans = 2
    }
    if (!sourceDialog.form.exclude_keywords.trim()) {
      sourceDialog.form.exclude_keywords = OFFLINE_DEFAULT_EXCLUDES
    }
  }
}

const scanDialog = reactive({
  visible: false,
  loading: false,
  sourceName: '',
  tab: 'new' as 'new' | 'changed',
  result: null as ScanPreviewResult | null,
})

const filteredSources = computed(() => {
  const keyword = sourceKeyword.value.trim().toLowerCase()
  if (!keyword) return sources.value
  return sources.value.filter((row) =>
    [row.name, row.account_name, row.dir_path].some((item) => String(item || '').toLowerCase().includes(keyword)),
  )
})

async function loadSources() {
  sourcesLoading.value = true
  try {
    sources.value = await fetchMonitorSources()
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载监控源失败'))
  } finally {
    sourcesLoading.value = false
  }
}

function openSourceDialog(row?: MonitorSourceItem) {
  sourceDialog.isEdit = Boolean(row)
  sourceDialog.id = row?.id || 0
  sourceDialog.form.name = row?.name || ''
  sourceDialog.form.source_type =
    row?.source_type === 'local' ? 'local' : row?.source_type === 'offline' ? 'offline' : 'account'
  sourceDialog.form.account_name = row?.account_name || ''
  sourceDialog.form.dir_path = row?.dir_path || ''
  sourceDialog.form.recursive = row ? Boolean(row.recursive) : true
  sourceDialog.form.poll_seconds = row ? Number(row.poll_seconds) : 600
  sourceDialog.form.settle_scans = row ? Number(row.settle_scans ?? 0) : 0
  sourceDialog.form.video_exts = row?.video_exts || ''
  sourceDialog.form.exclude_keywords = row?.exclude_keywords || ''
  sourceDialog.form.enabled = row ? Boolean(row.enabled) : true
  sourceDialog.visible = true
}

async function submitSource() {
  const form = sourceDialog.form
  if (!form.name.trim()) {
    toast.error('请填写监控源名称')
    return
  }
  if (!isLocalSource.value && !form.account_name.trim()) {
    toast.error('请填写网盘账号名')
    return
  }
  if (!form.dir_path.trim()) {
    toast.error(isLocalSource.value ? '请填写本地绝对路径' : '请填写监控目录')
    return
  }
  if (isLocalSource.value && !form.dir_path.trim().startsWith('/')) {
    toast.error('本地源的路径必须是容器内绝对路径（以 / 开头）')
    return
  }

  const payload: MonitorSourcePayload = {
    name: form.name.trim(),
    source_type: form.source_type,
    dir_path: form.dir_path.trim(),
    recursive: Boolean(form.recursive),
    poll_seconds: Number(form.poll_seconds) || 0,
    settle_scans: Math.max(0, Number(form.settle_scans) || 0),
    video_exts: form.video_exts.trim() || null,
    exclude_keywords: form.exclude_keywords.trim() || null,
    enabled: Boolean(form.enabled),
  }
  if (!isLocalSource.value) payload.account_name = form.account_name.trim()

  sourceDialog.submitting = true
  try {
    if (sourceDialog.isEdit) {
      await updateMonitorSource(sourceDialog.id, payload)
      toast.success('监控源已更新')
    } else {
      await createMonitorSource(payload)
      toast.success('监控源已创建')
    }
    sourceDialog.visible = false
    await loadSources()
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存监控源失败'))
  } finally {
    sourceDialog.submitting = false
  }
}

async function toggleSource(row: MonitorSourceItem, enabled: boolean) {
  try {
    await updateMonitorSource(row.id, { enabled })
    row.enabled = enabled
    toast.success(enabled ? '已启用' : '已禁用')
  } catch (error) {
    toast.error(extractErrorMessage(error, '切换启用状态失败'))
    await loadSources()
  }
}

function handleDeleteSource(row: MonitorSourceItem) {
  confirm.ask({
    title: '删除监控源',
    description: `确认删除监控源「${row.name}」？关联的整理任务会一并失效（后端级联删除）。`,
    confirmText: '删除',
    tone: 'danger',
    onConfirm: async () => {
      try {
        await deleteMonitorSource(row.id)
        toast.success('监控源已删除')
        await loadSources()
      } catch (error) {
        toast.error(extractErrorMessage(error, '删除监控源失败'))
      }
    },
  })
}

async function handleScan(row: MonitorSourceItem) {
  scanDialog.visible = true
  scanDialog.loading = true
  scanDialog.tab = 'new'
  scanDialog.sourceName = row.name
  scanDialog.result = null
  try {
    const result = await scanMonitorSource(row.id)
    scanDialog.result = result
    if (result.truncated) {
      toast.info(
        `⚠️ 扫描触及目录上限（${result.max_walk_dirs ?? 2000}），结果已截断：目录 ${result.dirs_scanned} 个 / 文件 ${result.scanned_files} 个`,
        { description: '建议指向具体分类目录，或通过环境变量 MONITOR_MAX_WALK_DIRS 调大上限', duration: 7000 },
      )
    } else {
      toast.success(
        `扫描完成：目录 ${result.dirs_scanned} 个 / 文件 ${result.scanned_files} 个 / 新增 ${result.new_files.length} 个`,
      )
    }
    await loadSources()
  } catch (error) {
    toast.error(extractErrorMessage(error, '扫描失败'))
  } finally {
    scanDialog.loading = false
  }
}

async function handleSaveSourceTemplate(row: MonitorSourceItem) {
  try {
    const tpl = await createItemTemplate({ from_source_id: row.id })
    toast.success(`已另存为套装模板「${tpl.name}」`, { description: '可在「任务模板」页签一键新建 N 份' })
  } catch (error) {
    toast.error(extractErrorMessage(error, '另存为模板失败'))
  }
}

onMounted(() => {
  void loadSources()
})
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="relative w-full sm:w-72">
        <Search
          class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]"
        />
        <Input v-model="sourceKeyword" class="pl-9" placeholder="搜索名称 / 账号 / 目录" />
      </div>
      <div class="flex items-center gap-2">
        <Button variant="outline" size="sm" :disabled="sourcesLoading" @click="loadSources">
          <RefreshCw class="mr-1 h-4 w-4" :class="sourcesLoading ? 'animate-spin' : ''" />
          刷新
        </Button>
        <Button size="sm" :disabled="!canWrite" @click="openSourceDialog()">
          <Plus class="mr-1 h-4 w-4" />
          新建监控源
        </Button>
      </div>
    </div>

    <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="sourcesLoading && !sources.length" class="space-y-2 p-4">
        <Skeleton v-for="index in 4" :key="index" class="h-9 w-full" />
      </div>
      <div v-else-if="!filteredSources.length" class="px-4 py-14 text-center">
        <Radar class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground))]" />
        <p class="mt-3 text-sm text-[hsl(var(--muted-foreground))]">
          {{ sources.length ? '没有匹配的监控源' : '还没有监控源，点「新建监控源」开始' }}
        </p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table-lg w-full text-sm">
          <thead class="bg-[hsl(var(--muted))]/60 text-xs uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2.5 text-left font-medium">ID</th>
              <th class="px-3 py-2.5 text-left font-medium">名称</th>
              <th class="px-3 py-2.5 text-left font-medium">类型</th>
              <th class="px-3 py-2.5 text-left font-medium">网盘账号</th>
              <th class="px-3 py-2.5 text-left font-medium">监控目录</th>
              <th class="px-3 py-2.5 text-left font-medium">递归</th>
              <th class="px-3 py-2.5 text-left font-medium">轮询</th>
              <th class="px-3 py-2.5 text-left font-medium">启用</th>
              <th class="px-3 py-2.5 text-left font-medium">最近扫描</th>
              <th class="px-3 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in filteredSources"
              :key="row.id"
              class="border-t border-[hsl(var(--border))] transition-colors hover:bg-[hsl(var(--muted))]/30"
            >
              <td class="px-3 py-2.5 text-[hsl(var(--muted-foreground))]">{{ row.id }}</td>
              <td class="max-w-[200px] truncate px-3 py-2.5 font-medium" :title="row.name">{{ row.name }}</td>
              <td class="px-3 py-2.5">
                <span class="pill" :class="row.source_type === 'local' ? 'pill--teal' : 'pill--muted'">
                  {{ row.source_type === 'local' ? '本地目录' : '网盘账号' }}
                </span>
              </td>
              <td class="max-w-[160px] truncate px-3 py-2.5" :title="row.account_name || ''">
                {{ row.source_type === 'local' ? '—' : row.account_name || '—' }}
              </td>
              <td
                class="max-w-[320px] truncate px-3 py-2.5 font-mono text-xs text-[hsl(var(--muted-foreground))]"
                :title="row.dir_path"
              >
                {{ row.dir_path }}
              </td>
              <td class="px-3 py-2.5">{{ row.recursive ? '是' : '否' }}</td>
              <td class="px-3 py-2.5">{{ pollText(row.poll_seconds) }}</td>
              <td class="px-3 py-2.5">
                <ToggleSwitch
                  :model-value="row.enabled"
                  :disabled="!canWrite"
                  @update:model-value="(value: boolean) => toggleSource(row, value)"
                />
              </td>
              <td class="px-3 py-2.5">
                <div class="text-xs">{{ formatTime(row.last_scan_at) }}</div>
                <div v-if="row.last_scan_summary" class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                  {{ row.last_scan_summary }}
                </div>
                <span v-if="row.last_error" class="pill pill--danger mt-1" :title="row.last_error">
                  <TriangleAlert class="h-3 w-3" />
                  有错误
                </span>
              </td>
              <td class="px-3 py-2.5">
                <div class="flex items-center justify-end gap-1">
                  <Button variant="ghost" size="sm" :disabled="!canWrite" @click="openSourceDialog(row)">
                    <Pencil class="mr-1 h-3.5 w-3.5" />
                    编辑
                  </Button>
                  <Button variant="ghost" size="sm" :disabled="!canRun" @click="handleScan(row)">
                    <Radar class="mr-1 h-3.5 w-3.5" />
                    立即扫描
                  </Button>
                  <Button variant="ghost" size="sm" :disabled="!canWrite" title="将源及关联整理任务/工作流另存为模板" @click="handleSaveSourceTemplate(row)">
                    <BookmarkPlus class="mr-1 h-3.5 w-3.5" />
                    另存为模板
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    class="text-[hsl(var(--destructive))]"
                    :disabled="!canWrite"
                    @click="handleDeleteSource(row)"
                  >
                    <Trash2 class="mr-1 h-3.5 w-3.5" />
                    删除
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <p class="text-xs text-[hsl(var(--muted-foreground))]">
      监控源 = 一个网盘账号下的一个目录（或容器内的一个本地目录）。轮询间隔交给后端调度器，这里只负责配置与手动触发「立即扫描」。
    </p>

    <!-- 新建 / 编辑监控源 -->
    <MonitorModal
      :open="sourceDialog.visible"
      :title="sourceDialog.isEdit ? '编辑监控源' : '新建监控源'"
      width="max-w-2xl"
      @close="sourceDialog.visible = false"
    >
      <div class="space-y-4">
        <label class="block">
          <span class="field-label">名称</span>
          <Input v-model="sourceDialog.form.name" placeholder="例如：115 待整理目录" />
        </label>
        <div>
          <span class="field-label">监控源类型</span>
          <div class="inline-flex flex-wrap gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 p-1">
            <button
              v-for="option in SOURCE_TYPE_OPTIONS"
              :key="option.value"
              type="button"
              class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
              :class="
                sourceDialog.form.source_type === option.value
                  ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-sm'
                  : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="selectSourceType(option.value)"
            >
              {{ option.label }}
            </button>
          </div>
          <p v-if="isOfflineSource" class="mt-1.5 text-xs text-[hsl(var(--primary))]">
            离线磁力模式（F-061）：自动过滤 .td/.!qb/.part 等未完成后缀与 sample/广告文件，并要求文件连续多次扫描大小不变（停稳判定）后才进入整理计划。
          </p>
        </div>
        <label v-if="!isLocalSource" class="block">
          <span class="field-label">网盘账号（account_name，必须是已配置的账号）</span>
          <Input v-model="sourceDialog.form.account_name" placeholder="例如：115_main" />
        </label>
        <label class="block">
          <span class="field-label">{{ isLocalSource ? '本地绝对路径' : isOfflineSource ? '离线下载目录（网盘内绝对路径）' : '监控目录（网盘内绝对路径）' }}</span>
          <Input
            v-model="sourceDialog.form.dir_path"
            :placeholder="isLocalSource ? '/media/待整理' : isOfflineSource ? '/离线下载' : '例如：/媒体库/待整理'"
          />
          <div v-if="isOfflineSource" class="mt-1.5 flex flex-wrap gap-1.5 text-[11px]">
            <button
              v-for="preset in ['/离线下载', '/离线磁力', '/云下载', '/磁力链接', '/来自：分享']"
              :key="preset"
              type="button"
              class="rounded-md border border-[hsl(var(--border))] px-2 py-0.5 text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary))] hover:text-[hsl(var(--primary))]"
              @click="sourceDialog.form.dir_path = preset"
            >
              {{ preset }}
            </button>
          </div>
          <p v-if="isLocalSource" class="mt-1.5 text-xs text-[hsl(var(--muted-foreground))]">
            容器内路径，需要把宿主目录挂进容器（例如 -v /vol2/1000/Media:/media:ro）。建议指向具体分类目录（如 <code>/media/电视剧</code>），整根 <code>/media</code> 容易触发目录上限。
          </p>
        </label>
        <div class="grid gap-4 sm:grid-cols-4">
          <div>
            <span class="field-label">递归子目录</span>
            <ToggleSwitch v-model="sourceDialog.form.recursive" />
          </div>
          <label class="block">
            <span class="field-label">轮询间隔（秒）</span>
            <input v-model.number="sourceDialog.form.poll_seconds" type="number" min="0" max="86400" step="60" class="field-input" />
          </label>
          <label class="block">
            <span class="field-label">停稳扫描次数</span>
            <input v-model.number="sourceDialog.form.settle_scans" type="number" min="0" max="20" class="field-input" />
          </label>
          <div>
            <span class="field-label">启用</span>
            <ToggleSwitch v-model="sourceDialog.form.enabled" />
          </div>
        </div>
        <label class="block">
          <span class="field-label">视频扩展名（可选，逗号分隔，留空用默认）</span>
          <Input v-model="sourceDialog.form.video_exts" placeholder="例如：mp4,mkv,ts,iso" />
        </label>
        <label class="block">
          <span class="field-label">排除关键字（可选，逗号分隔）</span>
          <Input v-model="sourceDialog.form.exclude_keywords" placeholder="例如：预告,花絮,样片" />
        </label>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" @click="sourceDialog.visible = false">取消</Button>
        <Button size="sm" :disabled="!canWrite || sourceDialog.submitting" @click="submitSource">
          <Loader2 v-if="sourceDialog.submitting" class="mr-1 h-4 w-4 animate-spin" />
          保存
        </Button>
      </template>
    </MonitorModal>

    <!-- 扫描结果 -->
    <MonitorModal
      :open="scanDialog.visible"
      :title="`扫描结果：${scanDialog.sourceName}`"
      subtitle="只读扫描，不改动网盘文件"
      width="max-w-4xl"
      @close="scanDialog.visible = false"
    >
      <div v-if="scanDialog.loading" class="flex items-center gap-2 py-10 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" />
        正在扫描网盘目录，可能要几十秒…
      </div>
      <div v-else-if="scanDialog.result" class="space-y-4">
        <div
          v-if="scanDialog.result.truncated"
          class="flex items-start gap-2 rounded-xl border border-amber-500/40 bg-amber-500/12 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
        >
          <TriangleAlert class="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            本次扫描已触发目录上限（<code>{{ scanDialog.result.max_walk_dirs ?? 2000 }}</code>），结果已被截断。建议指向具体分类子目录或调大环境变量 <code>MONITOR_MAX_WALK_DIRS</code>。
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <span class="pill pill--muted">目录 {{ scanDialog.result.dirs_scanned }}</span>
          <span class="pill pill--muted">文件 {{ scanDialog.result.scanned_files }}</span>
          <span class="pill pill--success">新增 {{ scanDialog.result.new_files.length }}</span>
          <span class="pill pill--warning">变化 {{ scanDialog.result.changed_files.length }}</span>
          <span class="pill pill--info">未变 {{ scanDialog.result.unchanged }}</span>
        </div>

        <div
          v-if="scanDialog.result.errors.length"
          class="rounded-lg border border-[hsl(var(--destructive))]/40 bg-[hsl(var(--destructive))]/10 p-3 text-xs"
        >
          <div class="mb-1 flex items-center gap-1 font-medium">
            <TriangleAlert class="h-3.5 w-3.5" />
            扫描过程中有错误
          </div>
          <div v-for="(item, index) in scanDialog.result.errors" :key="index">{{ item }}</div>
        </div>

        <div class="inline-flex gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 p-1">
          <button
            type="button"
            class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
            :class="scanDialog.tab === 'new' ? 'bg-[hsl(var(--card))] shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
            @click="scanDialog.tab = 'new'"
          >
            新增文件（{{ scanDialog.result.new_files.length }}）
          </button>
          <button
            type="button"
            class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
            :class="scanDialog.tab === 'changed' ? 'bg-[hsl(var(--card))] shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
            @click="scanDialog.tab = 'changed'"
          >
            变化文件（{{ scanDialog.result.changed_files.length }}）
          </button>
        </div>

        <div class="max-h-[46vh] overflow-auto rounded-lg border border-[hsl(var(--border))]">
          <table class="mp-table w-full text-xs">
            <thead class="sticky top-0 bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2 font-medium">相对路径</th>
                <th class="w-28 px-3 py-2 font-medium">大小</th>
                <th class="w-28 px-3 py-2 font-medium">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="(file, index) in scanDialog.tab === 'new'
                  ? scanDialog.result.new_files
                  : scanDialog.result.changed_files"
                :key="`${file.fid}-${index}`"
                class="border-t border-[hsl(var(--border))]"
              >
                <td class="px-3 py-1.5 font-mono" :title="file.rel_path">{{ file.rel_path }}</td>
                <td class="px-3 py-1.5">{{ formatBytes(file.size) }}</td>
                <td class="px-3 py-1.5">{{ file.status }}</td>
              </tr>
              <tr
                v-if="!(scanDialog.tab === 'new' ? scanDialog.result.new_files : scanDialog.result.changed_files).length"
              >
                <td colspan="3" class="px-3 py-8 text-center text-[hsl(var(--muted-foreground))]">
                  {{ scanDialog.tab === 'new' ? '没有新增文件' : '没有变化文件' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div v-else class="py-10 text-center text-sm text-[hsl(var(--muted-foreground))]">没有扫描结果</div>
      <template #footer>
        <Button variant="outline" size="sm" @click="scanDialog.visible = false">关闭</Button>
      </template>
    </MonitorModal>

    <ConfirmDialog :state="confirm.state" @accept="confirm.accept" @cancel="confirm.cancel" />
  </div>
</template>
