<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { CheckCircle2, Download, Loader2, PlayCircle, ShieldAlert, Stethoscope, XCircle } from 'lucide-vue-next'
import {
  downloadSelfcheckReport,
  fetchSelfcheckJob,
  fetchSelfcheckJobs,
  startSelfcheck,
  type SelfcheckJobState,
} from '@/api/v218Ops'
import LongJobProgressBar from '@/components/common/LongJobProgressBar.vue'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useLongJob } from '@/composables/useLongJob'
import { useToast } from '@/composables/useToast'
import { formatTime } from '@/lib/monitorOrganize'

const props = defineProps<{
  canWrite?: boolean
}>()

const router = useRouter()
const { toast } = useToast()
const includeDriveScan = ref(false)
const latestJob = ref<SelfcheckJobState | null>(null)
const downloading = ref(false)

const selfcheckJob = useLongJob<SelfcheckJobState>({
  storageKey: 'system-selfcheck',
  label: '系统一键全量体检',
  module: 'selfcheck',
  action: 'run',
  pollIntervalMs: 1200,
  pollJob: async (jobId) => {
    const job = await fetchSelfcheckJob(jobId)
    latestJob.value = job
    const finished =
      job.status === 'completed' ||
      job.status === 'failed' ||
      job.status === 'timeout' ||
      job.status === 'cancelled'
    return {
      finished,
      status: job.status,
      stage: job.progress?.stage,
      done: job.progress?.done,
      total: job.progress?.total,
      message: job.progress?.message,
      result: job,
      error: job.error || null,
    }
  },
})

async function handleRun() {
  try {
    await selfcheckJob.run(async () => {
      const queued = await startSelfcheck({
        include_drive_scan: includeDriveScan.value,
        include_api_smoke: true,
        include_static: true,
      })
      return queued as any
    })
  } catch {
    // useLongJob 已格式化错误并记录
  }
}

async function handleDownload() {
  if (!latestJob.value?.job_id) return
  downloading.value = true
  try {
    const blob = await downloadSelfcheckReport(latestJob.value.job_id)
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `cloudautostrm-selfcheck-${latestJob.value.job_id}.md`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    toast.success('已下载 Markdown 体检报告')
  } catch {
    toast.error('下载体检报告失败')
  } finally {
    downloading.value = false
  }
}

onMounted(async () => {
  const resumed = selfcheckJob.restoreIfActive()
  if (!resumed) {
    try {
      const res = await fetchSelfcheckJobs(1)
      if (res.items?.length) {
        latestJob.value = res.items[0]
      }
    } catch {
      // ignore
    }
  }
})
</script>

<template>
  <SettingCard
    title="系统一键全量自检（T5）"
    description="只读执行四组体检（静态门禁 / 300+ GET 路由冒烟 / 账号与 STRM 与三方对账 / 数据库完整性与备份），180s 自动防挂死并产出 Markdown 报告"
    :icon="Stethoscope"
  >
    <div class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <label class="inline-flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
          <input v-model="includeDriveScan" type="checkbox" class="rounded border-border" />
          <span>合并最近一次网盘三方对账缓存（不触发实时网盘列举）</span>
        </label>
        <div class="flex items-center gap-2">
          <Button
            size="sm"
            :disabled="props.canWrite === false || selfcheckJob.running.value"
            @click="handleRun"
          >
            <Loader2 v-if="selfcheckJob.running.value" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <PlayCircle v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ selfcheckJob.running.value ? '体检进行中...' : '一键全量体检' }}
          </Button>
          <Button
            v-if="latestJob && latestJob.status !== 'queued' && latestJob.status !== 'running'"
            size="sm"
            variant="outline"
            :disabled="downloading"
            @click="handleDownload"
          >
            <Download class="mr-1.5 h-3.5 w-3.5" />
            下载 .md 报告
          </Button>
        </div>
      </div>

      <LongJobProgressBar
        :running="selfcheckJob.running.value"
        label="系统全量自检"
        :stage="selfcheckJob.stage.value"
        :done="selfcheckJob.done.value"
        :total="selfcheckJob.total.value"
        :percent="selfcheckJob.percent.value"
        :message="selfcheckJob.message.value"
        :elapsed-sec="selfcheckJob.elapsedSec.value"
        :eta-sec="selfcheckJob.etaSec.value"
        :error-message="selfcheckJob.errorMessage.value"
        :cancellable="true"
        @cancel="selfcheckJob.cancel()"
      />

      <div v-if="latestJob" class="space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border/70 bg-muted/30 px-3.5 py-2 text-xs">
          <div class="flex flex-wrap items-center gap-3">
            <span class="font-mono text-[11px] text-muted-foreground">#{{ latestJob.job_id }}</span>
            <span class="font-medium text-emerald-500">PASS {{ latestJob.summary.pass }}</span>
            <span class="font-medium text-amber-500">WARN {{ latestJob.summary.warn }}</span>
            <span class="font-medium text-rose-500">FAIL {{ latestJob.summary.fail }}</span>
            <span class="text-muted-foreground">耗时 {{ (latestJob.duration_ms / 1000).toFixed(1) }}s</span>
          </div>
          <span class="text-[11px] text-muted-foreground">
            {{ formatTime(latestJob.finished_at || latestJob.started_at) }}
          </span>
        </div>

        <div class="grid gap-2 md:grid-cols-2">
          <div
            v-for="item in latestJob.checks"
            :key="item.name"
            class="flex items-start gap-2.5 rounded-xl border border-border/65 bg-card/60 p-3 text-xs"
          >
            <CheckCircle2 v-if="item.status === 'pass'" class="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
            <ShieldAlert v-else-if="item.status === 'warn'" class="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
            <XCircle v-else-if="item.status === 'fail'" class="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
            <Stethoscope v-else class="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
            <div class="min-w-0 flex-1 space-y-0.5">
              <div class="flex items-center justify-between gap-2">
                <span class="truncate font-medium text-foreground">{{ item.title }}</span>
                <span class="shrink-0 font-mono text-[10px] text-muted-foreground">{{ item.duration_ms }}ms</span>
              </div>
              <p class="text-[11px] text-muted-foreground">{{ item.message }}</p>
            </div>
          </div>
        </div>

        <div
          v-if="latestJob.recommendations?.length"
          class="rounded-xl border border-amber-500/30 bg-amber-500/5 p-3 text-xs space-y-1.5"
        >
          <div class="font-semibold text-amber-600 dark:text-amber-400">建议修复项</div>
          <ul class="space-y-1.5 text-[11px] text-foreground/90">
            <li v-for="(rec, idx) in latestJob.recommendations" :key="idx" class="flex flex-wrap items-center justify-between gap-2">
              <span>▶ P{{ rec.priority }} [{{ rec.title }}] {{ rec.action }}</span>
              <button
                v-if="rec.fix_route"
                type="button"
                class="shrink-0 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                @click="router.push(rec.fix_route)"
              >
                {{ rec.fix_label || '去修复' }} →
              </button>
            </li>
          </ul>
        </div>
      </div>
    </div>
  </SettingCard>
</template>
