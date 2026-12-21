<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import SubPlayerBindingHint from './SubPlayerBindingHint.vue'
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SlidersHorizontal, X } from 'lucide-vue-next'
import { batchDriveAccountAction } from '@/api/extensions'
import { fetchRoutingWorkbench } from '@/api/dl302'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { DriveAccountItem, DriveAccountRole, MasterPlaybackPolicy, OffloadMode } from '@/types/extensions'

const props = withDefaults(
  defineProps<{
    open: boolean
    accountIds: number[]
    accounts?: DriveAccountItem[]
  }>(),
  { accounts: () => [] },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated'): void
}>()

const { toast } = useToast()
const router = useRouter()
function goStrmOrphanReconcile() {
  emit('close')
  router?.push({ path: '/settings', query: { section: 'dl302' } })
}
const submitting = ref(false)
const versions = ref<{ expected_revision: string, expected_policy_revision: number }>()
const loadingVersions = ref(false)
const form = reactive({
  account_group: '',
  apply_group: false,
  priority: '' as string | number,
  dl2_weight: '' as string | number,
  dl2_max_qps: '' as string | number,
  dl2_daily_redirect_limit: '' as string | number,
  proxy_url: '',
  clear_proxy: false,
  apply_role: false,
  account_role: 'standalone' as DriveAccountRole,
  master_account_id: '' as string | number,
  master_playback_policy: 'master_fallback_only' as MasterPlaybackPolicy,
  offload_mode: 'auto' as OffloadMode,
  replica_cache_dir: '/_cloudautostrm_play_cache',
  replica_quota_gb: '' as string | number,
})

const masterCandidates = computed(() => {
  const selectedSet = new Set(props.accountIds)
  const selectedAccounts = (props.accounts || []).filter((a) => selectedSet.has(a.id))
  const driveTypes = new Set(selectedAccounts.map((a) => String(a.drive_type || '').toLowerCase()).filter(Boolean))
  return (props.accounts || [])
    .filter((a) => {
      if (selectedSet.has(a.id) || !a.enabled) return false
      const r = String(a.account_role || 'standalone').toLowerCase()
      if (r === 'sub_player' || r === 'cas_backup') return false
      if (driveTypes.size === 1 && !driveTypes.has(String(a.drive_type || '').toLowerCase())) return false
      return true
    })
    .sort((a, b) => {
      const am = String(a.account_role || '').toLowerCase() === 'master' ? 0 : 1
      const bm = String(b.account_role || '').toLowerCase() === 'master' ? 0 : 1
      return am !== bm ? am - bm : a.id - b.id
    })
})

const hasStandaloneToSubTransition = computed(() => {
  if (!form.apply_role || (form.account_role !== 'sub_player' && form.account_role !== 'cas_backup')) return false
  const selectedSet = new Set(props.accountIds)
  return (props.accounts || []).some((a) => {
    if (!selectedSet.has(a.id)) return false
    const r = String(a.account_role || 'standalone')
    return r !== 'sub_player' && r !== 'cas_backup'
  })
})

watch(
  () => props.open,
  async (isOpen, _previous, onCleanup) => {
    versions.value = undefined
    if (isOpen) {
      form.account_group = ''
      form.apply_group = false
      form.priority = ''
      form.dl2_weight = ''
      form.dl2_max_qps = ''
      form.dl2_daily_redirect_limit = ''
      form.proxy_url = ''
      form.clear_proxy = false
      form.apply_role = false
      form.account_role = 'standalone'
      form.master_account_id = ''
      form.master_playback_policy = 'master_fallback_only'
      form.offload_mode = 'auto'
      form.replica_cache_dir = '/_cloudautostrm_play_cache'
      form.replica_quota_gb = ''
      const controller = new AbortController()
      onCleanup(() => controller.abort())
      loadingVersions.value = true
      try {
        const snapshot = await fetchRoutingWorkbench({ signal: controller.signal })
        if (controller.signal.aborted) return
        if (!snapshot.routing_revision || !snapshot.saved_revision) throw new Error('未读取到当前配置')
        versions.value = { expected_revision: snapshot.routing_revision, expected_policy_revision: snapshot.saved_revision }
      } catch {
        if (!controller.signal.aborted) toast.error('读取分流配置失败，请重新打开后再试')
      } finally {
        if (!controller.signal.aborted) loadingVersions.value = false
      }
    }
  },
  { immediate: true },
)

async function handleSubmit() {
  const current = versions.value
  if (!props.accountIds.length || submitting.value || !current) return
  const payload: import('@/types/extensions').DriveAccountBatchActionPayload = {
    account_ids: props.accountIds,
    action: 'update_routing',
    ...current,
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
  if (form.apply_role) {
    payload.account_role = form.account_role
    if (form.account_role === 'sub_player') {
      const mid = Math.round(Number(form.master_account_id))
      if (!Number.isFinite(mid) || mid <= 0) {
        toast.error('批量设为播放子号时必须选择一个同网盘常规 / 主存号')
        return
      }
      payload.master_account_id = mid
      payload.offload_mode = form.offload_mode
      if (form.replica_cache_dir.trim()) {
        payload.replica_cache_dir = form.replica_cache_dir.trim()
      }
      if (String(form.replica_quota_gb ?? '').trim() !== '') {
        payload.replica_quota_gb = Math.max(0, Math.min(1000000, Math.round(Number(form.replica_quota_gb))))
      }
    } else if (form.account_role === 'master') {
      payload.master_playback_policy = form.master_playback_policy
    }
    hasAny = true
  }
  if (!hasAny) {
    toast.error('请至少填写或勾选 1 项要批量修改的配置')
    return
  }
  submitting.value = true
  try {
    const res = await batchDriveAccountAction(payload)
    if (current !== versions.value) return
    toast.success(`已批量更新 ${res.updated_count || 0} 个账号的 302 播放与代理参数`)
    emit('updated')
    emit('close')
  } catch (e) {
    if (current === versions.value) toast.error(extractErrorMessage(e, '批量修改失败'))
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <BaseModal
      :open="Boolean(open)"
      hide-header
      width="max-w-xl"
      z-class="z-50"
      @close="emit('close')"
    >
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
              <Input v-model="form.dl2_weight" type="number" min="0" max="100" placeholder="留空不改（0=备用兜底）" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">单个账号每秒播放请求上限（0 为不限）</span>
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

          <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2.5">
            <label class="inline-flex items-center gap-2 font-medium text-[hsl(var(--foreground))] cursor-pointer">
              <input v-model="form.apply_role" type="checkbox" class="rounded" />
              批量设置主 / 子号分流角色
            </label>
            <div v-if="form.apply_role" class="space-y-2.5">
              <div class="grid gap-2 sm:grid-cols-3">
                <select
                  v-model="form.account_role"
                  class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="standalone">常规 / 主存号</option>
                  <option value="sub_player">播放子号</option>
                  <option value="cas_backup">CAS 灾备盘</option>
                </select>
                <select
                  v-if="form.account_role === 'sub_player'"
                  v-model="form.master_account_id"
                  class="h-8 w-full min-w-0 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))] sm:col-span-2"
                >
                  <option value="">选择绑定的同网盘主存号（常规号将自动启用分流）...</option>
                  <option v-for="m in masterCandidates" :key="m.id" :value="String(m.id)">
                    {{ m.name }}（{{ m.drive_type }} · #{{ m.id }} · {{ String(m.account_role || '').toLowerCase() === 'master' ? '主存号' : '绑定即启用分流' }}）
                  </option>
                </select>
              </div>
              <SubPlayerBindingHint v-if="form.account_role === 'sub_player'" />
              <div v-if="form.account_role === 'sub_player'" class="grid gap-2 sm:grid-cols-3">
                <select
                  v-model="form.offload_mode"
                  class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="auto">自动最优</option>
                  <option value="post_ingest_mirror">入库分批镜像</option>
                  <option value="jit">播放时按需复制</option>
                  <option value="existing_only">仅复用已有副本</option>
                </select>
                <Input v-model="form.replica_cache_dir" placeholder="/_cloudautostrm_play_cache" class="h-8 font-mono text-xs" />
                <Input v-model="form.replica_quota_gb" type="number" min="0" max="1000000" placeholder="配额 GB（0=不限，留空不改）" class="h-8 text-xs" />
              </div>
              <div
                v-if="hasStandaloneToSubTransition"
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200"
              >
                <span>所选包含既有常规 / 主存账号，切换为「{{ form.account_role === 'cas_backup' ? 'CAS 灾备盘' : '播放子号' }}」后将退出追剧选号并停止生成 STRM{{ form.account_role === 'cas_backup' ? '（同时自动清空业务与扫盘目录）' : '' }}。应用完成后建议执行一次<strong>孤儿 STRM 对账清理</strong>。</span>
                <button
                  type="button"
                  class="shrink-0 rounded-md border border-amber-500/50 bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium hover:bg-amber-500/25 cursor-pointer"
                  @click="goStrmOrphanReconcile"
                >
                  前往孤儿 STRM 对账清理 →
                </button>
              </div>
            </div>
          </div>
        </div>

        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button size="sm" variant="outline" @click="emit('close')">取消</Button>
          <Button size="sm" :disabled="submitting || !versions" @click="handleSubmit">
            {{ loadingVersions ? '正在读取配置…' : submitting ? '应用中…' : `应用到 ${accountIds.length} 个账号` }}
          </Button>
        </div>
      </BaseModal>
</template>
