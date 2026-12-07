<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ChevronDown, ChevronRight, Clock, Eye, Pause, Play, RefreshCw } from 'lucide-vue-next'
import { useDl302Context } from './useDl302State'

const props = withDefaults(
  defineProps<{
    showControls?: boolean
  }>(),
  { showControls: true },
)

const {
  canWrite,
  strmSyncAccountId,
  strmSyncAccounts,
  savingSidecarPrefs,
  saveSidecarPrefs,
  mirroringSidecars,
  stoppingSidecars,
  sidecarMirrorMaxFiles,
  sidecarMirrorCategories,
  sidecarMirrorOverwriteExisting,
  toggleSidecarCategory,
  sidecarMirrorStatus,
  lastSidecarMirrorResult,
  clearSidecarMirrorResult,
  handleMirrorSidecars,
  handleStopMirrorSidecars,
} = useDl302Context()

const selectedAccountScopeLabel = computed(() => {
  if (!strmSyncAccountId.value) return '全部启用网盘账号'
  const acc = strmSyncAccounts.value.find((a) => String(a.id) === String(strmSyncAccountId.value))
  return acc ? `${acc.name}（${acc.drive_type}）` : `账号 #${strmSyncAccountId.value}`
})

function handleMaxFilesCommit() {
  const clamped = Math.max(10, Math.min(2000, Math.round(Number(sidecarMirrorMaxFiles.value) || 200)))
  sidecarMirrorMaxFiles.value = clamped
  void saveSidecarPrefs({ strm_sidecar_max_files: clamped })
}

function handleOverwriteToggle(ev: Event) {
  const checked = Boolean((ev.target as HTMLInputElement | null)?.checked)
  void saveSidecarPrefs({ strm_sidecar_overwrite_existing: checked })
}

const sidecarErrorsOpen = ref(false)

const SIDECAR_CATEGORY_OPTIONS = [
  { key: 'subtitle' as const, label: '外挂字幕', hint: '.ass / .srt / .vtt / .sup' },
  { key: 'nfo' as const, label: 'NFO 元数据', hint: 'movie.nfo / tvshow.nfo' },
  { key: 'artwork' as const, label: '海报封面', hint: 'poster / fanart / 同名封面' },
]

function formatEta(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return ''
  const s = Math.max(1, Math.round(seconds))
  if (s < 60) return `预计剩余约 ${s} 秒`
  const mins = Math.floor(s / 60)
  const rem = s % 60
  return rem >= 5 ? `预计剩余约 ${mins} 分 ${rem} 秒` : `预计剩余约 ${mins} 分钟`
}

const sidecarProgress = computed(() => sidecarMirrorStatus.value?.progress || null)
const sidecarEtaLabel = computed(() => formatEta(sidecarProgress.value?.eta_seconds))
</script>

<template>
  <div v-if="props.showControls || sidecarMirrorStatus?.running || lastSidecarMirrorResult" class="space-y-3 text-xs">
    <div v-if="props.showControls" class="space-y-3">
      <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
        本机直连限速下载（115 约 1.2 秒/个，其余 0.6 秒/个；单账号连续失败 5 次自动熔断，单文件上限 20 MB）。
      </p>

      <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <div class="space-y-1.5">
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">镜像文件类型（同步与后台自动入库共用）</div>
          <div class="flex flex-wrap gap-1.5">
            <label
              v-for="opt in SIDECAR_CATEGORY_OPTIONS"
              :key="opt.key"
              class="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer select-none"
              :class="
                sidecarMirrorCategories.includes(opt.key)
                  ? 'border-[hsl(var(--primary)/0.55)] bg-[hsl(var(--primary)/0.08)] text-[hsl(var(--foreground))]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] text-[hsl(var(--muted-foreground))]'
              "
            >
              <input
                type="checkbox"
                class="rounded"
                :checked="sidecarMirrorCategories.includes(opt.key)"
                :disabled="!canWrite || mirroringSidecars || savingSidecarPrefs"
                @change="toggleSidecarCategory(opt.key)"
              />
              <span class="font-medium">{{ opt.label }}</span>
              <span class="text-[10px] opacity-75">{{ opt.hint }}</span>
            </label>
          </div>
        </div>
        <label class="block">
          <span class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单批最多镜像文件数（10–2000）</span>
          <Input
            v-model.number="sidecarMirrorMaxFiles"
            type="number"
            min="10"
            max="2000"
            step="50"
            class="h-8 text-xs"
            :disabled="!canWrite || mirroringSidecars || savingSidecarPrefs"
            @change="handleMaxFilesCommit"
          />
        </label>
      </div>

      <label class="inline-flex items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))] cursor-pointer select-none">
        <input
          :checked="sidecarMirrorOverwriteExisting"
          type="checkbox"
          class="rounded"
          :disabled="!canWrite || mirroringSidecars || savingSidecarPrefs"
          @change="handleOverwriteToggle"
        />
        <span>覆盖本地字节大小不一致的已有文件（默认不勾选，严格保护本地已迁移/已刮削的 NFO 与海报）</span>
      </label>

      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.5)] pt-2.5">
        <div class="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="!canWrite || mirroringSidecars || sidecarMirrorCategories.length === 0"
            @click="handleMirrorSidecars(true)"
          >
            <Eye class="mr-1 h-3.5 w-3.5" />
            {{ mirroringSidecars ? '预览中...' : '仅预览计划' }}
          </Button>
          <Button
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="!canWrite || mirroringSidecars || sidecarMirrorCategories.length === 0"
            @click="handleMirrorSidecars(false)"
          >
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="mirroringSidecars ? 'animate-spin' : ''" />
            {{ mirroringSidecars ? '后台镜像中...' : '仅补伴随（不重扫 .strm）' }}
          </Button>
          <Button
            v-if="sidecarMirrorStatus?.running"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
            :disabled="!canWrite || stoppingSidecars || sidecarMirrorStatus?.stop_requested"
            @click="handleStopMirrorSidecars"
          >
            <Pause class="mr-1 h-3 w-3" />
            {{ stoppingSidecars || sidecarMirrorStatus?.stop_requested ? '正在安全停止...' : '安全停止' }}
          </Button>
        </div>
        <span class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
          账号范围复用「同步参数」：{{ selectedAccountScopeLabel }}
        </span>
      </div>
    </div>

    <!-- 实时进度面板 -->
    <div
      v-if="sidecarMirrorStatus?.running"
      class="rounded-xl border border-sky-500/35 bg-sky-500/8 p-3 space-y-2.5"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <RefreshCw class="h-3.5 w-3.5 animate-spin text-sky-600 dark:text-sky-300 shrink-0" />
          <span class="text-xs font-medium text-[hsl(var(--foreground))]">
            {{ sidecarMirrorStatus.stop_requested ? '正在完成当前文件并安全停止…' : '后台正在直连限速镜像伴随文件' }}
          </span>
          <span
            v-if="sidecarEtaLabel"
            class="inline-flex items-center gap-1 rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300 tabular-nums"
          >
            <Clock class="h-3 w-3" />
            {{ sidecarEtaLabel }}
          </span>
        </div>
        <div class="flex items-center gap-2">
          <span class="font-mono text-xs font-semibold text-[hsl(var(--foreground))] tabular-nums">
            {{ sidecarProgress ? `${sidecarProgress.percent}%` : '准备中...' }}
          </span>
          <Button
            v-if="!props.showControls"
            size="sm"
            variant="outline"
            class="h-6 px-2 text-[11px] border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
            :disabled="!canWrite || stoppingSidecars || sidecarMirrorStatus?.stop_requested"
            @click="handleStopMirrorSidecars"
          >
            <Pause class="mr-1 h-3 w-3" />
            {{ stoppingSidecars || sidecarMirrorStatus?.stop_requested ? '正在安全停止...' : '安全停止' }}
          </Button>
        </div>
      </div>

      <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          class="h-full rounded-full transition-all duration-300"
          :class="sidecarMirrorStatus.stop_requested ? 'bg-amber-500' : 'bg-sky-500'"
          :style="{ width: `${Math.max(3, Math.min(100, sidecarProgress?.percent || 0))}%` }"
        />
      </div>

      <div v-if="sidecarProgress" class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">已处理 / 计划</div>
          <div class="font-semibold tabular-nums">{{ sidecarProgress.processed }} / {{ sidecarProgress.planned }}</div>
        </div>
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">已镜像</div>
          <div class="font-semibold text-emerald-600 dark:text-emerald-400 tabular-nums">{{ sidecarProgress.mirrored_files }}</div>
        </div>
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">失败</div>
          <div class="font-semibold tabular-nums" :class="sidecarProgress.failed_files > 0 ? 'text-rose-600 dark:text-rose-300' : ''">
            {{ sidecarProgress.failed_files }}
          </div>
        </div>
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">风控 / 熔断跳过</div>
          <div class="font-semibold tabular-nums">
            {{ (sidecarProgress.skipped_cooldown || 0) + (sidecarProgress.skipped_circuit_break || 0) }}
          </div>
        </div>
      </div>

      <div
        v-if="sidecarProgress?.current_file"
        class="truncate font-mono text-[10.5px] text-[hsl(var(--muted-foreground))]"
        :title="sidecarProgress.current_file"
      >
        当前：{{ sidecarProgress.current_file }}
      </div>
    </div>

    <!-- 最近一次镜像结果 -->
    <div
      v-if="lastSidecarMirrorResult"
      class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] p-3 space-y-2"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2 font-medium text-[hsl(var(--foreground))]">
          <span>{{ lastSidecarMirrorResult.dry_run ? '伴随元数据预演结果（未落盘）' : '最近一次伴随元数据镜像结果' }}</span>
          <span
            v-if="lastSidecarMirrorResult.stopped"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] text-amber-700 dark:text-amber-300"
          >
            已手动停止
          </span>
          <span class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
            候选 {{ lastSidecarMirrorResult.candidates ?? 0 }}
          </span>
          <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] text-emerald-700 dark:text-emerald-300">
            {{ lastSidecarMirrorResult.dry_run ? '将镜像' : '已镜像' }} {{ lastSidecarMirrorResult.mirrored_files ?? 0 }}
          </span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
            已存在跳过 {{ lastSidecarMirrorResult.skipped_existing ?? 0 }}
          </span>
          <span
            v-if="(lastSidecarMirrorResult.skipped_circuit_break ?? 0) > 0"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] text-amber-700 dark:text-amber-300"
          >
            熔断跳过 {{ lastSidecarMirrorResult.skipped_circuit_break }}
          </span>
          <span
            v-if="(lastSidecarMirrorResult.skipped_cooldown ?? 0) > 0"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] text-amber-700 dark:text-amber-300"
          >
            风控跳过 {{ lastSidecarMirrorResult.skipped_cooldown }}
          </span>
          <span
            v-if="(lastSidecarMirrorResult.failed_files ?? 0) > 0"
            class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] text-rose-700 dark:text-rose-300"
          >
            失败 {{ lastSidecarMirrorResult.failed_files }}
          </span>
          <span class="text-[10px] text-[hsl(var(--muted-foreground))]">
            {{ lastSidecarMirrorResult.duration_ms ?? 0 }}ms
          </span>
        </div>
        <div class="flex items-center gap-2">
          <Button
            v-if="lastSidecarMirrorResult.budget_reached && !lastSidecarMirrorResult.dry_run && !sidecarMirrorStatus?.running"
            size="sm"
            variant="outline"
            class="h-6 px-2 text-[11px]"
            :disabled="!canWrite || mirroringSidecars || sidecarMirrorCategories.length === 0"
            @click="handleMirrorSidecars(false)"
          >
            <Play class="mr-1 h-3 w-3" />
            继续补齐下一批
          </Button>
          <button
            type="button"
            class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="clearSidecarMirrorResult"
          >
            收起
          </button>
        </div>
      </div>
      <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ lastSidecarMirrorResult.message }}</p>
      <div v-if="(lastSidecarMirrorResult.samples || []).length" class="space-y-1 border-t border-[hsl(var(--border))]/60 pt-2">
        <div class="text-[10px] font-medium text-[hsl(var(--muted-foreground))]">命中示例（前 {{ Math.min(8, (lastSidecarMirrorResult.samples || []).length) }} 项）：</div>
        <div
          v-for="(item, idx) in (lastSidecarMirrorResult.samples || []).slice(0, 8)"
          :key="idx"
          class="flex items-center justify-between gap-2 font-mono text-[11px] text-[hsl(var(--foreground))]/85"
        >
          <span class="truncate">{{ item.rel_path }}</span>
          <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.drive }}</span>
        </div>
      </div>
      <div v-if="(lastSidecarMirrorResult.errors || []).length" class="space-y-1 border-t border-rose-500/30 pt-2">
        <button
          type="button"
          class="inline-flex items-center gap-1 text-[11px] font-medium text-rose-600 dark:text-rose-300 hover:underline cursor-pointer"
          @click="sidecarErrorsOpen = !sidecarErrorsOpen"
        >
          <ChevronDown v-if="sidecarErrorsOpen" class="h-3 w-3" />
          <ChevronRight v-else class="h-3 w-3" />
          查看 {{ lastSidecarMirrorResult.errors?.length }} 条失败详情
        </button>
        <div v-if="sidecarErrorsOpen" class="max-h-36 overflow-auto rounded-lg bg-rose-500/8 p-2 font-mono text-[10px] text-rose-700 dark:text-rose-200 space-y-1">
          <div v-for="(errLine, eIdx) in lastSidecarMirrorResult.errors" :key="eIdx" class="break-all">{{ errLine }}</div>
        </div>
      </div>
    </div>
  </div>
</template>
