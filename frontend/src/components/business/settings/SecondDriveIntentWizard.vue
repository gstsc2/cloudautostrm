<script setup lang="ts">
import { computed } from 'vue'
import { Flame, HardDrive, ShieldCheck, Sparkles } from 'lucide-vue-next'
import type { DriveAccountItem } from '@/types/extensions'
import { getDriveTypeLabel } from '@/utils/driveType'

export type SecondDriveIntentKind =
  | 'same_sub_player'
  | 'same_standalone'
  | 'cross_primary'
  | 'cross_cas_backup'

export interface SecondDriveIntentChoice {
  kind: SecondDriveIntentKind
  promoteMasterAccountId?: number | null
  inheritCloud189FamilyId?: string | null
}

const RAPID_CAS_DRIVES = new Set(['123pan', 'cloud189', 'cloud139', '115'])

const props = defineProps<{
  driveType: string
  existingAccounts: DriveAccountItem[]
  selectedIntent: SecondDriveIntentKind | null
}>()

const emit = defineEmits<{
  select: [choice: SecondDriveIntentChoice]
}>()

const normalizedDrive = computed(() => String(props.driveType || '').trim().toLowerCase())

const enabledExistingAccounts = computed(() =>
  (props.existingAccounts || []).filter((a) => Boolean(a?.enabled)),
)

const sameDrivePrimaryCandidate = computed<DriveAccountItem | null>(() => {
  const dt = normalizedDrive.value
  if (!dt) return null
  const cands = enabledExistingAccounts.value.filter(
    (a) => {
      if (String(a.drive_type || '').trim().toLowerCase() !== dt) return false
      const r = String(a.account_role || 'standalone').trim().toLowerCase()
      return r !== 'sub_player' && r !== 'cas_backup'
    },
  )
  // 优先复用已有 master，其次取同盘首个启用 standalone
  return (
    cands.find((a) => String(a.account_role || '').toLowerCase() === 'master')
    || cands[0]
    || null
  )
})

const sameDriveCandidateFamilyId = computed(() => {
  const cand = sameDrivePrimaryCandidate.value
  if (!cand || normalizedDrive.value !== 'cloud189') return ''
  const cfg = cand.config || {}
  return String(cfg.family_id || cfg.familyId || '').trim()
})

const hasCrossDriveExisting = computed(
  () => enabledExistingAccounts.value.length > 0 && !sameDrivePrimaryCandidate.value,
)

const supportsRapidCasBackup = computed(() => RAPID_CAS_DRIVES.has(normalizedDrive.value))

const isVisible = computed(
  () => Boolean(normalizedDrive.value) && (Boolean(sameDrivePrimaryCandidate.value) || hasCrossDriveExisting.value),
)

function choose(kind: SecondDriveIntentKind) {
  if (kind === 'same_sub_player' && sameDrivePrimaryCandidate.value) {
    emit('select', {
      kind,
      promoteMasterAccountId: sameDrivePrimaryCandidate.value.id,
      inheritCloud189FamilyId: sameDriveCandidateFamilyId.value || null,
    })
    return
  }
  emit('select', { kind, promoteMasterAccountId: null, inheritCloud189FamilyId: null })
}
</script>

<template>
  <div
    v-if="isVisible"
    data-testid="second-drive-intent-wizard"
    class="rounded-2xl border border-[hsl(var(--cinema-gold)/0.4)] bg-[hsl(var(--cinema-gold)/0.06)] p-3.5 space-y-2.5 text-xs"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
        <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--cinema-gold))]" />
        <span v-if="sameDrivePrimaryCandidate">
          检测到已有{{ getDriveTypeLabel(driveType) }}账号「{{ sameDrivePrimaryCandidate.name }}」，请选择新号用途
        </span>
        <span v-else>
          正在接入跨网盘新账号（{{ getDriveTypeLabel(driveType) }}），请选择它的角色定位
        </span>
      </div>
    </div>

    <!-- 同盘第 2+ 账号意图卡 -->
    <div v-if="sameDrivePrimaryCandidate" class="grid gap-2.5 sm:grid-cols-2">
      <button
        type="button"
        data-testid="intent-same-sub-player"
        class="rounded-xl border p-3 text-left transition cursor-pointer space-y-1"
        :class="
          selectedIntent === 'same_sub_player'
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] ring-1 ring-[hsl(var(--primary)/0.35)]'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.4)]'
        "
        @click="choose('same_sub_player')"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <Flame class="h-3.5 w-3.5 shrink-0 text-amber-500" />
          <span>推荐 · 播放分流子号</span>
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          主号专注存片，新号分担 302 播放流量防限速；保存后自动关联原主号，<strong>不改动现有 .strm、Emby 无需重扫</strong>。
        </p>
        <p
          v-if="normalizedDrive === 'cloud189' && !sameDriveCandidateFamilyId"
          class="text-[10.5px] text-amber-700 dark:text-amber-300"
        >
          提示：原主号暂未绑定家庭空间 ID，将先以个人空间保存，保存后可按需绑定共享家庭空间。
        </p>
      </button>

      <button
        type="button"
        data-testid="intent-same-standalone"
        class="rounded-xl border p-3 text-left transition cursor-pointer space-y-1"
        :class="
          selectedIntent === 'same_standalone'
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] ring-1 ring-[hsl(var(--primary)/0.35)]'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.4)]'
        "
        @click="choose('same_standalone')"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <HardDrive class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
          <span>第 2 个常规 / 主存盘</span>
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          作为新的常规 / 主存盘单独管理影视目录与 STRM，适合按类型分区存片，后续也可随时挂播放子号。
        </p>
      </button>
    </div>

    <!-- 跨网盘异构账号意图卡 -->
    <div v-else class="grid gap-2.5 sm:grid-cols-2">
      <button
        type="button"
        data-testid="intent-cross-primary"
        class="rounded-xl border p-3 text-left transition cursor-pointer space-y-1"
        :class="
          selectedIntent === 'cross_primary'
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] ring-1 ring-[hsl(var(--primary)/0.35)]'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.4)]'
        "
        @click="choose('cross_primary')"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <HardDrive class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
          <span>跨盘追剧与存片新主力</span>
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          作为独立新主力盘承接对应网盘的分享链接追剧与存片，保存后可一键生成专属 STRM 目录。
        </p>
      </button>

      <button
        v-if="supportsRapidCasBackup"
        type="button"
        data-testid="intent-cross-cas-backup"
        class="rounded-xl border p-3 text-left transition cursor-pointer space-y-1"
        :class="
          selectedIntent === 'cross_cas_backup'
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] ring-1 ring-[hsl(var(--primary)/0.35)]'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.4)]'
        "
        @click="choose('cross_cas_backup')"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 shrink-0 text-emerald-500" />
          <span>零流量秒传灾备盘</span>
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          仅存其他盘的秒传灾备副本并自动顶班播放，不参与订阅追剧、监控整理，也不生成 STRM
        </p>
      </button>
    </div>
  </div>
</template>
