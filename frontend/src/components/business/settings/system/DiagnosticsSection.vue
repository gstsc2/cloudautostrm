<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  Download,
  FileArchive,
  Info,
  Loader2,
  Lock,
  RefreshCw,
  Stethoscope,
  Trash2,
} from 'lucide-vue-next'
import { SettingCard } from '@/components/ui/setting-card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import {
  clearDiagnosticLogs,
  downloadDiagnosticBundle,
  fetchDiagnosticStatus,
  updateDiagnosticMode,
  type DiagnosticStatus,
} from '@/api/diagnostics'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'

const { toast } = useToast()

const loading = ref(true)
const toggling = ref(false)
const downloading = ref(false)
const clearing = ref(false)
const confirmClearOpen = ref(false)
const status = ref<DiagnosticStatus | null>(null)

const singleCapLabel = computed(() =>
  status.value ? formatBytes(status.value.single_file_cap_bytes) : '16 MB',
)
const diskCapLabel = computed(() =>
  status.value ? formatBytes(status.value.disk_cap_bytes) : '64 MB',
)
const bundleCapLabel = computed(() =>
  status.value ? formatBytes(status.value.bundle_logs_cap_bytes) : '128 MB',
)
const activeWrites = computed(() => status.value?.active_writes ?? [])

async function loadStatus() {
  loading.value = true
  try {
    status.value = await fetchDiagnosticStatus()
  } catch (err) {
    toast.error(extractErrorMessage(err, '获取诊断状态失败'))
  } finally {
    loading.value = false
  }
}

async function handleToggle(nextVal: boolean) {
  if (toggling.value) return
  toggling.value = true
  try {
    status.value = await updateDiagnosticMode(nextVal)
    toast.success(nextVal ? '诊断模式已开启（DEBUG 日志将镜像写入诊断文件）' : '诊断模式已关闭（日志级别已恢复默认）')
  } catch (err) {
    toast.error(extractErrorMessage(err, '切换诊断模式失败'))
    await loadStatus()
  } finally {
    toggling.value = false
  }
}

async function handleDownloadBundle() {
  if (downloading.value) return
  downloading.value = true
  try {
    const { blob, filename } = await downloadDiagnosticBundle()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 5000)
    toast.success(`诊断包已开始下载：${filename}`)
    await loadStatus()
  } catch (err) {
    toast.error(extractErrorMessage(err, '生成或下载诊断包失败'))
  } finally {
    downloading.value = false
  }
}

async function handleConfirmClear() {
  if (clearing.value) return
  clearing.value = true
  try {
    const res = await clearDiagnosticLogs()
    status.value = res.status
    confirmClearOpen.value = false
    toast.success(`已清理 ${res.deleted_files} 个诊断日志文件（释放 ${formatBytes(res.freed_bytes)}）`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理诊断日志失败'))
  } finally {
    clearing.value = false
  }
}

onMounted(() => {
  void loadStatus()
})
</script>

<template>
  <div class="w-full space-y-4">
    <!-- 卡片 1：诊断模式 -->
    <SettingCard
      title="诊断模式"
      :description="`开启后应用会把日志镜像写入数据目录（logs/diagnostic.log，单文件 ${singleCapLabel}，保留 ${status?.backup_count ?? 3} 个备份，磁盘上界 ${diskCapLabel}），同时将日志级别提升为 DEBUG；DEBUG 明细只写入诊断文件，不刷屏终端。开关状态持久化，进程重启后自动恢复。`"
      :icon="Stethoscope"
    >
      <template #actions>
        <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="loading" @click="loadStatus">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </template>

      <div class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-4 py-3">
          <div class="flex items-center gap-3">
            <ToggleSwitch
              :model-value="Boolean(status?.enabled)"
              :disabled="loading || toggling"
              @update:model-value="handleToggle"
            />
            <div class="flex items-center gap-2">
              <span class="text-sm font-medium text-[hsl(var(--foreground))]">
                {{ status?.enabled ? '已开启（正在镜像采集 DEBUG 日志）' : '已关闭' }}
              </span>
              <Badge :variant="status?.enabled ? 'default' : 'outline'" class="text-[10px]">
                {{ status?.current_level || 'INFO' }}
              </Badge>
            </div>
          </div>

          <div class="text-xs text-[hsl(var(--muted-foreground))]">
            已采集体积：
            <strong class="text-[hsl(var(--foreground))]">
              {{ formatBytes(status?.collected_bytes || 0) }}
            </strong>
            （{{ status?.collected_files || 0 }} 个文件，磁盘上界 {{ diskCapLabel }}）
          </div>
        </div>

        <div class="grid gap-3 text-xs sm:grid-cols-2">
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2">
            <span class="text-[hsl(var(--muted-foreground))]">当前日志级别：</span>
            <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] font-semibold text-[hsl(var(--foreground))]">
              {{ status?.current_level || 'INFO' }}
            </code>
            <span class="ml-1.5 text-[hsl(var(--muted-foreground))]">
              （关闭后恢复 {{ status?.restore_level || 'INFO' }}）
            </span>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2 truncate">
            <span class="text-[hsl(var(--muted-foreground))]">落盘目录：</span>
            <code class="font-mono text-[11px] text-[hsl(var(--foreground))]" :title="status?.logs_dir">
              {{ status?.logs_dir || '-' }}
            </code>
          </div>
        </div>

        <div class="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/8 px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          <Info class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
          <span>
            开启 DEBUG 会略微增加磁盘写入，但不会清理历史日志；Docker 部署下开启前的终端输出无法倒推抓取，排查偶发问题时请先开启诊断模式再复现，排查完毕后建议关闭（关闭仅停止采集并降级，已采集的日志仍可下载）。
          </span>
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2：实时账号/目录写协调锁 -->
    <SettingCard
      title="实时写入协调锁"
      description="实时查看当前正持有云盘/本地目录写锁的后台任务，排查偶发 409 ACCOUNT_WRITE_BUSY 时可快速定位占锁来源与目录。"
      :icon="Lock"
    >
      <template #actions>
        <Badge :variant="activeWrites.length > 0 ? 'default' : 'outline'" class="text-[10px]">
          {{ activeWrites.length > 0 ? `${activeWrites.length} 项写入中` : '空闲' }}
        </Badge>
        <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="loading" @click="loadStatus">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </template>

      <div v-if="activeWrites.length > 0" class="space-y-2">
        <div
          v-for="(lease, idx) in activeWrites"
          :key="`${lease.account_key}-${lease.owner}-${lease.thread_id}-${idx}`"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3.5 py-2.5 text-xs space-y-1.5"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-1.5 min-w-0">
              <Badge variant="default" class="text-[10px] font-mono">
                {{ lease.owner || 'unknown' }}
              </Badge>
              <span class="font-medium text-[hsl(var(--foreground))] break-all">
                {{ lease.account_key }}
              </span>
            </div>
            <span class="shrink-0 font-mono text-[11px] text-amber-600 dark:text-amber-400">
              已持有 {{ Math.max(0, Math.round(Number(lease.held_seconds || 0))) }}s
            </span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <code
              v-for="(p, pIdx) in lease.paths"
              :key="`${p}-${pIdx}`"
              class="rounded bg-[hsl(var(--background)/0.8)] border border-[hsl(var(--border)/0.7)] px-1.5 py-0.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))] break-all"
            >
              {{ p }}
            </code>
          </div>
        </div>
      </div>

      <div
        v-else
        class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]"
      >
        当前无活跃写入锁（追剧转存 / 监控整理 / 手动整理 / 库内重整均空闲）
      </div>
    </SettingCard>

    <!-- 卡片 3：一键收集并下载诊断包 -->
    <SettingCard
      title="一键收集并下载诊断包"
      :description="`收集本机诊断日志、系统与运行摘要、近期失败任务/审计记录及已脱敏配置快照，打包为 zip 直接下载；导出不会清理日志，下载中断可直接重下。包内日志来源总量上限 ${bundleCapLabel}。`"
      :icon="FileArchive"
    >
      <div class="space-y-4">
        <ol class="list-decimal space-y-1 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
          <li>打开上方「诊断模式」开关；</li>
          <li>复现遇到的问题（等待问题出现即可）；</li>
          <li>点击下方按钮，保存下载到的 <code class="rounded bg-[hsl(var(--muted))] px-1">.zip</code> 诊断包用于排查或反馈。</li>
        </ol>

        <div class="flex flex-wrap items-center gap-2.5">
          <Button
            type="button"
            size="sm"
            :disabled="downloading"
            @click="handleDownloadBundle"
          >
            <Loader2 v-if="downloading" class="mr-1.5 h-4 w-4 animate-spin" />
            <Download v-else class="mr-1.5 h-4 w-4" />
            {{ downloading ? '正在打包下载...' : '一键收集并下载诊断包' }}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="text-rose-600 hover:bg-rose-500/10 hover:text-rose-600 dark:text-rose-400"
            :disabled="clearing || !(status?.collected_files)"
            @click="confirmClearOpen = true"
          >
            <Loader2 v-if="clearing" class="mr-1.5 h-4 w-4 animate-spin" />
            <Trash2 v-else class="mr-1.5 h-4 w-4" />
            清理日志
          </Button>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5 text-xs">
          <div class="font-medium text-[hsl(var(--foreground))]">将包含的日志来源</div>
          <div v-if="status?.log_sources?.length" class="space-y-1 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
            <div v-for="src in status.log_sources" :key="src.rel_path" class="flex items-center justify-between gap-2">
              <span class="truncate">{{ src.rel_path }}</span>
              <span class="shrink-0">[{{ formatBytes(src.size_bytes) }}]</span>
            </div>
          </div>
          <div v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
            当前暂无落盘日志文件（仍可导出系统信息、失败任务摘要与脱敏配置快照）。
          </div>
        </div>

        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          包内还包含：系统与版本信息（<code class="rounded bg-[hsl(var(--muted))] px-1">system_info.json</code>）、最近失败的追剧/同步/操作/审计摘要（<code class="rounded bg-[hsl(var(--muted))] px-1">recent_failures.json</code>）与已脱敏的配置/账号摘要（<code class="rounded bg-[hsl(var(--muted))] px-1">config_snapshot.json</code>）。所有 Cookie、Token、API Key 与密码均自动脱敏，但诊断日志仍可能包含任务名/文件路径等信息，请仅发给可信排查人员，不要公开传播。
        </p>
      </div>
    </SettingCard>

    <AlertDialog :open="confirmClearOpen" @update:open="(v: boolean) => { confirmClearOpen = v }">
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>确认清理已采集的诊断日志？</AlertDialogTitle>
          <AlertDialogDescription>
            将删除 <code class="font-mono">{{ status?.logs_dir }}</code> 下的 {{ status?.collected_files || 0 }} 个诊断日志文件（共 {{ formatBytes(status?.collected_bytes || 0) }}）。若当前仍开启诊断模式，清理后会自动新建空白日志继续采集。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel :disabled="clearing">取消</AlertDialogCancel>
          <AlertDialogAction
            class="bg-rose-600 text-white hover:bg-rose-700"
            :disabled="clearing"
            @click.prevent="handleConfirmClear"
          >
            {{ clearing ? '清理中...' : '确认清理' }}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </div>
</template>
