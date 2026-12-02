<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Database, RefreshCw, Sparkles, ShieldCheck, Trash2 } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import {
  fetchSystemDbSize,
  runSystemMaintenanceCleanup,
  type SystemDbSizeResult,
  type SystemMaintenanceCleanupResult,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const cleaning = ref(false)
const dbSize = ref<SystemDbSizeResult | null>(null)
const opDays = ref(90)
const mfrDays = ref(180)
const lastResult = ref<SystemMaintenanceCleanupResult | null>(null)

const TABLE_META: Record<string, { label: string; desc: string }> = {
  operation_logs: { label: '运行日志', desc: '全模块运行审计记录（默认保留 90 天）' },
  monitor_file_records: { label: '整理文件台账', desc: '监控源扫描指纹与入库台账（默认保留 180 天，永久保护 planned）' },
  drive_account_lsdir_cache: { label: '网盘目录缓存', desc: '用于 302 直连与 STRM 生成的目录树快照' },
  playback_records: { label: '播放遥测记录', desc: '302 反代播放申请与延迟遥测流水' },
  tasks: { label: '追剧 / 离线任务', desc: '自动转存与离线下载配置任务' },
  drive_accounts: { label: '网盘账号', desc: '已接入的多网盘认证账号' },
}

const tableEntries = computed(() => {
  const tables = dbSize.value?.tables || {}
  return Object.entries(tables).map(([key, count]) => ({
    key,
    count: Number(count || 0),
    label: TABLE_META[key]?.label || key,
    desc: TABLE_META[key]?.desc || '',
  }))
})

async function loadDbSize() {
  loading.value = true
  try {
    dbSize.value = await fetchSystemDbSize()
  } catch (e: any) {
    toast.error(e?.message || '获取数据库体量失败')
  } finally {
    loading.value = false
  }
}

async function handleCleanup(dryRun: boolean) {
  cleaning.value = true
  try {
    const res = await runSystemMaintenanceCleanup({
      operation_logs_retention_days: Math.max(1, Math.min(3650, Number(opDays.value) || 90)),
      monitor_file_records_retention_days: Math.max(1, Math.min(3650, Number(mfrDays.value) || 180)),
      dry_run: dryRun,
    })
    lastResult.value = res
    if (dryRun) {
      toast.info('保留期清理预览完成', {
        description: `预计清理运行日志 ${res.would_delete_operation_logs} 条、整理台账 ${res.would_delete_monitor_file_records} 条`,
      })
    } else {
      toast.success('数据库保留期清理完成', {
        description: `已清理运行日志 ${res.deleted_operation_logs} 条、整理台账 ${res.deleted_monitor_file_records} 条`,
      })
      await loadDbSize()
    }
  } catch (e: any) {
    toast.error(e?.message || '执行数据库清理失败')
  } finally {
    cleaning.value = false
  }
}

onMounted(() => {
  loadDbSize()
})
</script>

<template>
  <div class="space-y-5">
    <SettingCard
      title="核心数据表体量观测"
      description="实时查看高频增长表的当前行数；系统每日 04:30 自动执行保留期清理，亦可按需手工预览与清理"
      :icon="Database"
    >
      <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">
          核心表总行数：
          <strong class="text-sm tabular-nums text-[hsl(var(--foreground))]">
            {{ (dbSize?.total_rows ?? 0).toLocaleString() }}
          </strong>
        </div>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadDbSize">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新统计
        </Button>
      </div>

      <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
        <div
          v-for="row in tableEntries"
          :key="row.key"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3"
        >
          <div class="flex items-baseline justify-between gap-2">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ row.label }}</span>
            <span class="text-base font-bold tabular-nums text-[hsl(var(--foreground))]">
              {{ row.count.toLocaleString() }}
            </span>
          </div>
          <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            {{ row.desc }}
          </p>
        </div>
      </div>
    </SettingCard>

    <SettingCard
      title="保留期清理维护"
      description="仅清理超过保留天数的历史运行日志与非 planned 状态整理记录，绝不影响正在计划/待确认的文件或业务任务"
      :icon="Sparkles"
    >
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
            运行日志保留天数（operation_logs）
          </label>
          <Input v-model.number="opDays" type="number" min="1" max="3650" />
        </div>
        <div>
          <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
            整理台账保留天数（monitor_file_records）
          </label>
          <Input v-model.number="mfrDays" type="number" min="1" max="3650" />
        </div>
      </div>

      <div
        v-if="lastResult"
        class="mt-3 rounded-xl border px-3.5 py-2.5 text-xs"
        :class="lastResult.dry_run
          ? 'border-amber-500/35 bg-amber-500/8 text-amber-800 dark:text-amber-200'
          : 'border-emerald-500/35 bg-emerald-500/8 text-emerald-800 dark:text-emerald-200'"
      >
        <div class="flex items-center gap-1.5 font-semibold">
          <ShieldCheck class="h-3.5 w-3.5 shrink-0" />
          <span>{{ lastResult.dry_run ? '预览结果（未删除任何数据）' : '清理已完成' }}</span>
        </div>
        <div class="mt-1 tabular-nums">
          运行日志（&gt;{{ lastResult.operation_logs_retention_days }} 天）：
          {{ lastResult.dry_run ? `可清理 ${lastResult.would_delete_operation_logs} 条` : `已清理 ${lastResult.deleted_operation_logs} 条` }}
          · 整理台账（&gt;{{ lastResult.monitor_file_records_retention_days }} 天，保护 planned）：
          {{ lastResult.dry_run ? `可清理 ${lastResult.would_delete_monitor_file_records} 条` : `已清理 ${lastResult.deleted_monitor_file_records} 条` }}
        </div>
      </div>

      <template #footer>
        <Button size="sm" variant="outline" :disabled="!canWrite || cleaning" @click="handleCleanup(true)">
          <RefreshCw v-if="cleaning" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          预览可清理条数（Dry-Run）
        </Button>
        <Button size="sm" variant="destructive" :disabled="!canWrite || cleaning" @click="handleCleanup(false)">
          <Trash2 class="mr-1.5 h-3.5 w-3.5" />
          执行保留期清理
        </Button>
      </template>
    </SettingCard>
  </div>
</template>
