<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { CalendarClock, Loader2, RefreshCw, Save } from 'lucide-vue-next'
import { fetchBackupSchedule, updateBackupSchedule, type BackupScheduleStatus } from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'

const props = defineProps<{
  canWriteTask: boolean
  canWriteUser: boolean
}>()

const { toast } = useToast()
const loading = ref(false)
const saving = ref(false)
const status = ref<BackupScheduleStatus | null>(null)

const form = reactive({
  enabled: false,
  hour: 4,
  minute: 50,
  keep: 7,
  include_secrets: false,
})

function applyStatus(res: BackupScheduleStatus) {
  status.value = res
  form.enabled = Boolean(res.enabled)
  form.hour = Number(res.hour ?? 4)
  form.minute = Number(res.minute ?? 50)
  form.keep = Number(res.keep ?? 7)
  form.include_secrets = Boolean(res.include_secrets)
}

async function loadSchedule() {
  loading.value = true
  try {
    const res = await fetchBackupSchedule()
    applyStatus(res)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载定时自动备份配置失败'))
  } finally {
    loading.value = false
  }
}

async function handleSave() {
  if (!props.canWriteTask || saving.value) return
  saving.value = true
  try {
    const payload: {
      enabled: boolean
      hour: number
      minute: number
      keep: number
      include_secrets?: boolean
    } = {
      enabled: form.enabled,
      hour: Math.max(0, Math.min(23, Number(form.hour) || 0)),
      minute: Math.max(0, Math.min(59, Number(form.minute) || 0)),
      keep: Math.max(1, Math.min(60, Number(form.keep) || 7)),
    }
    if (props.canWriteUser) {
      payload.include_secrets = form.include_secrets
    }
    const res = await updateBackupSchedule(payload)
    applyStatus(res)
    toast.success('定时自动备份计划已保存并生效')
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存定时自动备份计划失败'))
  } finally {
    saving.value = false
  }
}

function formatLastRunStatus(raw?: string | null): string {
  const key = String(raw || '').trim().toLowerCase()
  if (!key) return '-'
  if (key === 'ok' || key === 'success' || key === 'completed') return '成功'
  if (key === 'failed' || key === 'error') return '失败'
  if (key === 'running') return '进行中'
  if (key === 'pending') return '等待中'
  if (key === 'skipped') return '已跳过'
  if (key === 'timeout') return '超时'
  if (key === 'cancelled' || key === 'canceled') return '已取消'
  return String(raw)
}

onMounted(() => {
  void loadSchedule()
})
</script>

<template>
  <SettingCard
    title="定时自动备份计划"
    description="每日按北京时间定时打包整库快照与配置，自动保留最近 N 份并清理过期自动快照（不影响手动备份）"
    :icon="CalendarClock"
  >
    <template #actions>
      <div class="flex items-center gap-2">
        <Button size="sm" variant="outline" class="h-8 text-xs" :disabled="loading" @click="loadSchedule">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
        <Button v-if="canWriteTask" size="sm" class="h-8 text-xs" :disabled="saving || loading" @click="handleSave">
          <Loader2 v-if="saving" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Save v-else class="mr-1 h-3.5 w-3.5" />
          {{ saving ? '保存中...' : '保存定时备份' }}
        </Button>
      </div>
    </template>

    <div class="space-y-3 text-xs">
      <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5">
        <div>
          <div class="font-semibold text-[hsl(var(--foreground))]">启用每日定时自动备份</div>
          <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            默认在凌晨低峰自动运行；备份失败时会自动推送异常通知
          </p>
        </div>
        <ToggleSwitch v-model="form.enabled" :disabled="!canWriteTask" />
      </div>

      <div class="grid gap-3 sm:grid-cols-3">
        <div class="space-y-1">
          <label class="field-label mb-0">每日执行时间（北京时间）</label>
          <div class="flex items-center gap-1.5">
            <Input
              v-model.number="form.hour"
              type="number"
              min="0"
              max="23"
              class="h-9 w-20 text-xs"
              :disabled="!canWriteTask || !form.enabled"
            />
            <span class="text-[hsl(var(--muted-foreground))]">:</span>
            <Input
              v-model.number="form.minute"
              type="number"
              min="0"
              max="59"
              class="h-9 w-20 text-xs"
              :disabled="!canWriteTask || !form.enabled"
            />
          </div>
        </div>

        <div class="space-y-1">
          <label class="field-label mb-0">自动保留份数（1~60 份）</label>
          <Input
            v-model.number="form.keep"
            type="number"
            min="1"
            max="60"
            class="h-9 w-32 text-xs"
            :disabled="!canWriteTask || !form.enabled"
          />
        </div>

        <div class="flex items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3 py-2">
          <div class="min-w-0">
            <div class="font-medium text-[hsl(var(--foreground))]">包含加密密钥文件</div>
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">跨机整库还原时需要（仅管理员可开关）</div>
          </div>
          <ToggleSwitch v-model="form.include_secrets" :disabled="!canWriteUser || !form.enabled" />
        </div>
      </div>

      <div
        v-if="status"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        <span>
          下次计划时间：
          <strong class="text-[hsl(var(--foreground))]">
            {{ status.enabled && status.next_run_at ? formatTime(status.next_run_at) : '未开启' }}
          </strong>
        </span>
        <span v-if="status.last_run">
          最近执行：{{ status.last_run.at ? formatTime(status.last_run.at) : '-' }} ·
          {{ status.last_run.message || formatLastRunStatus(status.last_run.status) }}
        </span>
      </div>
    </div>
  </SettingCard>
</template>
