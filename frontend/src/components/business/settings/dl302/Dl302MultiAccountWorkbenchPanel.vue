<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { BookOpen, ChevronDown, ChevronRight, Play, RotateCcw, Save, Unlock } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { useLicensePolicy } from '@/composables/useLicensePolicy'
import Dl302DriveTuningCard from './Dl302DriveTuningCard.vue'
import { parseServerDate } from '@/lib/datetime'
import Dl302DeploymentStep from './Dl302DeploymentStep.vue'
import Dl302RoutingAdvanced from './Dl302RoutingAdvanced.vue'
import Dl302ReplicaCleanupCard from './Dl302ReplicaCleanupCard.vue'
import Dl302WorkbenchRadarBanner from './Dl302WorkbenchRadarBanner.vue'
import Dl302WorkbenchPolicyStrip from './Dl302WorkbenchPolicyStrip.vue'
import Dl302WorkbenchDriveCockpit from './Dl302WorkbenchDriveCockpit.vue'
import Dl302AccountTuningModal from './Dl302AccountTuningModal.vue'
import SubPlayerBindingHint from '../SubPlayerBindingHint.vue'
import { WORKBENCH_DRIVE_MATRIX, replicaJobReason, replicaJobTypes, routingMessage } from './dl302Guides'
import { jobsSubtitle, modalTitles, useRoutingWorkbenchState } from './useRoutingWorkbenchState'

const { status: licenseStatus } = useLicensePolicy()
const guideExpanded = ref(false)
const state = useRoutingWorkbenchState()
const {
  workbench, loading, busy, stale, loadWorkbench, refreshStatus, coldMiss, globalDraft, deployment, allowProxy,
  trustedCidrsText, parseTrustedCidrsInput, confirmProxy, isDirty, locked, changeCount, saveDisabled, saveLabel,
  saveStatus, handleSaveAll, handleDiscardDraft, normalizeDriveLabel, formatDurationCompact, getBoundMasterNames,
  ROLE_LABELS, ROLE_DESCRIPTIONS, ROUTE_STRATEGY_LABELS,
  drawer, tuningTarget, riskLoading, risk, cleaningReplicas, handleTriggerReplicaCleanup,
  jobs, jobsBusy, jobsFailed, jobLabels, jobPriorities, jobStates, jobState, priority, loadJobs,
  leaseDetailTarget, closeLeaseDetailModal, releaseHint, releasingAccountId, handleReleaseAccountLeases,
  roleTarget, roleDraft, roleModalOpen, roleSaving, roleStorageOnlyBlocked, roleTargetUnboundSameDrivePeers,
  roleTargetSupportsMultiRole, roleConfirmButtonLabel, nextRole, nextMasterNames, sameDriveMasters, protectionLabel,
  closeRoleModal, handleConfirmRoleChange, switchRoleModalToBindSub, toggleRoleMasterId,
  simModalOpen, simLoading, simDraft, simResult, availableSimDrives, applySimPreset, simulationNote,
  closeSimModal, handleRunSimulate,
} = state
const crossDriveLabels: Readonly<Record<string, string>> = state.CROSS_DRIVE_LABELS

const cockpitRootRef = ref<HTMLElement | null>(null)
const topSaveBarOutOfView = ref(false)
let topSaveBarObserver: IntersectionObserver | null = null

const hasOpenModal = computed(() =>
  Boolean(drawer.value || tuningTarget.value || roleModalOpen.value || leaseDetailTarget.value || simModalOpen.value),
)
const showStickySaveBar = computed(() => (isDirty.value || stale.value) && topSaveBarOutOfView.value && !hasOpenModal.value)

function detachTopSaveBarObserver() {
  if (topSaveBarObserver) {
    topSaveBarObserver.disconnect()
    topSaveBarObserver = null
  }
}

function attachTopSaveBarObserver() {
  detachTopSaveBarObserver()
  if (typeof IntersectionObserver === 'undefined') {
    topSaveBarOutOfView.value = false
    return
  }
  const el = cockpitRootRef.value?.querySelector<HTMLElement>('[data-testid="workbench-save-bar"]')
  if (!el) {
    topSaveBarOutOfView.value = false
    return
  }
  topSaveBarObserver = new IntersectionObserver(
    (entries) => {
      const entry = entries[0]
      if (!entry) return
      topSaveBarOutOfView.value = !entry.isIntersecting
    },
    { threshold: 0.05 },
  )
  topSaveBarObserver.observe(el)
}

onMounted(() => {
  void nextTick(attachTopSaveBarObserver)
})
onBeforeUnmount(detachTopSaveBarObserver)

watch(
  () => Boolean(workbench.value && deployment.value && !loading.value),
  (ready) => {
    if (ready) {
      void nextTick(attachTopSaveBarObserver)
    } else {
      detachTopSaveBarObserver()
      topSaveBarOutOfView.value = false
    }
  },
)
</script>

<template>
  <div ref="cockpitRootRef" class="cockpit w-full space-y-5">
    <div v-if="loading" class="space-y-4">
      <Skeleton class="h-24 w-full rounded-2xl" />
      <Skeleton class="h-56 w-full rounded-2xl" />
    </div>

    <fieldset v-else-if="workbench && deployment" class="min-w-0 space-y-4" :disabled="busy">
      <Dl302WorkbenchRadarBanner :state="state" />
      <div v-if="stale" role="alert" class="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-amber-500/10 p-3 text-sm">
        规则已在其他窗口更新。当前草稿已保留，请核对版本后刷新。
        <Button size="sm" variant="outline" @click="handleDiscardDraft">放弃修改并刷新</Button>
      </div>
      <p
        v-if="licenseStatus?.effective_policy?.allow_multi_account_pool === false"
        role="status"
        class="rounded-xl border border-[#E5B869]/35 bg-[#E5B869]/10 px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--foreground))]"
      >
        当前按单账号播放，115 更换观看地址时仍需等待 120 分钟。多账号轮换设置已保留，仍可查看和编辑。
      </p>
      <Dl302WorkbenchPolicyStrip :state="state" />
      <Dl302WorkbenchDriveCockpit :state="state" />

      <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">换其他网盘播放前，系统会核对影片内容，不凭文件名和大小猜测。</p>
      <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
        <button
          type="button"
          data-testid="workbench-guide-toggle"
          class="flex w-full items-center justify-between gap-3 px-4 py-3 text-left transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer rounded-2xl"
          @click="guideExpanded = !guideExpanded"
        >
          <div class="flex min-w-0 items-center gap-2">
            <BookOpen class="h-4 w-4 shrink-0 text-amber-500" />
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">如何分配账号？查看各网盘支持的功能</span>
          </div>
          <span class="inline-flex shrink-0 items-center gap-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            {{ guideExpanded ? '收起说明' : '展开速查' }}
            <ChevronDown v-if="guideExpanded" class="h-3.5 w-3.5" />
            <ChevronRight v-else class="h-3.5 w-3.5" />
          </span>
        </button>

        <div
          v-if="guideExpanded"
          data-testid="workbench-guide-panel"
          class="space-y-4 border-t border-[hsl(var(--border))] px-4 py-4 text-xs"
        >
          <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
            主号负责存片，子号负责播放。开启「子号之间互传影片」后，115、夸克和 UC 会优先从同一网盘里已有影片的子号复制，减少主号的分享次数。零流量秒传无需本机下载再上传。
          </p>
          <div class="space-y-2">
            <div class="font-semibold text-[hsl(var(--foreground))]">各网盘支持的功能</div>
            <div class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]">
              <table class="w-full min-w-[640px] border-collapse text-left text-[11px]">
                <thead>
                  <tr class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))]">
                    <th class="px-3 py-2 font-medium">网盘</th>
                    <th class="px-3 py-2 font-medium">主子号分流</th>
                    <th class="px-3 py-2 font-medium">同盘复制</th>
                    <th class="px-3 py-2 font-medium">传到其他网盘</th>
                    <th class="px-3 py-2 font-medium">使用提醒</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-[hsl(var(--border)/0.6)]">
                  <tr v-for="row in WORKBENCH_DRIVE_MATRIX" :key="row.drive">
                    <td class="px-3 py-2 font-medium text-[hsl(var(--foreground))] whitespace-nowrap">{{ row.drive }}</td>
                    <td class="px-3 py-2 whitespace-nowrap text-[hsl(var(--foreground))]">{{ row.multiRole }}</td>
                    <td class="px-3 py-2 text-[hsl(var(--foreground))]">{{ row.seeding }}</td>
                    <td class="px-3 py-2 whitespace-nowrap text-[hsl(var(--muted-foreground))]">{{ row.casBackup }}</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">{{ row.note }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

        </div>
      </div>

      <div
        v-if="showStickySaveBar"
        data-testid="workbench-sticky-save-bar"
        class="sticky bottom-3 z-20 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/50 bg-[hsl(var(--card)/0.95)] px-4 py-2.5 shadow-xl backdrop-blur-md"
      >
        <div class="flex min-w-0 items-center gap-2 text-xs">
          <span class="size-2 shrink-0 rounded-full bg-amber-500" />
          <span class="truncate font-medium text-amber-700 dark:text-amber-300">{{ saveStatus }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            data-testid="workbench-sticky-discard-btn"
            :disabled="busy"
            @click="handleDiscardDraft"
          >
            <RotateCcw class="mr-1.5 h-3.5 w-3.5" />
            {{ stale ? '放弃修改并刷新' : '放弃' }}
          </Button>
          <Button
            size="sm"
            class="gold-save"
            :disabled="saveDisabled"
            @click="handleSaveAll"
          >
            <Save class="mr-1.5 h-3.5 w-3.5" />
            {{ saveLabel }}
          </Button>
        </div>
      </div>
    </fieldset>
    <Button v-else variant="outline" @click="loadWorkbench()">重新加载工作台</Button>

    <BaseModal v-if="drawer && workbench && deployment" open :key="drawer" :title="modalTitles[drawer]"
      :subtitle="drawer === 'jobs' ? jobsSubtitle : undefined"
      z-class="z-[85]" content-class="!max-h-[85dvh]" :size="drawer === 'proxy' ? 'md' : drawer === 'risk' ? 'sm' : 'xl'"
      @close="drawer = undefined">
      <Dl302DeploymentStep v-if="drawer === 'proxy'" v-model="deployment" v-model:trusted-text="trustedCidrsText"
        :state="workbench" :trusted="parseTrustedCidrsInput()" @trust="confirmProxy" />
      <section v-else-if="drawer === 'jobs'" class="space-y-3 text-xs" :aria-busy="jobsBusy">
        <div class="flex flex-wrap items-center gap-2">
          <strong class="mr-auto">待处理 {{ jobs?.summary.pending ?? '—' }} · 已暂停 {{ jobs?.summary.blocked ?? 0 }} · 执行中 {{ jobs?.summary.running ?? '—' }} · 已完成 {{ jobs?.summary.completed ?? '—' }} · 失败 {{ jobs?.summary.failed ?? '—' }}</strong>
          <select v-model="priority" aria-label="复制优先级" class="rounded-lg border bg-card p-2" :disabled="jobsBusy" @change="loadJobs()">
            <option v-for="(label, key) in jobPriorities" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="jobState" aria-label="复制状态" class="rounded-lg border bg-card p-2" :disabled="jobsBusy" @change="loadJobs()">
            <option v-for="(label, key) in jobStates" :key="key" :value="key">{{ label }}</option>
          </select>
          <Button size="sm" variant="outline" :disabled="jobsBusy" @click="loadJobs(jobs?.page)">刷新列表</Button>
          <Button size="sm" :disabled="jobsBusy || locked" @click="loadJobs(1, 'run-once')">立即执行一批</Button>
        </div>
        <p v-if="jobsFailed" role="alert">暂时无法更新任务，请刷新列表。</p>
        <p v-else-if="!jobs?.items.length">{{ jobsBusy ? '正在加载…' : '暂无符合条件的复制或核对任务' }}</p>
        <div v-else class="max-h-80 overflow-y-auto">
          <div v-for="job in jobs.items" :key="job.id" class="flex flex-wrap items-center gap-3 border-t py-2">
            <strong>{{ replicaJobTypes[job.priority] || '后台复制' }} · {{ normalizeDriveLabel(job.drive_type) }}</strong>
            <span>{{ job.source_account_name || '未知账号' }} → {{ job.target_account_name || '等待绑定' }}</span>
            <span class="min-w-32 flex-1 truncate" :title="job.rel_path">{{ job.file_name || job.rel_path || '影片名称未知' }}</span>
            <span>{{ jobLabels[job.state] || '执行中' }} · 重试 {{ Math.max(0, job.attempts - 1) }} 次</span>
            <span class="text-muted-foreground">{{ parseServerDate(job.updated_at)?.toLocaleString() }}</span>
            <Button v-if="['failed', 'cancelled', 'blocked'].includes(job.state)" variant="outline" size="sm" :disabled="jobsBusy || locked" @click="loadJobs(1, 'retry', job.id)">重试</Button>
            <Button v-if="['queued', 'discovered', 'blocked'].includes(job.state)" variant="outline" size="sm" :disabled="jobsBusy || locked" @click="loadJobs(1, 'cancel', job.id)">取消</Button>
            <span v-if="replicaJobReason(job)"
              data-testid="workbench-job-error" class="w-full text-[11px] text-amber-700 dark:text-amber-300">原因：{{ replicaJobReason(job) }}</span>
          </div>
        </div>
        <div v-if="jobs && jobs.total > jobs.page_size" class="flex items-center justify-end gap-2">
          <Button variant="outline" size="sm" :disabled="jobsBusy || jobs.page <= 1" @click="loadJobs(jobs.page - 1)">上一页</Button>
          {{ jobs.page }} / {{ Math.ceil(jobs.total / jobs.page_size) }}
          <Button variant="outline" size="sm" :disabled="jobsBusy || jobs.page * jobs.page_size >= jobs.total" @click="loadJobs(jobs.page + 1)">下一页</Button>
        </div>
      </section>
      <Dl302ReplicaCleanupCard v-else-if="drawer === 'cleanup'"
        v-model:trigger="globalDraft.replica_disk_trigger_pct"
        v-model:hot-threshold="globalDraft.replica_hot_play_threshold"
        :cleaning="cleaningReplicas" :locked="busy || stale || isDirty" @clean="handleTriggerReplicaCleanup"
      />
      <div v-else-if="drawer === 'risk'" class="flex flex-wrap items-center justify-between gap-3 text-xs">
        <p v-if="riskLoading">正在读取告警设置…</p>
        <p v-else-if="risk">
          <b>主动告警{{ risk.enabled ? '已开启' : '已关闭' }}</b> · 起播失败率达到 {{ risk.failure_rate_pct }}%（至少 {{ risk.failure_min_samples }} 次）· 通知间隔 {{ risk.cooldown_seconds }} 秒
        </p>
        <p v-else>暂时无法读取告警设置。</p>
        <div class="flex items-center gap-3">
          <a href="/settings?section=notifications" target="_blank" rel="noopener" class="font-semibold underline underline-offset-4">设置风控告警与通知渠道 ↗</a>
        </div>
      </div>
      <div v-else-if="drawer === 'advanced-engine'" class="space-y-4">
        <Dl302RoutingAdvanced :model-value="globalDraft" :allow-proxy="allowProxy"
          @update:model-value="Object.assign(globalDraft, $event)" />
        <p v-if="isDirty || stale" class="text-xs text-amber-700 dark:text-amber-300">请先保存或放弃修改，再应用播放建议。</p>
        <Dl302DriveTuningCard :locked="busy || stale || isDirty" @applied="refreshStatus()" />
      </div>
      <template #footer>
        <template v-if="drawer === 'proxy' || drawer === 'advanced-engine' || drawer === 'cleanup'">
          <span v-if="changeCount" class="text-xs text-muted-foreground">{{ changeCount }} 项未保存</span>
          <Button size="sm" @click="drawer = undefined">完成（回主栏保存）</Button>
        </template>
        <Button v-else size="sm" variant="outline" @click="drawer = undefined">关闭</Button>
      </template>
    </BaseModal>

    <Dl302AccountTuningModal v-if="tuningTarget" :state="state" :acc="tuningTarget" />

    <BaseModal v-if="roleModalOpen && roleTarget" open z-class="z-[85]" content-class="!max-h-[85dvh]"
      :title="'修改账号角色 · ' + roleTarget.name" size="sm" body-class="space-y-4 p-4" @close="closeRoleModal">
      <div class="space-y-3 text-xs">
        <label class="block space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">目标角色</span>
          <select
            v-model="roleDraft.ui_role"
            data-testid="workbench-role-select"
            class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="primary">主存号</option>
            <option value="sub_player" :disabled="!roleTargetSupportsMultiRole">
              {{ roleTargetSupportsMultiRole ? '播放子号' : '播放子号（当前网盘暂不支持）' }}
            </option>
          </select>
        </label>

        <p class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-2.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          {{ ROLE_DESCRIPTIONS[roleDraft.ui_role] }}
        </p>

        <!-- 调整主存号时可同时设置保护策略 -->
        <div v-if="roleDraft.ui_role === 'primary' && roleTargetSupportsMultiRole" class="space-y-1.5">
          <label class="block space-y-1">
            <span class="font-medium text-[hsl(var(--foreground))]">主号保护策略</span>
            <select
              v-model="roleDraft.master_playback_policy"
              data-testid="workbench-role-master-policy"
              class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
            >
              <option value="inherit">继承全局默认</option>
              <option value="master_fallback_only">优先子号，主号接手（推荐）</option>
              <option value="master_active">主号正常参与播放（与子号一起分流）</option>
              <option value="master_storage_only">只存片，不播放</option>
            </select>
          </label>
          <div
            v-if="roleStorageOnlyBlocked"
            data-testid="workbench-role-storage-only-guard"
            class="space-y-2 rounded-xl border border-amber-500/35 bg-amber-500/10 p-2.5 text-[11px] leading-relaxed text-amber-700 dark:text-amber-300"
          >
            <p v-if="roleTargetUnboundSameDrivePeers.length > 0">
              「{{ roleTarget.name }}」还没有播放子号，其他网盘也没有可用的备份。开启「只存片，不播放」后将无法播放。账号「{{ roleTargetUnboundSameDrivePeers.map((a) => a.name).join('、') }}」目前还是常规号，请先将其改为「播放子号」并绑定到「{{ roleTarget.name }}」。
            </p>
            <p v-else>
              「{{ roleTarget.name }}」没有可用的播放子号，其他网盘也没有可用的备份。请先绑定同一网盘的播放子号，或在其他网盘备份影片，否则开启「只存片，不播放」后将无法播放。
            </p>
            <div v-if="roleTargetUnboundSameDrivePeers.length > 0" class="flex flex-wrap gap-1.5">
              <button
                v-for="peer in roleTargetUnboundSameDrivePeers.slice(0, 3)"
                :key="peer.id"
                type="button"
                data-testid="workbench-role-jump-bind-sub"
                class="inline-flex items-center rounded-lg border border-amber-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 py-1 text-[11px] font-medium text-amber-800 transition hover:bg-amber-500/15 dark:text-amber-200 cursor-pointer"
                @click="switchRoleModalToBindSub(peer)"
              >
                去把「{{ peer.name }}」设为播放子号 →
              </button>
            </div>
          </div>
        </div>

        <div v-if="roleDraft.ui_role === 'sub_player'" class="space-y-1.5">
          <div class="flex items-center justify-between gap-2">
            <span class="font-medium text-[hsl(var(--foreground))]">绑定同盘主号（可多选）</span>
            <span
              v-if="roleDraft.master_account_ids.length > 1"
              class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
            >
              已选择 {{ roleDraft.master_account_ids.length }} 个主号
            </span>
          </div>
          <SubPlayerBindingHint />
          <div v-if="sameDriveMasters.length" class="max-h-40 space-y-1.5 overflow-y-auto rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-2">
            <label
              v-for="m in sameDriveMasters"
              :key="m.id"
              class="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs transition hover:bg-[hsl(var(--muted)/0.45)] cursor-pointer"
            >
              <span class="flex items-center gap-2 min-w-0">
                <input
                  type="checkbox"
                  :checked="roleDraft.master_account_ids.includes(m.id)"
                  class="h-3.5 w-3.5 accent-amber-500"
                  @change="toggleRoleMasterId(m.id)"
                />
                <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ m.name }}</span>
              </span>
              <span class="shrink-0 text-[10.5px] text-[hsl(var(--muted-foreground))]">
                {{ m.account_role === 'master' ? '主存号' : '常规号 · 绑定即启用分流' }}
              </span>
            </label>
          </div>
          <p v-else class="rounded-lg border border-dashed border-[hsl(var(--border))] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
            当前网盘暂无其他已启用的主存号可绑定。
          </p>
        </div>

        <p
          v-if="roleDraft.ui_role === 'sub_player'"
          class="rounded-xl border border-amber-500/30 bg-amber-500/10 p-2.5 text-[11px] text-amber-700 dark:text-amber-300"
        >
          转为播放子号会清除转存、扫描和整理目录设置，停止为该账号生成播放文件。
        </p>

        <p v-if="roleDraft.ui_role === 'primary'" class="text-[11px] text-muted-foreground">其他网盘有同一部影片时，系统会核对内容，再按「换其他网盘播放」的设置选择网盘。</p>
      </div>
      <div class="space-y-1 rounded-xl bg-[hsl(var(--muted)/0.5)] p-3 text-xs leading-relaxed" data-testid="role-diff">
        <strong>确认后立即保存</strong>
        <p>账号角色　{{ ROLE_LABELS[roleTarget.account_role] }} → {{ ROLE_LABELS[nextRole] }}</p>
        <p>绑定主号　{{ getBoundMasterNames(roleTarget).join('、') || '无' }} → {{ nextMasterNames }}</p>
        <p>主号保护　{{ protectionLabel(roleTarget.account_role, roleTarget.master_playback_policy) }} → {{ protectionLabel(nextRole, roleDraft.master_playback_policy) }}</p>
        <p v-if="coldMiss[roleTarget.id] && (nextRole !== 'master' || (roleDraft.master_playback_policy === 'inherit' ? workbench?.global_policy.default_master_policy : roleDraft.master_playback_policy) !== 'master_storage_only')">主号恢复参与播放后，临时播放开关会关闭。</p>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" :disabled="roleSaving" @click="closeRoleModal">取消</Button>
        <Button size="sm" data-testid="workbench-role-confirm-btn" :disabled="locked || roleStorageOnlyBlocked || (nextRole === 'sub_player' && !roleDraft.master_account_ids.length)" @click="handleConfirmRoleChange">
          {{ roleConfirmButtonLabel }}
        </Button>
      </template>
    </BaseModal>

    <BaseModal v-if="leaseDetailTarget" open z-class="z-[90]" content-class="!max-h-[85dvh]"
      :title="'观看地址与冷却明细 · ' + leaseDetailTarget.name" size="sm" body-class="space-y-4 p-4" @close="closeLeaseDetailModal">
      <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
        {{ normalizeDriveLabel(leaseDetailTarget.drive_type) }} · 在线 {{ leaseDetailTarget.active_strict_leases }} · 冷却 {{ leaseDetailTarget.cooldown_leases_count || 0 }}
      </p>
      <div class="space-y-3 text-xs">
        <section class="space-y-1.5">
          <h3 class="font-medium text-foreground">近 30 分钟实际请求播放的客户端地址（IP）</h3>
          <ul v-if="leaseDetailTarget.recent_viewer_ips?.length" class="space-y-1.5">
            <li v-for="item in leaseDetailTarget.recent_viewer_ips" :key="item.client_ip"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border bg-background px-3 py-2 tabular-nums">
              <span class="min-w-0 break-all font-mono text-foreground">{{ item.client_ip }}</span>
              <span class="shrink-0 text-muted-foreground">
                请求 {{ item.request_count }} 次 · {{ item.seconds_ago < 60 ? '刚刚' : Math.floor(item.seconds_ago / 60) + ' 分钟前' }}
              </span>
            </li>
          </ul>
          <p v-else class="rounded-xl border border-dashed px-3 py-2 text-muted-foreground">近 30 分钟内暂无客户端请求此账号。</p>
        </section>
        <div class="space-y-1.5">
          <div class="font-medium text-[hsl(var(--foreground))]">当前观看地址（IP）</div>
          <div v-if="leaseDetailTarget.active_leases?.length" class="space-y-1.5">
            <div
              v-for="(item, i) in leaseDetailTarget.active_leases"
              :key="`act-${i}`"
              class="flex items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2"
            >
              <span class="min-w-0 break-all font-mono text-xs text-[hsl(var(--foreground))]">{{ item.client_ip }}</span>
              <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10.5px] font-medium text-emerald-700 dark:text-emerald-300">
                剩 {{ formatDurationCompact(item.expires_in_sec) }}
              </span>
            </div>
          </div>
          <p v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
            {{ leaseDetailTarget.active_strict_leases ? '暂时无法获取观看地址。' : '当前没有正在使用的观看地址。' }}
          </p>
        </div>

        <div class="space-y-1.5">
          <div class="font-medium text-[hsl(var(--foreground))]">更换观看地址的等待记录</div>
          <div v-if="leaseDetailTarget.cooldown_leases?.length" class="space-y-1.5">
            <div
              v-for="(item, i) in leaseDetailTarget.cooldown_leases"
              :key="`cd-${i}`"
              class="flex items-center justify-between gap-2 rounded-xl border border-sky-500/30 bg-sky-500/10 px-3 py-2"
            >
              <div class="min-w-0">
                <div class="break-all font-mono text-xs text-[hsl(var(--foreground))]">{{ item.client_ip }}</div>
                <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">网段 {{ item.subnet }}</div>
              </div>
              <span class="shrink-0 rounded-full bg-sky-500/20 px-2 py-0.5 text-[10.5px] font-medium text-sky-700 dark:text-sky-300">
                冷却剩 {{ formatDurationCompact(item.cooldown_remaining_sec) }}
              </span>
            </div>
          </div>
          <p v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
            {{ leaseDetailTarget.cooldown_leases_count || leaseDetailTarget.ip_history_count ? '暂时无法获取历史观看地址。' : '当前无更换观看地址的等待记录。' }}
          </p>
        </div>
      </div>

      <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">{{ releaseHint }}</p>
      <p v-if="isDirty || stale" class="text-xs text-amber-600">请先保存或放弃修改，再清除观看地址记录。</p>
      <template #footer>
        <Button
          variant="outline"
          size="sm"
          :disabled="locked"
          @click="handleReleaseAccountLeases(leaseDetailTarget)"
        >
          <Unlock class="mr-1.5 h-3.5 w-3.5" />
          {{ releasingAccountId === leaseDetailTarget.id ? '清空中…' : '清除本号观看地址记录' }}
        </Button>
        <Button size="sm" @click="closeLeaseDetailModal">关闭</Button>
      </template>
    </BaseModal>

    <BaseModal v-if="simModalOpen" open z-class="z-[85]" content-class="!max-h-[85dvh]" title="模拟预演"
      subtitle="用当前账号设置和在线记录估算分流，不访问网盘。部署环境和中转权限以已保存规则为准。"
      @close="closeSimModal">
      <div data-testid="workbench-simulate-modal" class="space-y-4">
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
          <label class="space-y-1">
            <span class="font-medium text-[hsl(var(--foreground))]">目标播放网盘</span>
            <select
              v-model="simDraft.drive_type"
              class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
            >
              <option v-for="d in availableSimDrives" :key="d.value" :value="d.value">{{ d.label }}</option>
            </select>
          </label>
          <label class="space-y-1">
            <span class="font-medium text-[hsl(var(--foreground))]">测试影片相对路径（可选）</span>
            <Input
              v-model="simDraft.sample_path"
              placeholder="如 /剧集/某片/S01E01.mkv（留空通用预演）"
              class="h-9 text-xs"
            />
          </label>
          <label class="space-y-1 sm:col-span-2">
            <div class="flex flex-wrap items-center justify-between gap-1.5">
              <span class="font-medium text-[hsl(var(--foreground))]">模拟观看地址（IP，每行 1 个，按顺序预演，最多 5 个）</span>
              <div class="flex flex-wrap gap-1">
                <button type="button" class="rounded border border-[hsl(var(--border))] px-1.5 py-0.5 text-[10px] hover:bg-[hsl(var(--muted))] cursor-pointer" @click="applySimPreset('cross_province')">
                  两地观看
                </button>
                <button type="button" class="rounded border border-[hsl(var(--border))] px-1.5 py-0.5 text-[10px] hover:bg-[hsl(var(--muted))] cursor-pointer" @click="applySimPreset('same_lan')">
                  同宽带双设备
                </button>
                <button type="button" class="rounded border border-[hsl(var(--border))] px-1.5 py-0.5 text-[10px] hover:bg-[hsl(var(--muted))] cursor-pointer" @click="applySimPreset('intranet_wan')">
                  内网 + 外网
                </button>
              </div>
            </div>
            <textarea
              v-model="simDraft.client_ips_text"
              rows="2"
              class="w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-2 font-mono text-xs"
            />
          </label>
        </div>

        <div class="flex justify-end gap-2">
          <Button variant="outline" size="sm" :disabled="simLoading" @click="closeSimModal">关闭</Button>
          <Button size="sm" data-testid="workbench-simulate-run-btn" :disabled="simLoading" @click="handleRunSimulate">
            <Play class="mr-1.5 h-3.5 w-3.5" />
            {{ simLoading ? '预演中…' : '开始预演' }}
          </Button>
        </div>

        <div v-if="simResult" class="space-y-2.5 border-t border-[hsl(var(--border))] pt-3 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>预演结果（{{ simResult.results.length }} 位观众 · 多号分流方式：{{ ROUTE_STRATEGY_LABELS[simResult.route_strategy] || '未知' }} · 换其他网盘播放：{{ crossDriveLabels[simResult.cross_drive_offload_mode] || '未知' }}）</span>
            <span v-if="simResult.sample_path">目录中找到 {{ simResult.sample_path_lsdir_matches }} 份 · 其他网盘有同片 {{ simResult.sample_path_replica_matches }} 份</span>
          </div>
          <div
            v-for="(item, idx) in simResult.results"
            :key="`sim-${idx}`"
            class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-3 space-y-1.5"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] font-semibold text-[hsl(var(--foreground))]">
                  #{{ idx + 1 }} {{ item.client_ip }}
                </span>
                <span class="text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ item.network_zone === 'intranet' ? '内网' : '外网' }}</span>
              </div>
              <span
                class="rounded-full px-2 py-0.5 text-[10.5px] font-semibold"
                :class="
                  item.decision === 'redirect_302'
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : item.decision === 'cross_drive_offload' || item.decision === 'proxy_always'
                      ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                      : 'bg-rose-500/15 text-rose-600 dark:text-rose-400'
                "
              >
                {{
                  item.decision === 'redirect_302'
                    ? `直连网盘播放 → ${item.selected_account_name}`
                    : item.decision === 'proxy_always'
                      ? `始终走服务器中转 → ${item.selected_account_name}`
                      : item.decision === 'cross_drive_offload'
                        ? `换其他网盘播放 → ${item.selected_account_name} (${normalizeDriveLabel(item.selected_drive_type)})`
                        : '已拦截（账号忙、未开启中转或冷却中）'
                }}
              </span>
            </div>
            <ul class="space-y-0.5 pl-3 text-[11px] text-[hsl(var(--muted-foreground))] list-disc">
              <li v-for="(step, sIdx) in item.reason_steps" :key="sIdx">{{ routingMessage(simulationNote(step), '此步骤暂无详细说明。') }}</li>
            </ul>
          </div>
        </div>
      </div>
    </BaseModal>
  </div>
</template>

<style scoped>
.cockpit {
  --gold: #E5B869;
  --panel: #fffefa;
  --ink-gold: #895d11;
  --rim: rgb(181 132 40 / 45%);
  --wash: rgb(229 184 105 / 15%);
  --shade: 0 12px 32px rgb(42 34 20 / 5%);
}
.dark .cockpit {
  --panel: #10131a;
  --ink-gold: #E5B869;
  --rim: rgb(229 184 105 / 42%);
  --shade: 0 14px 36px rgb(0 0 0 / 23%);
}
.cockpit :deep(.cockpit-card) {
  background: var(--panel);
  border: 1px solid hsl(var(--border));
  box-shadow: var(--shade);
  border-radius: 22px;
  padding: clamp(14px, 1.3vw, 20px);
  min-width: 0;
}
.gold-save {
  background: linear-gradient(130deg, var(--gold), #cd983e);
  color: #1c1914;
}
</style>
