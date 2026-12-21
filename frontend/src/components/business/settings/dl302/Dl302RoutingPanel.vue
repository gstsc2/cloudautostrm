<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Copy,
  Eye,
  EyeOff,
  KeyRound,
  Pause,
  RefreshCw,
  Save,
  Sparkles,
  Trash2,
  X,
  Zap,
} from 'lucide-vue-next'
import Dl2PlaybackProbeCard from '@/components/business/playback/Dl2PlaybackProbeCard.vue'
import Dl302BasicDeploymentCard from './Dl302BasicDeploymentCard.vue'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { getDriveTypeLabel } from '@/utils/driveType'
import { useDl302Context } from './useDl302State'

const {
  props,
  router,
  canWrite,
  configLoaded,
  policySubTab,
  accelStats,
  accelLoaded,
  accelForm,
  loadAccelStats,
  handleClearHeadCache,
  firstPlayLoaded,
  firstPlayServerSnapshot,
  firstPlayForm,
  savingAccelAndFirstPlay,
  handleSaveAccelAndFirstPlay,
  reverseProxyStatus,
  form,
  showDl2UrlToken,
  generateDl2UrlToken,
  copyDl2UrlToken,
  DL2_DRIVE_OPTIONS,
  toggleDl2StrmDrive,
  dl2Stats,
  dl2Warming,
  handleWarmupDl2,
  savingDl302,
  saveDl302,
  pendingStrmRewriteHint,
  dismissStrmRewriteHint,
  handleQuickRewriteExistingStrm,
  strmSyncing,
  strmSyncJob,
  strmPausing,
  handlePauseStrmSync,
  formatBytes,
} = useDl302Context()

const topology = useDriveTopologyMode()
const { prefs: uiPrefs, patchPrefs: patchUiPrefs } = useUiPreferences()

const sceneGuideCollapsed = computed({
  get: () => Boolean(uiPrefs.dl302_scene_guide_collapsed),
  set: (v: boolean) => {
    void patchUiPrefs({ dl302_scene_guide_collapsed: v })
  },
})

const fullMatrixExpanded = ref(false)

function driveModeBadge(opt: { driveType: string; mode: string }): { label: string; toneClass: string } {
  if (opt.driveType === '123pan') {
    if (form.pan123_transport === 'redirect') {
      return { label: '302 直连', toneClass: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    }
    if (form.pan123_transport === 'proxy') {
      return { label: '服务端中转', toneClass: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    }
    return { label: '内网直连 / 外网中转', toneClass: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
  }
  if (opt.driveType === 'guangya') {
    if (form.guangya_transport === 'redirect') {
      return { label: '302 直连', toneClass: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    }
    if (form.guangya_transport === 'proxy') {
      return { label: '服务端中转', toneClass: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    }
    return { label: '优先直连 / 限速时中转', toneClass: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
  }
  return {
    label: opt.mode,
    toneClass:
      opt.mode === '302 直连'
        ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
        : 'bg-amber-500/15 text-amber-700 dark:text-amber-300',
  }
}

const DEFAULT_NATIVE_DL2_DRIVES = ['cloud189', '115', 'cloud139', '123pan', 'aliyun', 'quark', 'uc', 'guangya']
const PROXY_ONLY_DL2_DRIVES = ['xunlei', 'baidu']
const ALL_DL2_DRIVES = [...DEFAULT_NATIVE_DL2_DRIVES, ...PROXY_ONLY_DL2_DRIVES]
const nativeDriveOptions = DL2_DRIVE_OPTIONS.filter(opt => ALL_DL2_DRIVES.includes(opt.driveType))

const connectedDriveOptions = computed(() => {
  const enabledTypes = new Set(topology.enabledDriveTypes.value)
  return nativeDriveOptions.filter((opt) => enabledTypes.has(opt.driveType))
})

const hasLegacyPartialDl2Drives = computed(
  () => configLoaded.value && Array.isArray(form.dl2_strm_drives)
    && DEFAULT_NATIVE_DL2_DRIVES.some(drive => !form.dl2_strm_drives.includes(drive)),
)

async function restoreAllDl2StrmDrives() {
  if (!canWrite.value || savingDl302.value) return
  form.dl2_strm_drives = [
    ...DEFAULT_NATIVE_DL2_DRIVES,
    ...PROXY_ONLY_DL2_DRIVES.filter(drive => form.dl2_strm_drives.includes(drive)),
  ]
  await saveDl302()
}
</script>

<template>
  <!-- 子区 1：302 路由与加速（顶部全宽三卡速查条 + 左右 7/5 平衡双栏） -->
  <div v-show="props.mode !== 'policy' || policySubTab === 'routes'" class="space-y-5">
    <!-- 顶部全宽：个人 NAS / 小带宽 VPS 基础运行模式二选一（标准版与 Pro 通用） -->
    <Dl302BasicDeploymentCard :can-write="canWrite" />

    <!-- 顶部全宽：可一键折叠「我是哪种播放场景？」三卡速查条 -->
    <div
      data-testid="dl302-scene-guide"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-2.5 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="sceneGuideCollapsed = !sceneGuideCollapsed"
      >
        <div class="flex items-center gap-2 font-semibold text-[hsl(var(--foreground))]">
          <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--cinema-gold))]" />
          <span>我是哪种播放场景？30 秒选对方案</span>
        </div>
        <span class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))]">
          {{ sceneGuideCollapsed ? '展开速查' : '收起' }}
          <ChevronRight v-if="sceneGuideCollapsed" class="h-3.5 w-3.5" />
          <ChevronDown v-else class="h-3.5 w-3.5" />
        </span>
      </button>
      <div
        v-if="!sceneGuideCollapsed"
        class="grid gap-3 border-t border-[hsl(var(--border)/0.7)] p-3.5 md:grid-cols-3 text-xs"
      >
        <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/[0.06] p-3 space-y-1">
          <div class="font-semibold text-[hsl(var(--foreground))]">① 家里局域网 / Tailscale 看 Emby · 飞牛</div>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            保持当前默认原生 <code>/dl2/</code> 配置即可，挂载 <code>/strm</code> 开箱 302 秒播，无需折腾额外端口。
          </p>
        </div>
        <div class="flex flex-col justify-between rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2">
          <div class="space-y-1">
            <div class="font-semibold text-[hsl(var(--foreground))]">② 出门在外公网看 Emby</div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              手机/异地直连网盘 CDN，不经过家庭宽带上行流量。
            </p>
          </div>
          <button
            type="button"
            class="inline-flex items-center gap-1 self-start text-[11px] font-semibold text-[hsl(var(--primary))] hover:underline cursor-pointer"
            @click="router.push('/settings?section=dl302&sub=proxy')"
          >
            前往开启 8097 透明反代
            <ArrowRight class="h-3 w-3" />
          </button>
        </div>
        <div class="flex flex-col justify-between rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2">
          <div class="space-y-1">
            <div class="font-semibold text-[hsl(var(--foreground))]">③ Apple TV Infuse / VidHub 直连</div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              免搭 Emby，直接挂载内置只读 WebDAV <code>/dav/</code> 享受 302 秒开。
            </p>
          </div>
          <button
            type="button"
            class="inline-flex items-center gap-1 self-start text-[11px] font-semibold text-[hsl(var(--primary))] hover:underline cursor-pointer"
            @click="router.push('/settings?section=dl302&sub=webdav')"
          >
            前往配置 WebDAV (/dav/)
            <ArrowRight class="h-3 w-3" />
          </button>
        </div>
      </div>
    </div>

    <!-- 主体左右平衡双栏（左：302 路由引擎 + 一键全链路自检；右：播放加速与首播秒开，两栏等高零留白） -->
    <div data-testid="dl302-routing-main-grid" class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
      <!-- 左栏（6 列）：卡 A（原生 /dl2/ 引擎徽章 + /dl2/ 安全 Token）+ 全链路自检卡 -->
      <div class="space-y-5 xl:col-span-6">
        <!-- 卡 A：自研 /dl2/ 全网盘 302 与流式反代引擎 -->
        <SettingCard
          title="网盘直连播放与本机中转"
          description="默认支持 8 个网盘，可直连播放或由本机中转"
          :icon="Zap"
        >
          <div class="space-y-3.5">
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-700 dark:text-sky-300">
              <span>
                通道状态：{{ dl2Stats?.enabled !== false ? '已启用' : '已关闭' }} · 默认支持 8 个网盘
              </span>
              <span v-if="dl2Stats" class="tabular-nums">
                直链缓存 {{ dl2Stats.cache_size }} 条 · 命中 {{ dl2Stats.hits }} / 未中 {{ dl2Stats.misses }}
                <template v-if="dl2Stats.proxy_cache">
                  · 片头片尾快缓 {{ dl2Stats.proxy_cache.hits }} 命中 / {{ formatBytes(dl2Stats.proxy_cache.used_bytes) }}
                </template>
                <template v-if="dl2Stats.p95_ms !== null"> · 95% 的请求在 {{ dl2Stats.p95_ms }} 毫秒内完成</template>
              </span>
            </div>

            <!-- UNI-INV-2 老版本历史配置 < 8 盘防藏死恢复条 -->
            <div
              v-if="hasLegacyPartialDl2Drives"
              data-testid="legacy-partial-dl2-drives-banner"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
            >
              <span>
                旧设置中缺少部分默认网盘。恢复全部 8 个网盘时，会保留迅雷和百度的当前设置。
              </span>
              <Button
                size="sm"
                class="h-7 shrink-0 px-2.5 text-[11px]"
                :disabled="!canWrite || savingDl302"
                @click="restoreAllDl2StrmDrives"
              >
                一键恢复 8 个默认网盘
              </Button>
            </div>

            <!-- 只读「已接入的网盘」徽章条 + 折叠查看全部 10 盘支持矩阵 -->
            <div class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.2)] p-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                  已接入的网盘（{{ connectedDriveOptions.length }} 个已启用网盘）
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                  @click="fullMatrixExpanded = !fullMatrixExpanded"
                >
                  {{ fullMatrixExpanded ? '收起网盘播放方式' : '查看 10 个网盘的播放方式' }}
                  <ChevronDown v-if="fullMatrixExpanded" class="h-3.5 w-3.5" />
                  <ChevronRight v-else class="h-3.5 w-3.5" />
                </button>
              </div>
              <div v-if="connectedDriveOptions.length" class="flex flex-wrap gap-1.5">
                <span
                  v-for="opt in connectedDriveOptions"
                  :key="opt.driveType"
                  class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2.5 py-1 text-[11px]"
                >
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ getDriveTypeLabel(opt.driveType) }}</span>
                  <span class="rounded px-1.5 py-0.5 text-[10px] font-medium" :class="driveModeBadge(opt).toneClass">
                    {{ driveModeBadge(opt).label }}
                  </span>
                </span>
              </div>
              <p v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                暂未启用支持 <code>/dl2/</code> 的网盘账号；接入 115 / 天翼 / 移动 / 123 / 阿里 / 夸克 / UC / 光鸭 / 迅雷 / 百度后自动生效。
              </p>

              <div v-if="fullMatrixExpanded" class="grid gap-2 pt-2 border-t border-[hsl(var(--border)/0.65)] sm:grid-cols-2">
                <div
                  v-for="opt in nativeDriveOptions"
                  :key="opt.driveType"
                  class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card)/0.75)] p-2 text-xs"
                >
                  <div class="flex items-center justify-between gap-1 font-medium text-[hsl(var(--foreground))]">
                    <span>{{ opt.label }}</span>
                    <span class="rounded px-1.5 py-0.5 text-[10px] font-medium" :class="driveModeBadge(opt).toneClass">
                      {{ driveModeBadge(opt).label }}
                    </span>
                  </div>
                  <p class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ opt.note }}</p>
                </div>
              </div>
            </div>

            <div class="space-y-2.5 rounded-xl border border-[hsl(var(--border)/0.8)] p-3 text-xs">
              <div class="font-medium leading-relaxed">迅雷和百度网盘（仅支持本机中转，会占用上传带宽）</div>
              <div class="grid gap-2 sm:grid-cols-2">
                <div class="flex items-center justify-between gap-3 rounded-lg bg-[hsl(var(--muted)/0.35)] px-3 py-2">
                  迅雷网盘
                  <ToggleSwitch
                    aria-label="迅雷网盘"
                    :model-value="form.dl2_strm_drives.includes('xunlei')"
                    :disabled="!canWrite || !configLoaded || savingDl302"
                    @update:model-value="toggleDl2StrmDrive('xunlei')"
                  />
                </div>
                <div class="flex items-center justify-between gap-3 rounded-lg bg-[hsl(var(--muted)/0.35)] px-3 py-2">
                  百度网盘
                  <ToggleSwitch
                    aria-label="百度网盘"
                    :model-value="form.dl2_strm_drives.includes('baidu')"
                    :disabled="!canWrite || !configLoaded || savingDl302"
                    @update:model-value="toggleDl2StrmDrive('baidu')"
                  />
                </div>
              </div>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                开启并保存后，在上方「基础运行模式」选「家里 NAS · 默认播放」即可开箱中转；Pro 用户也可在「分流与风控 → 中转与反向代理」中选择网盘，调整路数和带宽上限。
              </p>
            </div>

            <!-- 播放直链访问 Token（挪入左栏卡 A 底部，平衡双栏高度且单盘模式永不丢失） -->
            <div
              data-testid="dl2-url-token-card"
              class="space-y-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-3 py-3"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
                  <KeyRound class="h-3.5 w-3.5 text-amber-500" />
                  <span>播放直链访问 Token（可选防盗链安全锁）</span>
                </div>
                <span
                  class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="
                    form.dl2_url_token.trim()
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  {{ form.dl2_url_token.trim() ? '已配置（保存后对 /dl2/ 与 /dl/ 生效）' : '未启用（留空不鉴权）' }}
                </span>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <div class="relative min-w-[200px] flex-1">
                  <Input
                    v-model="form.dl2_url_token"
                    :type="showDl2UrlToken ? 'text' : 'password'"
                    autocomplete="off"
                    placeholder="留空 = 关闭鉴权；填写 4–128 位字母/数字/-/_/. 即可开启"
                    :disabled="!canWrite"
                    class="pr-9 font-mono text-xs"
                  />
                  <button
                    type="button"
                    class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                    :title="showDl2UrlToken ? '隐藏 Token' : '显示 Token'"
                    @click="showDl2UrlToken = !showDl2UrlToken"
                  >
                    <EyeOff v-if="showDl2UrlToken" class="h-3.5 w-3.5" />
                    <Eye v-else class="h-3.5 w-3.5" />
                  </button>
                </div>
                <Button type="button" variant="outline" size="sm" :disabled="!canWrite" @click="generateDl2UrlToken">
                  <RefreshCw class="mr-1 h-3.5 w-3.5" />
                  一键生成
                </Button>
                <Button v-if="form.dl2_url_token.trim()" type="button" variant="outline" size="sm" @click="copyDl2UrlToken">
                  <Copy class="mr-1 h-3.5 w-3.5" />
                  复制
                </Button>
                <Button
                  v-if="form.dl2_url_token.trim()"
                  type="button"
                  variant="outline"
                  size="sm"
                  :disabled="!canWrite"
                  @click="form.dl2_url_token = ''"
                >
                  <Trash2 class="mr-1 h-3.5 w-3.5" />
                  清空关闭
                </Button>
              </div>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                公网 / DDNS 场景推荐开启（自动写入 <code>.strm</code> 零感知）；局域网或 Tailscale 可留空关闭。修改保存后支持一键后台 0 风控更新存量 <code>.strm</code>。
              </p>
            </div>
          </div>

          <template #footer>
            <div class="space-y-3 w-full">
              <div class="flex flex-wrap items-center gap-2">
                <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
                  <Save class="mr-1 h-4 w-4" />
                  {{ savingDl302 ? '保存中...' : '保存 302 路由设置' }}
                </Button>
                <Button variant="outline" size="sm" :disabled="dl2Warming" @click="handleWarmupDl2">
                  <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': dl2Warming }" />
                  {{ dl2Warming ? '预热中...' : '预热 /dl2 适配器' }}
                </Button>
              </div>

              <div
                v-if="pendingStrmRewriteHint"
                class="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
              >
                <div class="min-w-0 flex-1 leading-relaxed">
                  <Sparkles class="mr-1 inline h-3.5 w-3.5 text-amber-500" />
                  {{ pendingStrmRewriteHint.reason }}
                </div>
                <div class="flex shrink-0 items-center gap-1.5">
                  <Button
                    size="sm"
                    class="h-7.5 text-xs"
                    :disabled="!canWrite || strmSyncing"
                    @click="handleQuickRewriteExistingStrm"
                  >
                    <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': strmSyncing }" />
                    立即更新存量 .strm
                  </Button>
                  <Button size="sm" variant="ghost" class="h-7.5 px-2 text-xs" @click="dismissStrmRewriteHint">
                    <X class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>

              <div
                v-if="strmSyncJob && (!strmSyncJob.finished || strmSyncJob.result)"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-2.5 text-xs space-y-1.5"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <span class="font-medium text-[hsl(var(--foreground))]">
                    {{
                      !strmSyncJob.finished
                        ? `后台更新存量 .strm 进行中（${strmSyncJob.stage || '同步中'}）`
                        : strmSyncJob.status === 'success'
                          ? '存量 .strm 更新已完成'
                          : `存量 .strm 任务状态：${strmSyncJob.status}`
                    }}
                  </span>
                  <div class="flex items-center gap-2">
                    <span v-if="!strmSyncJob.finished" class="tabular-nums text-[hsl(var(--muted-foreground))]">
                      <template v-if="strmSyncJob.write_total > 0">
                        {{ strmSyncJob.write_done }} / {{ strmSyncJob.write_total }} ·
                      </template>
                      {{ Math.max(0, Math.min(100, Math.round(strmSyncJob.percent || 0))) }}%
                    </span>
                    <Button
                      v-if="!strmSyncJob.finished && canWrite"
                      size="sm"
                      variant="outline"
                      class="h-6.5 px-2 text-[11px]"
                      :disabled="strmPausing"
                      @click="handlePauseStrmSync"
                    >
                      <Pause class="mr-1 h-3 w-3" />
                      {{ strmPausing ? '暂停中...' : '安全暂停' }}
                    </Button>
                  </div>
                </div>
                <div v-if="!strmSyncJob.finished" class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                  <div
                    class="h-full rounded-full bg-[hsl(var(--primary))] transition-all duration-300"
                    :style="{ width: `${Math.max(4, Math.min(100, Math.round(strmSyncJob.percent || 0)))}%` }"
                  />
                </div>
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  <template v-if="strmSyncJob.finished && strmSyncJob.result">
                    新增 {{ strmSyncJob.result.added ?? 0 }} · 更新 {{ strmSyncJob.result.updated ?? 0 }} · 未变 {{ strmSyncJob.result.unchanged ?? 0 }}（未删除 NFO/海报与播放记录）
                  </template>
                  <template v-else>
                    {{ strmSyncJob.message || '正在后台原地覆写 .strm 链接，可随时切页或关闭浏览器，返回自动续接进度。' }}
                  </template>
                </p>
              </div>
            </div>
          </template>
        </SettingCard>

        <Dl2PlaybackProbeCard />
      </div>

      <!-- 右栏（6 列）：卡 B（播放加速与首播秒开，与左栏自然等高对齐） -->
      <div class="space-y-5 xl:col-span-6">
        <!-- 卡 B：播放加速与首播秒开 -->
        <SettingCard
          title="播放加速与首播秒开（片头缓存 / MediaInfo 预探测）"
          description="预缓每部影片前几 MB 并自动增量预探测新入库 STRM 的 MediaInfo，让 Emby / Jellyfin / Infuse 首次点击即秒开"
          :icon="Zap"
        >
          <div
            v-if="accelStats?.stats_source === 'unreachable'"
            class="space-y-1.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="inline-flex items-center gap-1.5 font-medium">
                <span class="rounded-full bg-amber-500/20 px-2 py-0.5 text-[11px] font-semibold">高速播放引擎暂不可达（降级）</span>
                <span>暂无法采集实时片头缓存与 :8097 指标</span>
              </span>
            </div>
            <p v-if="accelStats.stats_error" class="break-all font-mono text-[11px] opacity-90">
              原因：{{ accelStats.stats_error }}
            </p>
          </div>
          <div
            v-else
            class="space-y-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span>高速播放引擎 /dl2/ 零缓冲直通 + 自研多路并发分片 + 连接池已激活</span>
              <span v-if="accelStats" class="tabular-nums">
                片头缓存：{{ accelStats.files ?? 0 }} 个文件 / {{ formatBytes(accelStats.total_bytes ?? 0) }} · 命中 {{ accelStats.hits ?? 0 }} / 未中 {{ accelStats.misses ?? 0 }}（命中率 {{ ((accelStats.hit_rate ?? 0) * 100).toFixed(1) }}%）
              </span>
            </div>
            <div
              v-if="accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics"
              class="flex flex-wrap items-center justify-between gap-2 border-t border-emerald-500/20 pt-1.5 text-[11px] tabular-nums"
            >
              <span class="font-medium">:8097 反代运行指标</span>
              <span>
                302 命中 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.hijack_302_hits ?? 0 }}
                · PlaybackInfo 改写 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.playbackinfo_rewrites ?? 0 }}
                · 内网旁路 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.intranet_bypasses ?? 0 }}
                <template v-if="((accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.hijack_fallbacks ?? 0) > 0">
                  · 回退 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.hijack_fallbacks }}
                </template>
              </span>
            </div>
            <div
              v-if="accelStats"
              data-testid="accel-block-cache-stats"
              class="flex flex-wrap items-center justify-between gap-2 border-t border-emerald-500/20 pt-1.5 text-[11px] tabular-nums"
            >
              <span class="font-medium">多路并发与共享热块</span>
              <span>
                并发流 {{ accelStats.multichunk_streams ?? 0 }} · 拉块 {{ accelStats.multichunk_chunks_fetched ?? 0 }}
                <template v-if="(accelStats.multichunk_downgrades ?? 0) > 0">
                  · 限流退单路 {{ accelStats.multichunk_downgrades }}
                </template>
                · 热块磁盘 {{ formatBytes(accelStats.block_cache_disk_bytes ?? 0) }}
                · 内存命中 {{ accelStats.block_cache_mem_hits ?? 0 }}
                · 磁盘命中 {{ accelStats.block_cache_disk_hits ?? 0 }}
                · 并发合并 {{ accelStats.block_cache_coalesced ?? 0 }}
                · 回源 {{ accelStats.block_cache_misses ?? 0 }}
              </span>
            </div>
          </div>

          <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
            <div class="min-w-0">
              <div class="text-sm font-medium">启用片头首段缓存</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">按网盘、文件和版本缓存影片开头的片段。适用于夸克、UC、光鸭、迅雷、百度和 123 云盘的中转播放。直连网盘时不使用片头缓存。文件大小变化时仍可复用相同的片头。空间不足时先清理最久没用的缓存。</p>
            </div>
            <ToggleSwitch v-model="accelForm.head_cache_enabled" :disabled="!canWrite" />
          </div>

          <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div>
              <label class="mb-1.5 block text-xs font-medium">单文件片头大小 (MB, 2-64)</label>
              <Input v-model.number="accelForm.head_cache_mb_per_file" type="number" min="2" max="64" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium">总缓存上限 (MB, 64-8192)</label>
              <Input v-model.number="accelForm.head_cache_max_total_mb" type="number" min="64" max="8192" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium">预读并发分片数 (1-4)</label>
              <Input v-model.number="accelForm.prefetch_chunks" type="number" min="1" max="4" :disabled="!canWrite" />
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-2 pt-1">
            <Button size="sm" variant="outline" @click="loadAccelStats()">刷新统计</Button>
            <Button v-if="canWrite" size="sm" variant="outline" @click="handleClearHeadCache">清空片头缓存</Button>
          </div>

          <!-- v3.5.0-beta.4: 多路并发分片流式加速 + 共享热块磁盘缓存（随同一保存按钮提交） -->
          <div class="mt-4 space-y-3 border-t border-[hsl(var(--border))] pt-4">
            <div data-testid="accel-multichunk-block" class="space-y-3 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
              <div class="flex items-start justify-between gap-4">
                <div class="min-w-0">
                  <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用多路并发分片流式加速</div>
                  <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                    适用于百度 / 迅雷 / 夸克 / UC / 光鸭限速及 OpenList 海外盘的流式中转播放；小带宽纯 302 直连零触发，遇上游限流自动零断播退回单路。
                  </p>
                </div>
                <ToggleSwitch
                  v-model="accelForm.multichunk_enabled"
                  aria-label="启用多路并发分片流式加速"
                  :disabled="!canWrite || !accelLoaded"
                />
              </div>
              <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">并发路数</label>
                  <select
                    v-model.number="accelForm.multichunk_lanes"
                    aria-label="多路并发路数"
                    :disabled="!canWrite || !accelLoaded || !accelForm.multichunk_enabled"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))] disabled:opacity-50"
                  >
                    <option :value="0">跟随内存档位自动（推荐）</option>
                    <option :value="2">2 路并发</option>
                    <option :value="3">3 路并发</option>
                    <option :value="4">4 路并发</option>
                    <option v-if="accelForm.multichunk_lanes === 5" :value="5">5 路并发</option>
                    <option :value="6">6 路并发</option>
                  </select>
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单片分块大小</label>
                  <select
                    v-model.number="accelForm.multichunk_chunk_mb"
                    aria-label="单片分块大小"
                    :disabled="!canWrite || !accelLoaded || !accelForm.multichunk_enabled"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))] disabled:opacity-50"
                  >
                    <option :value="0">自动（推荐）</option>
                    <option :value="1">1 MB</option>
                    <option :value="2">2 MB</option>
                    <option :value="4">4 MB</option>
                  </select>
                </div>
              </div>
            </div>

            <div data-testid="accel-shared-block-cache-block" class="space-y-3 rounded-lg bg-[hsl(var(--muted))]/30 p-3">
              <div class="flex items-start justify-between gap-4">
                <div class="min-w-0">
                  <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用共享热块磁盘缓存（默认关闭，0 写盘）</div>
                  <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                    需配合上方「多路并发分片」生效，仅对夸克/UC 原画中转、百度/迅雷/光鸭/OpenList 等流式中转起效（纯 302 直连不触发、不写盘）；多人同看或常拖进度条且具备独立 SSD 缓存盘时建议开启，可点上方「刷新统计」查看命中与磁盘占用。
                  </p>
                </div>
                <ToggleSwitch
                  v-model="accelForm.shared_block_cache_enabled"
                  aria-label="启用共享热块磁盘缓存"
                  :disabled="!canWrite || !accelLoaded"
                />
              </div>
              <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div class="sm:col-span-2">
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">热块缓存独立目录（可选绝对路径）</label>
                  <Input
                    v-model="accelForm.shared_block_cache_dir"
                    aria-label="共享热块缓存目录"
                    placeholder="留空使用默认独立目录，如 /cache/stream_blocks"
                    :disabled="!canWrite || !accelLoaded || !accelForm.shared_block_cache_enabled"
                    class="h-8 font-mono text-xs"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">空间上限 (GB, 1-200)</label>
                  <Input
                    v-model.number="accelForm.shared_block_cache_max_gb"
                    aria-label="共享热块空间上限"
                    type="number"
                    min="1"
                    max="200"
                    :disabled="!canWrite || !accelLoaded || !accelForm.shared_block_cache_enabled"
                    class="h-8 text-xs"
                  />
                </div>
              </div>
            </div>
          </div>

          <div class="mt-4 space-y-3 border-t border-[hsl(var(--border))] pt-4">
            <div class="rounded-lg border border-amber-500/25 bg-amber-500/[0.06] px-3 py-2.5 text-xs leading-relaxed text-[hsl(var(--foreground)/0.88)]">
              <div class="font-medium text-amber-800 dark:text-amber-300">后台预读与预热说明（默认关闭 · 零多余网盘请求）</div>
              <p class="mt-1 text-[11.5px] text-[hsl(var(--muted-foreground))]">
                开启后可缩短首次起播和连播切集等待时间（通常快 0.5–2 秒），但会在后台提前向网盘发起额外请求，对 115 等风控较严的网盘存在触发限流或异常提醒的风险。建议场景：天翼 189 / 移动 139 / 123 / 阿里云盘或家庭内网少量片源可按需开启；115 主号、多子号分流或追求长期稳态的用户建议保持关闭。
              </p>
            </div>

            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
              <div class="min-w-0">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">新入库自动预读媒体信息（默认关闭）</div>
                <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  新影片入库后，优先复用已保存的影片参数；未命中时由后台逐个通知 Emby / Jellyfin 提前读取画质和音轨信息，缩短首次起播等待。若账号策略禁止播放（如主号仅存片），后台会自动快速跳过熔断。
                </p>
              </div>
              <ToggleSwitch
                v-model="firstPlayForm.mediainfo_preprobe_enabled"
                data-testid="toggle-mediainfo-preprobe"
                aria-label="新入库自动预读媒体信息"
                :disabled="!canWrite || !firstPlayLoaded"
              />
            </div>

            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
              <div class="min-w-0">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">播放 / 入库自动预热直链（默认关闭）</div>
                <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  入库或观看连续剧时，在后台提前向网盘申请下一集播放直链，让连播切集更快起播。为防风控，115 网盘始终跳过后台直链预热。
                </p>
              </div>
              <ToggleSwitch
                v-model="firstPlayForm.dl2_prewarm_enabled"
                data-testid="toggle-dl2-prewarm"
                aria-label="播放或入库自动预热直链"
                :disabled="!canWrite || !firstPlayLoaded"
              />
            </div>

            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/25 px-3 py-2.5">
              <div class="min-w-0">
                <div class="text-xs font-medium text-[hsl(var(--foreground))]">同步保存本地影片参数缓存文件（可随目录迁移）</div>
                <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  预读成功后零额外网盘流量，顺手把画质和音轨参数保存在同目录缓存文件里，重建媒体库或迁移设备时可秒级恢复，无需重新向网盘拉取。
                </p>
              </div>
              <ToggleSwitch v-model="firstPlayForm.write_sidecar_json" :disabled="!canWrite || !firstPlayLoaded" />
            </div>

            <details class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted))]/20 px-3 py-2">
              <summary class="cursor-pointer select-none text-xs font-medium text-[hsl(var(--foreground))]">
                风控护栏高级参数（触发上限 / 单批配额 / 延迟与盘间隔）
              </summary>
              <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单次触发上限（≤N 条变更，1-500）</label>
                  <Input v-model.number="firstPlayForm.max_changed_strm_trigger" type="number" min="1" max="500" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单批最多预探测条数（1-30）</label>
                  <Input v-model.number="firstPlayForm.max_batch_items" type="number" min="1" max="30" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">入库后延迟等待秒数（0-120）</label>
                  <Input v-model.number="firstPlayForm.delay_seconds" type="number" min="0" max="120" step="1" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">115 盘串行间隔秒数（3-30）</label>
                  <Input v-model.number="firstPlayForm.interval_115_seconds" type="number" min="3" max="30" step="0.5" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">其他网盘串行间隔秒数（2-30）</label>
                  <Input v-model.number="firstPlayForm.interval_other_seconds" type="number" min="2" max="30" step="0.5" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
              </div>
              <p class="mt-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                当单次新增/更新超过触发上限（如首次全量建库）时自动跳过预探测以保护网盘账号；运行期间严格单并发避让前台播放。
              </p>
            </details>
          </div>

          <template #footer>
            <div class="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                :disabled="!canWrite || (!accelLoaded && !firstPlayServerSnapshot) || savingAccelAndFirstPlay"
                @click="handleSaveAccelAndFirstPlay"
              >
                <Save class="mr-1 h-4 w-4" />
                {{ savingAccelAndFirstPlay ? '保存中...' : '保存加速与首播配置' }}
              </Button>
            </div>
          </template>
        </SettingCard>
      </div>
    </div>
  </div>
</template>
