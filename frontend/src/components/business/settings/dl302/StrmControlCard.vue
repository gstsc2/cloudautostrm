<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  ArrowRight,
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  FolderOutput,
  Globe,
  RefreshCw,
  Save,
  Settings2,
} from 'lucide-vue-next'
import { useQuery } from '@tanstack/vue-query'
import { fetchRuntimeMemoryProfile } from '@/api/systemSettings'
import { useAuthStore } from '@/stores/auth'
import { TASK_READ } from '@/constants/permissions'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { useDl302Context } from './useDl302State'
import { normalizeOriginUrl } from './strmSyncGuard'
import {
  getStrmStrategyMeta,
  getVisibleStrmStrategyOptions,
  type StrmStrategyKey,
} from './strmStrategyMeta'

const props = defineProps<{
  expanded: boolean
}>()

const emit = defineEmits<{
  (e: 'update:expanded', val: boolean): void
}>()

const { data: driveAccounts } = useDriveAccountsQuery()
const has115Accounts = computed(() =>
  (driveAccounts.value || []).some((acc) => String(acc.drive_type || '').toLowerCase() === '115'),
)

const {
  router,
  canWrite,
  configLoaded,
  form,
  strmSummary,
  savedStrmSnapshot,
  savingStrm,
  generatingStrm,
  enabledEmbyTargetCount,
  strmSyncJob,
  strmFocusTarget,
  saveStrm,
  handleGenerateStrm,
} = useDl302Context()

const auth = useAuthStore()
const { data: dbDriver } = useQuery({
  queryKey: ['strm', 'db-driver'],
  queryFn: async () => (await fetchRuntimeMemoryProfile()).db_driver,
  enabled: computed(() => props.expanded && auth.permissions.includes(TASK_READ)),
  retry: false,
})
const savingAll = ref(false)
let autoExpandedOnce = false

watch(
  () => configLoaded.value,
  (loaded) => {
    if (!loaded || autoExpandedOnce) return
    autoExpandedOnce = true
    if (!form.strm_root_dir.trim() || !form.strm_prefix_url.trim() || !strmSummary.prefix_ready) {
      emit('update:expanded', true)
    }
  },
  { immediate: true },
)

watch(
  () => strmFocusTarget?.value?.seq,
  () => {
    const target = strmFocusTarget?.value
    if (!target) return
    const inputId = target.field === 'root' ? 'strm-root-dir-input' : 'strm-prefix-url-input'
    void nextTick(() => {
      if (typeof document === 'undefined') return
      const el = document.getElementById(inputId) as HTMLInputElement | null
      if (el) {
        el.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
        el.focus?.()
      }
    })
  },
)

function fillCurrentOrigin() {
  if (!canWrite.value || typeof window === 'undefined') return
  const origin = normalizeOriginUrl(window.location.origin)
  if (origin) {
    form.strm_prefix_url = origin
  }
}

const strmStrategy = computed<StrmStrategyKey>(() => {
  if (form.strm_mode !== 'independent') return 'auto'
  return form.strm_layout === 'flat' ? 'flat' : 'account'
})

const savedStrmStrategy = computed<StrmStrategyKey>(() => {
  if (savedStrmSnapshot.strm_mode !== 'independent') return 'auto'
  return savedStrmSnapshot.strm_layout === 'flat' ? 'flat' : 'account'
})

const visibleStrategyOptions = computed(() =>
  getVisibleStrmStrategyOptions(strmStrategy.value, savedStrmStrategy.value),
)

const isStrategyDirty = computed(() => strmStrategy.value !== savedStrmStrategy.value)

function selectStrmStrategy(next: StrmStrategyKey) {
  if (!canWrite.value || !configLoaded.value || savingAll.value || savingStrm.value) return
  if (next === 'auto') {
    if (savedStrmStrategy.value !== 'auto') return
    form.strm_mode = 'auto'
    if (savedStrmSnapshot.strm_mode === 'auto') {
      form.strm_layout = savedStrmSnapshot.strm_layout
    }
  } else {
    form.strm_mode = 'independent'
    form.strm_layout = next
  }
}

function cancelStrategyDraft() {
  form.strm_mode = savedStrmSnapshot.strm_mode
  form.strm_layout = savedStrmSnapshot.strm_layout
}

const strategyMeta = computed(() => getStrmStrategyMeta(strmStrategy.value, form.strm_root_dir))
const effectiveMediaServerCount = computed(() => enabledEmbyTargetCount.value ?? 0)

const isStrmRewriteDirty = computed(() => {
  const normRoot = form.strm_root_dir.trim() || '/strm'
  const savedRoot = savedStrmSnapshot.strm_root_dir.trim() || '/strm'
  const normPrefix = form.strm_prefix_url.trim()
  const savedPrefix = savedStrmSnapshot.strm_prefix_url.trim()
  const layoutChanged =
    form.strm_mode === 'independent' && form.strm_layout !== savedStrmSnapshot.strm_layout
  return (
    form.strm_mode !== savedStrmSnapshot.strm_mode
    || layoutChanged
    || normRoot !== savedRoot
    || normPrefix !== savedPrefix
    || Boolean(form.strm_include_cas_root_dir) !== Boolean(savedStrmSnapshot.strm_include_cas_root_dir)
    || form.strm_source_priority !== savedStrmSnapshot.strm_source_priority
  )
})

const isStrmConfigDirty = computed(() => {
  return isStrmRewriteDirty.value
})

const willTriggerRewriteOnSave = computed(() => Boolean(form.strm_prefix_url.trim()) && isStrmRewriteDirty.value)

const strmAutoBadge = computed(() => {
  if (Number(strmSummary.path_ready_account_count || 0) <= 0) {
    return {
      state: 'missing_path' as const,
      label: '待配置扫描路径',
      title: '尚未给网盘账号配置 STRM 扫描路径，点击前往「网盘账号」配置',
      badgeClass: 'bg-amber-500/15 text-amber-700 dark:text-amber-300 hover:bg-amber-500/22 cursor-pointer',
      dotClass: 'bg-amber-500',
    }
  }
  if (!strmSummary.prefix_ready && Number(strmSummary.generated_file_count || 0) <= 0) {
    return {
      state: 'pending_sync' as const,
      label: 'STRM 待同步',
      title: '扫描路径已就绪，点击下方「全量同步」将自动补全访问前缀并首次建库',
      badgeClass: 'bg-sky-500/15 text-sky-700 dark:text-sky-300',
      dotClass: 'bg-sky-500',
    }
  }
  return {
    state: 'ready' as const,
    label: 'STRM 就绪',
    title: 'STRM 自动生成与增量联动已就绪（无需手动开关）',
    badgeClass: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300',
    dotClass: 'bg-emerald-500',
  }
})

const saveButtonLabel = computed(() => {
  if (savingAll.value || savingStrm.value) return '保存中...'
  return willTriggerRewriteOnSave.value ? '保存并重写 .strm' : '保存配置'
})

const prefixDisplayShort = computed(() => {
  const raw = form.strm_prefix_url.trim()
  if (!raw) return '未设置前缀'
  return raw.replace(/^https?:\/\//i, '')
})

function goDrivesPage() {
  void router.push('/drives')
}

async function handleSaveAll() {
  if (!canWrite.value || savingAll.value || savingStrm.value) return
  savingAll.value = true
  try {
    await saveStrm()
  } finally {
    savingAll.value = false
  }
}

function expandCard() {
  if (!props.expanded) {
    emit('update:expanded', true)
  }
}

function toggleExpanded() {
  emit('update:expanded', !props.expanded)
}

function goMediaTargets() {
  void router.push({ path: '/settings', query: { section: 'media_library', sub: 'targets' } })
}
</script>

<template>
  <div
    class="rounded-2xl border bg-[hsl(var(--card))] shadow-2xs overflow-hidden transition-colors"
    :class="strmAutoBadge.state === 'missing_path' ? 'border-amber-500/40' : 'border-[hsl(var(--border))]'"
  >
    <!-- 行 1：自动派生 STRM 状态胶囊 + 精简状态指标 + 展开/收起 -->
    <div
      class="flex flex-wrap items-center justify-between gap-2.5 px-4 py-3"
      :class="strmAutoBadge.state === 'missing_path' ? 'bg-amber-500/[0.04]' : ''"
    >
      <div class="flex flex-wrap items-center gap-1.5 text-xs min-w-0">
        <button
          v-if="strmAutoBadge.state === 'missing_path'"
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-semibold transition"
          :class="strmAutoBadge.badgeClass"
          :title="strmAutoBadge.title"
          @click="goDrivesPage"
        >
          <span class="h-1.5 w-1.5 rounded-full" :class="strmAutoBadge.dotClass" />
          {{ strmAutoBadge.label }}
        </button>
        <span
          v-else
          class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-semibold"
          :class="strmAutoBadge.badgeClass"
          :title="strmAutoBadge.title"
        >
          <span class="h-1.5 w-1.5 rounded-full" :class="strmAutoBadge.dotClass" />
          {{ strmAutoBadge.label }}
        </span>

        <span class="rounded-full bg-[hsl(var(--muted)/0.75)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
          账号 <strong class="text-[hsl(var(--foreground))]">{{ strmSummary.path_ready_account_count }}</strong>/{{ strmSummary.source_account_count }}
        </span>
        <span class="rounded-full bg-[hsl(var(--muted)/0.75)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
          <strong class="text-[hsl(var(--foreground))]">{{ strmSummary.generated_file_count }}</strong> 个 .strm
        </span>

        <span
          class="inline-flex items-center gap-1 rounded-full bg-emerald-500/12 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300"
          title="默认已内置目录级局部刷库（仅通知变动目录）"
        >
          <CheckCircle2 class="h-3 w-3 shrink-0" />
          <span>
            {{
              effectiveMediaServerCount > 0
                ? `已内置自动局部刷库 · ${effectiveMediaServerCount}台`
                : '已内置自动局部刷库 · 目录级（仅变动目录）'
            }}
          </span>
        </span>

        <button
          type="button"
          class="hidden xl:inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-mono text-[10.5px] transition hover:opacity-85 cursor-pointer max-w-[220px]"
          :class="
            strmSummary.prefix_ready
              ? 'bg-[hsl(var(--muted)/0.75)] text-[hsl(var(--muted-foreground))]'
              : 'bg-amber-500/12 text-amber-700 dark:text-amber-300'
          "
          :title="`${form.strm_prefix_url || '未设置前缀'} → ${form.strm_root_dir || '/strm'}`"
          @click="expandCard"
        >
          <span class="truncate">{{ prefixDisplayShort }} → {{ form.strm_root_dir || '/strm' }}</span>
        </button>

        <span
          v-if="isStrmConfigDirty && expanded"
          class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10.5px] font-semibold text-amber-700 dark:text-amber-300"
        >
          有未保存修改
        </span>
      </div>

      <Button
        size="sm"
        variant="outline"
        class="h-8 px-3 text-xs shrink-0"
        @click="toggleExpanded"
      >
        <Settings2 class="mr-1.5 h-3.5 w-3.5" />
        <span>{{ expanded ? '收起配置' : '展开配置' }}</span>
        <ChevronUp v-if="expanded" class="ml-1 h-3.5 w-3.5" />
        <ChevronDown v-else class="ml-1 h-3.5 w-3.5" />
      </Button>
    </div>

    <!-- 行 2：首屏常驻「STRM 生成方式」+ 清晰换行说明框 + 存量 auto 升级提醒 + 收起态防手滑内联确认条 -->
    <div
      class="border-t border-[hsl(var(--border)/0.65)] bg-[hsl(var(--muted)/0.16)] px-4 py-3 space-y-2.5 text-xs"
    >
      <div class="flex flex-wrap items-center justify-between gap-2.5">
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <span class="font-medium text-[hsl(var(--foreground))] shrink-0">生成方式</span>
          <div class="mp-tabs inline-flex max-w-full">
            <button
              v-for="opt in visibleStrategyOptions"
              :key="opt.key"
              type="button"
              class="mp-tab px-2.5 py-1 text-[11.5px] whitespace-nowrap"
              :class="strmStrategy === opt.key ? 'mp-tab--active' : ''"
              :disabled="!canWrite || !configLoaded || savingAll || savingStrm"
              @click="selectStrmStrategy(opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <code class="rounded-md bg-[hsl(var(--background)/0.75)] px-2 py-0.5 font-mono text-[10.5px] text-[hsl(var(--foreground))] border border-[hsl(var(--border)/0.65)] break-all">
          {{ strategyMeta.path }}
        </code>
      </div>

      <!-- 清晰换行模式说明框（存量 auto 已由下方升级提示卡完整说明，避免双框重复） -->
      <div
        v-if="!(savedStrmStrategy === 'auto' && strmStrategy === 'auto')"
        class="rounded-xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--background)/0.6)] px-3 py-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1"
      >
        <p class="text-[hsl(var(--foreground)/0.9)]">
          <strong>当前方式（{{ strategyMeta.label }}）：</strong>{{ strategyMeta.note }}
        </p>
        <p v-if="strategyMeta.detail">{{ strategyMeta.detail }}</p>
      </div>

      <!-- 存量 auto 老用户温和升级提示条 -->
      <div
        v-if="savedStrmStrategy === 'auto' && strmStrategy === 'auto'"
        class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200"
      >
        当前使用旧版「跨盘自动」模式。原有链接可继续播放，新增或移动文件时会自动更新，无需更改设置。
      </div>

      <!-- 收起态切换方式时的防误触内联确认条（展开态直接复用底栏保存按钮，不重复） -->
      <div
        v-if="!expanded && isStrategyDirty"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11.5px] text-amber-800 dark:text-amber-200"
      >
        <span>
          已切换生成方式为 <strong>{{ strategyMeta.label }}</strong>，确认后将{{ willTriggerRewriteOnSave ? '保存并在后台 0-API 重写存量 .strm' : '保存配置' }}。
        </span>
        <div class="flex items-center gap-1.5 shrink-0">
          <Button
            size="sm"
            class="h-7 px-2.5 text-[11px]"
            :disabled="!canWrite || !configLoaded || savingAll || savingStrm"
            @click="handleSaveAll"
          >
            <Save class="mr-1 h-3 w-3" />
            {{ savingAll || savingStrm ? '保存中...' : (willTriggerRewriteOnSave ? '应用并重写 .strm' : '应用修改') }}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            class="h-7 px-2 text-[11px]"
            :disabled="savingAll || savingStrm"
            @click="cancelStrategyDraft"
          >
            取消
          </Button>
        </div>
      </div>
    </div>

    <!-- 展开态主体：聚焦「STRM 生成目录 + 前缀 URL」+ 精简内置刷库状态行 + 进阶联动折叠 + 统一保存底栏 -->
    <div v-if="expanded" class="border-t border-[hsl(var(--border))] px-4 py-4 space-y-3.5 text-xs">
      <div
        v-if="strmSummary.path_ready_account_count === 0"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
      >
        <span>尚未配置任何网盘的 STRM 扫描路径；配置好扫描路径后直接点击「全量同步」即可自动生成并启用后台增量联动（缺少源路径账号：{{ strmSummary.path_missing_account_count }}）。</span>
        <Button size="sm" variant="outline" class="h-6 px-2 text-[11px] shrink-0" @click="goDrivesPage">
          去配置扫描路径
          <ArrowRight class="ml-1 h-3 w-3" />
        </Button>
      </div>

      <p v-if="/^sqlite3?$/i.test(dbDriver || '')" class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
        当前使用 SQLite。单个媒体库超过 20 万个文件，或网盘容量达到百 TB、PB 级时，建议接入外置 MySQL 8.0，减少全量同步时因排队写入而出现的「数据库繁忙」提示。
      </p>

      <!-- 核心路径与前缀：STRM 生成目录 + 前缀 URL -->
      <div class="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
        <div>
          <label for="strm-root-dir-input" class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">STRM 生成目录</label>
          <Input id="strm-root-dir-input" v-model="form.strm_root_dir" placeholder="/strm" class="h-9 text-xs" :disabled="!canWrite" />
          <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
            容器路径（{{ strmSummary.root_exists ? '已存在' : '不存在' }}，{{ strmSummary.generated_dir_count }} 目录 / {{ strmSummary.generated_file_count }} 文件）
          </p>
        </div>

        <div>
          <label for="strm-prefix-url-input" class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">前缀 URL</label>
          <div class="flex items-center gap-1.5">
            <Input
              id="strm-prefix-url-input"
              v-model="form.strm_prefix_url"
              placeholder="http://192.168.1.10:5116"
              class="h-9 flex-1 text-xs"
              :disabled="!canWrite"
            />
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="fill-current-origin-btn"
              class="h-9 shrink-0 px-2.5 text-[11px]"
              :disabled="!canWrite"
              @click="fillCurrentOrigin"
            >
              <Globe class="mr-1 h-3.5 w-3.5" />
              填入当前地址
            </Button>
          </div>
          <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
            写进 .strm 的 302 回链地址（状态：{{ strmSummary.prefix_ready ? '已就绪' : '未就绪' }}）
          </p>
        </div>
      </div>

      <!-- 精简内置刷库状态行 -->
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-500/25 bg-emerald-500/[0.06] px-3 py-2 text-[11px]">
        <div class="flex flex-wrap items-center gap-1.5 text-emerald-800 dark:text-emerald-200">
          <CheckCircle2 class="h-3.5 w-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
          <span class="font-medium">
            已内置自动局部刷库 · 目录级（仅变动目录）
          </span>
          <span v-if="effectiveMediaServerCount > 0" class="text-[hsl(var(--muted-foreground))]">
            · 已关联 {{ effectiveMediaServerCount }} 台媒体库
          </span>
        </div>
        <button
          v-if="effectiveMediaServerCount === 0"
          type="button"
          class="inline-flex items-center gap-0.5 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
          @click="goMediaTargets"
        >
          关联 Emby / 飞牛
          <ArrowRight class="h-3 w-3" />
        </button>
      </div>

      <!-- CAS 源优先级：仅 1 项配置，直接平铺于展开区，不再套二级折叠 -->
      <div class="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.16)] px-3 py-2.5">
        <div class="min-w-0">
          <div class="text-xs font-medium text-[hsl(var(--foreground))]">CAS 源优先级</div>
          <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            同路径同时存在普通视频与 <code>.cas</code> 灾备清单时优先使用的播放源
          </p>
        </div>
        <div class="mp-tabs inline-flex shrink-0">
          <button
            type="button"
            class="mp-tab px-3 py-1 text-xs"
            :class="form.strm_source_priority === 'video_first' ? 'mp-tab--active' : ''"
            :disabled="!canWrite"
            @click="form.strm_source_priority = 'video_first'"
          >
            视频优先
          </button>
          <button
            type="button"
            class="mp-tab px-3 py-1 text-xs"
            :class="form.strm_source_priority === 'cas_first' ? 'mp-tab--active' : ''"
            :disabled="!canWrite"
            @click="form.strm_source_priority = 'cas_first'"
          >
            CAS 优先
          </button>
        </div>
      </div>

      <!-- 后台正在 0-API 重写提示条 -->
      <div
        v-if="strmSyncJob && strmSyncJob.mode === 'rebuild' && !strmSyncJob.finished"
        class="flex items-center justify-between gap-2 rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2 text-xs text-sky-700 dark:text-sky-300"
      >
        <span class="inline-flex items-center gap-1.5 font-medium">
          <RefreshCw class="h-3.5 w-3.5 animate-spin" />
          后台按本地缓存快速重写存量 .strm 中（{{ strmSyncJob.percent || 0 }}%）
        </span>
        <span class="tabular-nums text-[11px]">{{ strmSyncJob.write_done }} / {{ strmSyncJob.write_total }}</span>
      </div>

      <!-- 统一底栏 -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.7)] pt-3">
        <div class="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            :disabled="!canWrite || !configLoaded || savingAll || savingStrm"
            @click="handleSaveAll"
          >
            <Save class="mr-1.5 h-3.5 w-3.5" />
            {{ saveButtonLabel }}
          </Button>
          <Button
            variant="outline"
            size="sm"
            :disabled="!canWrite || generatingStrm || savingAll"
            @click="handleGenerateStrm"
          >
            <FolderOutput class="mr-1.5 h-3.5 w-3.5" />
            {{ generatingStrm ? '重写中...' : '按本地缓存快速重写' }}
          </Button>
        </div>

        <div class="flex items-center gap-2">
          <a
            href="/docs#strm-settings"
            target="_blank"
            rel="noopener noreferrer"
            class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] px-2.5 py-1 text-[11px] text-[hsl(var(--primary))] transition hover:bg-[hsl(var(--muted)/0.5)]"
          >
            <BookOpen class="h-3 w-3" />
            说明
          </a>
          <Button variant="ghost" size="sm" class="h-7 px-2.5 text-xs" @click="emit('update:expanded', false)">
            收起
          </Button>
        </div>
      </div>

      <!-- 仅在存在 115 账号时附 1 行极淡说明，唯一入口收口在网盘账号页 -->
      <div
        v-if="has115Accounts"
        class="flex flex-wrap items-center justify-between gap-2 pt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        <span>站内删改全网盘 0 秒同步 STRM；如需监听 115 官方 App 站外删片，可在「网盘账号 → 115 编辑」按需开启</span>
        <button
          type="button"
          class="inline-flex shrink-0 items-center gap-0.5 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
          @click="goDrivesPage"
        >
          前往网盘账号
          <ArrowRight class="h-3 w-3" />
        </button>
      </div>
    </div>
  </div>
</template>
