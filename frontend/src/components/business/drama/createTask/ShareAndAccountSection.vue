<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { X, FolderOpen, ArrowUp, ArrowDown, Sparkles, Loader2 } from 'lucide-vue-next'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { getDriveTypeLabel } from '@/utils/driveType'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  activeAccounts,
  state,
  preferredAccountPicker,
  effectiveDriveOrderPills,
  savepathCandidates,
  savepathFallbackReason,
  availablePreferredAccounts,
  accountDriveType,
  addPreferredAccount,
  movePreferredAccount,
  removePreferredAccount,
  normalizeSavepath,
  applySavepathCandidate,
  triggerAutoFillSavepath,
  recommendingSavepath,
  openPathBrowser,
} = useCreateTaskFormContext()

const topology = useDriveTopologyMode()
const accountAdvancedExpanded = ref(false)

const isDanglingAccountChoice = computed(() => {
  const chosen = String(state.account_choice || '').trim()
  if (!chosen || chosen === '__AUTO__') return false
  return !activeAccounts.value.some((acc) => acc.name === chosen)
})

const isSingleDriveCollapsedAccount = computed(
  () =>
    topology.isReady.value
    && topology.mode.value === 'single'
    && state.account_choice === '__AUTO__'
    && state.preferred_accounts.length === 0
    && !isDanglingAccountChoice.value
    && !accountAdvancedExpanded.value,
)
</script>

<template>
  <!-- ===== 账号选择与保存路径 ===== -->
  <section class="space-y-4 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] p-3.5">
    <h3 class="section-heading !mb-0">
      账号选择与保存路径
    </h3>

    <!-- 单盘极简态：仅对账号选择区做单盘极简折叠（UNI-INV-2 防藏死） -->
    <div
      v-if="isSingleDriveCollapsedAccount && topology.singleStorageAccount.value"
      data-testid="single-drive-account-bar"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 text-xs"
    >
      <span class="text-[hsl(var(--foreground))]">
        落盘网盘：自动匹配（当前：<strong>{{ topology.singleStorageAccount.value.name }}</strong> · {{ getDriveTypeLabel(topology.singleStorageAccount.value.drive_type) }}）
      </span>
      <button
        type="button"
        class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
        @click="accountAdvancedExpanded = true"
      >
        高级指定
      </button>
    </div>

    <div v-else class="space-y-2">
      <div
        v-if="isDanglingAccountChoice"
        data-testid="dangling-account-warning"
        class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
      >
        原指定账号「{{ state.account_choice }}」已删除、已停用或已设为纯秒传灾备盘，建议切回「自动选择」或改选下方可用网盘账号。
      </div>
      <label class="block text-sm font-medium text-[hsl(var(--foreground))]">账号选择</label>
      <select v-model="state.account_choice" class="field-input">
        <option value="__AUTO__">自动选择（按全局网盘优先级或下方队列匹配）</option>
        <option v-for="acc in activeAccounts" :key="acc.name" :value="acc.name">
          {{ acc.name }}（{{ getDriveTypeLabel(acc.drive_type) }}）
        </option>
      </select>

      <!-- v3.3.1 (ROI-1): 自动选择时 0ms 渲染当前生效的全局网盘顺位胶囊 -->
      <div
        v-if="state.account_choice === '__AUTO__' && state.preferred_accounts.length === 0 && effectiveDriveOrderPills.length > 0"
        class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-2.5 py-2 space-y-1.5"
      >
        <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
          当前自动生效顺位（继承网盘账号优先级）：
        </div>
        <div class="flex flex-wrap items-center gap-1.5">
          <template v-for="(pill, idx) in effectiveDriveOrderPills" :key="pill.key">
            <span
              class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium"
              :class="
                pill.driveType === 'magnet'
                  ? 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                  : 'border-[hsl(var(--primary)/0.3)] bg-[hsl(var(--primary)/0.08)] text-[hsl(var(--foreground))]'
              "
              :title="pill.accountName ? `账号：${pill.accountName}` : pill.label"
            >
              <span class="text-[10px] opacity-70">#{{ idx + 1 }}</span>
              <span>{{ pill.label }}</span>
            </span>
            <span v-if="idx < effectiveDriveOrderPills.length - 1" class="text-[10px] text-[hsl(var(--muted-foreground))]">→</span>
          </template>
        </div>
      </div>

      <!-- 多网盘优先队列（可选覆盖全局顺位） -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-2.5 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-xs font-medium text-[hsl(var(--foreground))]">
            单任务覆盖优先账号（可选）
          </span>
          <div v-if="availablePreferredAccounts.length > 0" class="flex items-center gap-1.5">
            <select
              v-model="preferredAccountPicker"
              class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
              @change="addPreferredAccount()"
            >
              <option value="">+ 添加优先账号...</option>
              <option v-for="acc in availablePreferredAccounts" :key="acc.name" :value="acc.name">
                {{ acc.name }}（{{ getDriveTypeLabel(acc.drive_type) }}）
              </option>
            </select>
          </div>
        </div>
        <div v-if="state.preferred_accounts.length > 0" class="space-y-1.5">
          <div
            v-for="(accName, idx) in state.preferred_accounts"
            :key="accName"
            class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs"
          >
            <div class="flex min-w-0 items-center gap-2">
              <span class="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
                #{{ idx + 1 }}
              </span>
              <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ accName }}</span>
              <span v-if="accountDriveType(accName)" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                {{ getDriveTypeLabel(accountDriveType(accName)) }}
              </span>
            </div>
            <div class="flex shrink-0 items-center gap-0.5">
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                :disabled="idx === 0"
                title="上移优先级"
                @click="movePreferredAccount(idx, -1)"
              >
                <ArrowUp class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                :disabled="idx === state.preferred_accounts.length - 1"
                title="下移优先级"
                @click="movePreferredAccount(idx, 1)"
              >
                <ArrowDown class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-red-500/15 hover:text-red-500 cursor-pointer"
                title="移除"
                @click="removePreferredAccount(idx)"
              >
                <X class="h-3 w-3" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 保存路径 -->
    <div>
      <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">
        保存路径 <span class="text-red-500">*</span>
      </label>
      <div class="flex gap-2">
        <Input v-model="state.savepath" placeholder="网盘保存路径，如 /转存目录/作品名(年份)" class="flex-1" />
        <Button
          v-if="state.tmdb_id || state.taskname.trim()"
          type="button"
          variant="outline"
          size="sm"
          :disabled="recommendingSavepath"
          title="根据账号默认目录 / 监控源与 TMDB 分类重新推荐保存路径"
          @click="triggerAutoFillSavepath(true)"
        >
          <Loader2 v-if="recommendingSavepath" class="h-3.5 w-3.5 mr-1 animate-spin text-amber-500" />
          <Sparkles v-else class="h-3.5 w-3.5 mr-1 text-amber-500" />
          {{ recommendingSavepath ? '推荐中...' : '推荐路径' }}
        </Button>
        <Button type="button" variant="outline" size="sm" @click="openPathBrowser">
          <FolderOpen class="h-4 w-4 mr-1" />
          浏览
        </Button>
      </div>
      <div
        v-if="savepathCandidates.transfer || savepathCandidates.library"
        class="mt-2 flex flex-wrap gap-1.5"
      >
        <button
          v-if="savepathCandidates.transfer"
          type="button"
          class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
          :class="
            normalizeSavepath(state.savepath) === savepathCandidates.transfer.path
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
          "
          :title="`来源：${savepathCandidates.transfer.source}（点击切换并记住偏好）`"
          @click="applySavepathCandidate('transfer', true)"
        >
          <span class="shrink-0">📥 落转存目录</span>
          <span class="truncate font-mono opacity-85">{{ savepathCandidates.transfer.path }}</span>
          <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
            {{ savepathCandidates.transfer.source }}
          </span>
        </button>
        <button
          v-if="savepathCandidates.library"
          type="button"
          class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
          :class="
            normalizeSavepath(state.savepath) === savepathCandidates.library.path
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
          "
          :title="`来源：${savepathCandidates.library.source}（首选直达媒体库；若未识别 TMDB 或未命中分类规则将自动回退转存目录，不改偏好）`"
          @click="applySavepathCandidate('library', true)"
        >
          <span class="shrink-0">🎬 直达媒体库（首选）</span>
          <span class="truncate font-mono opacity-85">{{ savepathCandidates.library.path }}</span>
          <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
            {{ savepathCandidates.library.source }}
          </span>
        </button>
      </div>
      <p
        v-if="savepathFallbackReason"
        data-testid="savepath-direct-fallback-note"
        class="mt-1.5 rounded-lg border border-amber-500/30 bg-amber-500/8 px-2.5 py-1.5 text-[11px] leading-relaxed text-amber-800 dark:text-amber-300"
      >
        {{ savepathFallbackReason }}
      </p>
    </div>
  </section>
</template>
