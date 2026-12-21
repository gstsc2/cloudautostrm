<script setup lang="ts">
import { computed, ref } from 'vue'
import { clearDriveAccountCooldown } from '@/api/extensions'
import { useToast } from '@/composables/useToast'
import type { DriveAccountItem } from '@/types/extensions'

const props = defineProps<{
  account: Pick<DriveAccountItem, 'id' | 'drive_type' | 'share_restricted' | 'share_recently_restricted'
    | 'share_cooldown_remaining_sec' | 'dl2_daily_streamed_bytes' | 'capacity_unknown' | 'dl2_throttled'
    | 'dl2_in_cooldown' | 'dl2_vip_limited' | 'dl2_quota_exhausted'>
  canWrite: boolean
  cooling?: boolean
  disabled?: boolean
}>()
const emit = defineEmits<{ cleared: [] }>()
const { toast } = useToast()
const clearing = ref(false)
const remaining = computed(() => {
  const seconds = props.account.share_cooldown_remaining_sec ?? 0
  if (!seconds) return ''
  return seconds >= 60 ? ` · ${Math.ceil(seconds / 60)}分` : ` · ${seconds}秒`
})
async function clearCooldown() {
  if (clearing.value) return
  clearing.value = true
  try {
    await clearDriveAccountCooldown(props.account.id)
    toast.success('已解除冷却，账号可重新参与播放')
    emit('cleared')
  } catch {
    toast.error('暂时无法解除冷却，请稍后重试')
  } finally {
    clearing.value = false
  }
}
</script>

<template>
  <span v-if="account.share_restricted" :data-testid="`workbench-badge-share-restricted-${account.id}`"
    class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-800 dark:text-amber-200"
    title="网盘暂时限制了分享，冷却结束后会自动重试">分享暂时受限{{ remaining }}</span>
  <span v-else-if="account.share_recently_restricted" class="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground"
    title="分享冷却已结束">近 24 小时曾受限</span>
  <span v-if="account.capacity_unknown" class="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground"
    title="还没有同步到可用空间">空间未知</span>
  <span v-if="['123pan', '123'].includes(account.drive_type) && (account.dl2_daily_streamed_bytes ?? 0) >= 100_000_000"
    class="rounded-full bg-sky-500/10 px-2 py-0.5 text-[11px] text-sky-700 dark:text-sky-300"
    title="直接播放按文件大小估算，中转播放按实际发送量统计">今日已播 {{ ((account.dl2_daily_streamed_bytes ?? 0) / 1e9).toFixed(1) }} GB</span>
  <span v-if="account.dl2_throttled" class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-800 dark:text-amber-200"
    title="网盘限制了播放速度，已优先使用其他账号或中转加速">限速中</span>
  <button v-if="canWrite && (cooling || account.dl2_quota_exhausted || account.dl2_in_cooldown || account.dl2_vip_limited || account.dl2_throttled)"
    type="button" class="rounded-md border px-2 py-0.5 text-[11px] hover:bg-muted disabled:opacity-50"
    :data-testid="`clear-cooldown-${account.id}`" :disabled="disabled || clearing" @click.stop="clearCooldown">
    {{ clearing ? '正在解除…' : '解除冷却' }}
  </button>
</template>
