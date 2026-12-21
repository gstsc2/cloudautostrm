<script setup lang="ts">
import { computed, defineAsyncComponent, provide } from 'vue'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Globe, RefreshCw } from 'lucide-vue-next'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import LongJobProgressBar from '@/components/common/LongJobProgressBar.vue'
import { DL302_CTX_KEY, useDl302State, type Dl302Mode } from './dl302/useDl302State'
import { registerSettingsDirtyChecker } from '@/composables/useSettingsDirtyGuard'

const PlaybackQualityTab = defineAsyncComponent(() => import('@/components/business/playback/PlaybackQualityTab.vue'))
const PlaybackSessionsTab = defineAsyncComponent(() => import('@/components/business/playback/PlaybackSessionsTab.vue'))
const PlaybackTelemetryTab = defineAsyncComponent(() => import('@/components/business/playback/PlaybackTelemetryTab.vue'))
const Dl302RoutingPanel = defineAsyncComponent(() => import('./dl302/Dl302RoutingPanel.vue'))
const Dl302QuarkPanel = defineAsyncComponent(() => import('./dl302/Dl302QuarkPanel.vue'))
const Dl302CasPanel = defineAsyncComponent(() => import('./dl302/Dl302CasPanel.vue'))
const Dl302WebDavPanel = defineAsyncComponent(() => import('./dl302/Dl302WebDavPanel.vue'))
const Dl302ReverseProxyPanel = defineAsyncComponent(() => import('./dl302/Dl302ReverseProxyPanel.vue'))
const Dl302StrmOpsPanel = defineAsyncComponent(() => import('./dl302/Dl302StrmOpsPanel.vue'))

const props = withDefaults(
  defineProps<{
    mode?: Dl302Mode
  }>(),
  { mode: 'full' },
)

const ctx = useDl302State(props)
provide(DL302_CTX_KEY, ctx)
registerSettingsDirtyChecker(
  () => ctx.hasUnsavedChanges.value,
  () => ctx.discardUnsavedChanges(),
)

const {
  loading,
  loadPage,
  PRIMARY_TABS,
  activePrimaryTab,
  handlePrimaryTabSelect,
  ANALYTICS_SUB_TABS,
  ADVANCED_SUB_TABS,
  activeTab,
  handleTabSelect,
  POLICY_SUB_TABS,
  policySubTab,
  selectPolicySubTab,
  strmLongJob,
} = ctx

const POLICY_SUB_DESCRIPTIONS: Record<string, string> = {
  routes: '10 大网盘 302 直链/多路流代路由、一键探针与播放加速',
  quark: '123 / 光鸭传输兜底与夸克 / UC 三模式 302 播放策略',
  webdav: '只读媒体库 /dav/ 与多子账号 302 直连',
  cas: '跨盘零流量秒传备源，主盘限速或失效时自动切盘播放',
  proxy: '不改内网 .strm，让外网 Emby/Jellyfin 经 8097 自动 302 直连网盘',
}

const policyRailItems = computed<SettingsSubRailItem[]>(() =>
  POLICY_SUB_TABS.map((sub) => ({
    key: sub.key,
    label: sub.label,
    description: POLICY_SUB_DESCRIPTIONS[sub.key],
    icon: sub.icon,
    badge: sub.advanced ? '进阶' : undefined,
  })),
)
</script>

<template>
  <div :class="props.mode === 'full' ? 'mx-auto max-w-6xl' : 'w-full'">
    <!-- Header（仅 full 独立页展示；三路归位时由宿主页面提供精简头） -->
    <div v-if="props.mode === 'full'" class="mb-5 flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="inline-flex items-center gap-2 text-xl font-bold text-[hsl(var(--foreground))]">
          <Globe class="h-5 w-5 text-[var(--apple-gold)]" />
          <span>302 代理</span>
        </h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">DL302 直连 / 反代、跨盘秒传与 STRM 生成</p>
      </div>
      <Button variant="outline" size="sm" :disabled="loading" @click="loadPage">
        <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': loading }" />
        刷新页面
      </Button>
    </div>

    <!-- 4 主 Tab（仅 full 模式显示） -->
    <div v-if="props.mode === 'full'" class="mb-4 flex overflow-x-auto overscroll-x-contain">
      <div class="mp-tabs">
        <button
          v-for="tab in PRIMARY_TABS"
          :key="tab.key"
          type="button"
          class="mp-tab shrink-0"
          :class="activePrimaryTab === tab.key ? 'mp-tab--active' : ''"
          @click="handlePrimaryTabSelect(tab.key)"
        >
          <component :is="tab.icon" class="h-4 w-4" />
          {{ tab.label }}
        </button>
      </div>
    </div>

    <!-- 播放分析二级切换（full 或 analytics 模式） -->
    <div v-if="activePrimaryTab === 'analytics' && (props.mode === 'full' || props.mode === 'analytics')" class="mb-5 flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <button
          v-for="sub in ANALYTICS_SUB_TABS"
          :key="sub.key"
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
          :class="
            activeTab === sub.key
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] font-semibold'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
          "
          @click="handleTabSelect(sub.key)"
        >
          <component :is="sub.icon" class="h-3.5 w-3.5" />
          {{ sub.label }}
        </button>
      </div>
    </div>

    <!-- 进阶工具二级切换（仅 full 模式） -->
    <div v-if="props.mode === 'full' && activePrimaryTab === 'advanced'" class="mb-5 flex flex-wrap items-center gap-2">
      <button
        v-for="sub in ADVANCED_SUB_TABS"
        :key="sub.key"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
        :class="
          activeTab === sub.key
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] font-semibold'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
        "
        @click="handleTabSelect(sub.key)"
      >
        <component :is="sub.icon" class="h-3.5 w-3.5" />
        {{ sub.label }}
      </button>
      <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
        普通 STRM + 302 播放无需配置此页，仅在使用旧版秒传迁移或 8097 透明反代时按需开启
      </span>
    </div>

    <!-- policy 模式：标题 + SettingsSubRail（与其它设置分区统一） -->
    <div v-if="props.mode === 'policy'" class="mb-5">
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">播放与 302</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        管理网盘播放策略、WebDAV、跨盘秒传与播放器反代。
      </p>
    </div>

    <component
      :is="props.mode === 'policy' ? SettingsSubRail : 'div'"
      v-bind="
        props.mode === 'policy'
          ? { items: policyRailItems, modelValue: policySubTab, ariaLabel: '播放与 302 子设置' }
          : {}
      "
      @update:model-value="props.mode === 'policy' && selectPolicySubTab($event)"
    >
      <template v-if="props.mode === 'policy'" #rail-footer>
        <Button variant="outline" size="sm" class="h-8 px-2.5 text-xs lg:w-full" :disabled="loading" @click="loadPage">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新配置
        </Button>
      </template>

      <!-- Loading -->
      <div v-if="loading" class="space-y-4">
        <Skeleton v-for="i in 4" :key="i" class="h-28 w-full rounded-xl" />
      </div>

      <template v-else>
        <LongJobProgressBar
          class="mb-4"
          :running="strmLongJob.running.value"
          label="STRM 同步 / 对账"
          :stage="strmLongJob.stage.value"
          :done="strmLongJob.done.value"
          :total="strmLongJob.total.value"
          :percent="strmLongJob.percent.value"
          :message="strmLongJob.message.value"
          :elapsed-sec="strmLongJob.elapsedSec.value"
          :eta-sec="strmLongJob.etaSec.value"
          :error-message="strmLongJob.errorMessage.value"
          :cancellable="true"
          @cancel="strmLongJob.cancel()"
        />

        <!-- T7: 播放质量回流看板 -->
        <div v-if="activeTab === 'quality'" class="space-y-6">
          <PlaybackQualityTab />
        </div>

        <!-- 302 播放遥测（原「订阅与播放」页迁入） -->
        <div v-if="activeTab === 'telemetry'" class="space-y-6">
          <PlaybackTelemetryTab />
        </div>

        <!-- 播放会话日志（修复 analytics 模式下点击播放日志白屏） -->
        <div v-if="activeTab === 'sessions'" class="space-y-4">
          <PlaybackSessionsTab />
        </div>

        <!-- ================= 302 设置与播放加速 ================= -->
        <div v-show="activeTab === 'dl302'" class="w-full space-y-5">
          <Dl302RoutingPanel />
          <Dl302QuarkPanel />
        </div>

        <!-- ================= 内置只读 WebDAV（/dav/ 外网直连） ================= -->
        <Dl302WebDavPanel v-if="props.mode === 'policy' && policySubTab === 'webdav'" />

        <!-- ================= CAS 管理（含弹窗与自动化任务） ================= -->
        <Dl302CasPanel v-if="props.mode === 'policy' ? policySubTab === 'cas' : activeTab === 'cas'" />

        <!-- ================= 反代设置 ================= -->
        <Dl302ReverseProxyPanel v-if="props.mode === 'policy' || props.mode === 'full'" />

        <!-- ================= STRM 运维与播放会话日志 ================= -->
        <Dl302StrmOpsPanel v-if="props.mode === 'strm' || props.mode === 'full'" />
      </template>
    </component>
  </div>
</template>
