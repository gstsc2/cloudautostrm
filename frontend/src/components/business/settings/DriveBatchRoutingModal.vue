<script setup lang="ts">
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SlidersHorizontal, X } from 'lucide-vue-next'
import { batchDriveAccountAction } from '@/api/extensions'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

const props = defineProps<{
  open: boolean
  accountIds: number[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated'): void
}>()

const { toast } = useToast()
const submitting = ref(false)
const form = reactive({
  account_group: '',
  apply_group: false,
  priority: '' as string | number,
  dl2_weight: '' as string | number,
  dl2_max_qps: '' as string | number,
  dl2_daily_redirect_limit: '' as string | number,
  proxy_url: '',
  clear_proxy: false,
})

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) emit('close')
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      window.addEventListener('keydown', handleKeydown)
      form.account_group = ''
      form.apply_group = false
      form.priority = ''
      form.dl2_weight = ''
      form.dl2_max_qps = ''
      form.dl2_daily_redirect_limit = ''
      form.proxy_url = ''
      form.clear_proxy = false
    } else {
      window.removeEventListener('keydown', handleKeydown)
    }
  },
  { immediate: true },
)
onBeforeUnmount(() => window.removeEventListener('keydown', handleKeydown))

async function handleSubmit() {
  if (!props.accountIds.length) return
  const payload: import('@/types/extensions').DriveAccountBatchActionPayload = {
    account_ids: props.accountIds,
    action: 'update_routing',
  }
  let hasAny = false
  if (form.apply_group) {
    payload.account_group = form.account_group.trim().slice(0, 48)
    hasAny = true
  }
  if (String(form.priority ?? '').trim() !== '') {
    payload.priority = Math.max(1, Math.min(999, Math.round(Number(form.priority))))
    hasAny = true
  }
  if (String(form.dl2_weight ?? '').trim() !== '') {
    payload.dl2_weight = Math.max(0, Math.min(100, Math.round(Number(form.dl2_weight))))
    hasAny = true
  }
  if (String(form.dl2_max_qps ?? '').trim() !== '') {
    payload.dl2_max_qps = Math.max(0, Math.min(50, Number(form.dl2_max_qps)))
    hasAny = true
  }
  if (String(form.dl2_daily_redirect_limit ?? '').trim() !== '') {
    payload.dl2_daily_redirect_limit = Math.max(0, Math.min(1000000, Math.round(Number(form.dl2_daily_redirect_limit))))
    hasAny = true
  }
  if (form.clear_proxy) {
    payload.clear_proxy = true
    hasAny = true
  } else if (form.proxy_url.trim()) {
    if (!/^(https?|socks5h?|socks4a?):\/\//i.test(form.proxy_url.trim())) {
      toast.error('代理地址仅支持 http://、https://、socks5:// 或 socks5h://')
      return
    }
    payload.proxy_url = form.proxy_url.trim()
    hasAny = true
  }
  if (!hasAny) {
    toast.error('请至少填写或勾选 1 项要批量修改的配置')
    return
  }
  submitting.value = true
  try {
    const res = await batchDriveAccountAction(payload)
    toast.success(`已批量更新 ${res.updated_count || 0} 个账号的 302 播放与代理参数`)
    emit('updated')
    emit('close')
  } catch (e) {
    toast.error(extractErrorMessage(e, '批量修改失败'))
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5"
      role="dialog"
      aria-modal="true"
      aria-label="批量修改 302 权重、限额与独立代理"
      @click.self="emit('close')"
    >
      <div class="modal-surface flex max-h-[90dvh] w-full max-w-xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex items-center gap-2.5">
            <span class="flex h-9 w-9 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
              <SlidersHorizontal class="h-4.5 w-4.5" />
            </span>
            <div>
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">批量调权、限额与独立代理</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">已选 {{ accountIds.length }} 个账号 · 留空字段保持原值不变</p>
            </div>
          </div>
          <button
            type="button"
            class="inline-flex h-8 w-8 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-3.5 text-xs">
          <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2">
            <label class="inline-flex items-center gap-2 font-medium text-[hsl(var(--foreground))] cursor-pointer">
              <input v-model="form.apply_group" type="checkbox" class="rounded" />
              批量设置账号分组标签（留空即清空分组）
            </label>
            <Input v-model="form.account_group" :disabled="!form.apply_group" placeholder="如：115热片副本池 / 123电影" maxlength="48" class="h-9 text-xs" />
          </div>

          <div class="grid gap-3 sm:grid-cols-2">
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">选号优先级 (1–999)</span>
              <Input v-model="form.priority" type="number" min="1" max="999" placeholder="留空不改" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">302 播放权重 (0–100)</span>
              <Input v-model="form.dl2_weight" type="number" min="0" max="100" placeholder="留空不改（0=备胎）" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">单号播放 QPS 上限 (0=不限)</span>
              <Input v-model="form.dl2_max_qps" type="number" step="0.5" min="0" max="50" placeholder="留空不改" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">每日 302 取链上限 (0=不限)</span>
              <Input v-model="form.dl2_daily_redirect_limit" type="number" min="0" max="1000000" placeholder="留空不改（如 200）" class="h-9 text-xs" />
            </label>
          </div>

          <div class="space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <span class="font-medium text-[hsl(var(--foreground))]">单账号独立出口代理</span>
              <label class="inline-flex items-center gap-1.5 text-[11px] text-rose-500 cursor-pointer">
                <input v-model="form.clear_proxy" type="checkbox" class="rounded" />
                批量清空代理恢复直连
              </label>
            </div>
            <Input
              v-model="form.proxy_url"
              :disabled="form.clear_proxy"
              placeholder="留空不改；填写 socks5h://user:pass@ip:port 或 http://ip:port"
              class="h-9 font-mono text-xs"
            />
          </div>
        </div>

        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button size="sm" variant="outline" @click="emit('close')">取消</Button>
          <Button size="sm" :disabled="submitting" @click="handleSubmit">
            {{ submitting ? '应用中...' : `应用到 ${accountIds.length} 个账号` }}
          </Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
