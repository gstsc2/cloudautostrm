<script setup lang="ts">
import { onBeforeUnmount, reactive, watch } from 'vue'
import { CalendarCheck, HelpCircle, Save, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'

const props = defineProps<{
  open: boolean
  canWrite: boolean
  enabled: boolean
  crontab: string
  timezone: string
  skipTransferred: boolean
  savingScheduler: boolean
  savingSkipTransferred: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'save-scheduler', payload: { enabled: boolean; crontab: string; timezone: string }): void
  (e: 'toggle-skip-transferred', nextVal: boolean): void
}>()

const CRON_PRESETS = [
  { label: '每 2 小时', value: '0 */2 * * *' },
  { label: '每 6 小时', value: '0 */6 * * *' },
  { label: '每 12 小时', value: '0 */12 * * *' },
  { label: '每天 03:00', value: '0 3 * * *' },
]

const draft = reactive({
  enabled: false,
  crontab: '',
  timezone: 'Asia/Shanghai',
})

watch(
  () => [props.open, props.enabled, props.crontab, props.timezone] as const,
  ([isOpen, enabled, crontab, timezone]) => {
    if (isOpen) {
      draft.enabled = enabled
      draft.crontab = crontab || ''
      draft.timezone = timezone || 'Asia/Shanghai'
    }
  },
  { immediate: true },
)

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) {
    emit('close')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) window.addEventListener('keydown', handleKeydown)
    else window.removeEventListener('keydown', handleKeydown)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
})

function handleSubmit() {
  emit('save-scheduler', {
    enabled: draft.enabled,
    crontab: draft.crontab.trim(),
    timezone: draft.timezone.trim() || 'Asia/Shanghai',
  })
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5"
      role="dialog"
      aria-modal="true"
      aria-label="全局调度与转存策略"
      @click.self="emit('close')"
    >
      <div class="modal-surface flex max-h-[90dvh] w-full max-w-lg flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <!-- 顶栏 -->
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex min-w-0 items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
              <CalendarCheck class="h-4.5 w-4.5" />
            </span>
            <div class="min-w-0">
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">全局调度与转存策略</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                控制所有已启用追剧任务的自动巡检周期与去重行为
              </p>
            </div>
          </div>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 内容区 -->
        <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-4">
          <div class="modal-inset rounded-2xl p-4 space-y-3.5">
            <div class="flex items-center justify-between gap-3">
              <div>
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用定时调度</div>
                <p class="text-xs text-[hsl(var(--muted-foreground))]">
                  按 Crontab 周期自动巡检所有处于「启用」状态的追剧转存任务
                </p>
              </div>
              <ToggleSwitch v-model="draft.enabled" :disabled="!canWrite" />
            </div>

            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1.5">
                <label class="flex items-center gap-1 text-xs font-medium text-[hsl(var(--muted-foreground))]">
                  <span>Crontab 表达式</span>
                  <a
                    href="http://tool.lu/crontab"
                    target="_blank"
                    rel="noopener noreferrer"
                    title="在线校验 Crontab 表达式（新页面打开）"
                    class="transition-colors hover:text-[hsl(var(--primary))]"
                  >
                    <HelpCircle class="h-3.5 w-3.5" />
                  </a>
                </label>
                <Input
                  v-model="draft.crontab"
                  :disabled="!canWrite"
                  placeholder="0 */6 * * *"
                  class="font-mono text-xs"
                />
              </div>
              <div class="space-y-1.5">
                <label class="block text-xs font-medium text-[hsl(var(--muted-foreground))]">时区</label>
                <Input
                  v-model="draft.timezone"
                  :disabled="!canWrite"
                  placeholder="Asia/Shanghai"
                  class="text-xs"
                />
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-1.5">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">常用周期：</span>
              <button
                v-for="preset in CRON_PRESETS"
                :key="preset.value"
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                :disabled="!canWrite"
                @click="draft.crontab = preset.value"
              >
                {{ preset.label }}
              </button>
            </div>
          </div>

          <div class="modal-inset rounded-2xl p-4">
            <div class="flex items-center justify-between gap-3">
              <div>
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">跳过已转存历史</div>
                <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                  开启后，已成功记录过的集数即使被移走、整理改名或手动删除，也不会在下次巡检时被重复转存（即时生效）
                </p>
              </div>
              <ToggleSwitch
                :model-value="skipTransferred"
                :disabled="!canWrite || savingSkipTransferred"
                @update:model-value="(val: boolean) => emit('toggle-skip-transferred', val)"
              />
            </div>
          </div>
        </div>

        <!-- 底栏 -->
        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button variant="outline" size="sm" class="rounded-full" @click="emit('close')">关闭</Button>
          <Button
            size="sm"
            class="rounded-full"
            :disabled="!canWrite || savingScheduler"
            @click="handleSubmit"
          >
            <Save class="mr-1.5 h-3.5 w-3.5" />
            {{ savingScheduler ? '保存中...' : '保存调度配置' }}
          </Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
