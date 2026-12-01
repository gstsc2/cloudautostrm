<script setup lang="ts">
import { ref, watch, markRaw, type Component } from 'vue'
import { useRoute } from 'vue-router'
import {
  Puzzle,
  Bell,
  Database,
  ScrollText,
  Clapperboard,
  Bot,
  Wand2,
  ArrowLeftRight,
  Search,
  FolderTree,
  Network,
  Settings,
  ShieldCheck,
  Inbox,
  Image as ImageIcon,
} from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PluginsSection from '@/components/business/settings/PluginsSection.vue'
import NotificationsSection from '@/components/business/settings/NotificationsSection.vue'
import SubreqSection from '@/components/business/settings/SubreqSection.vue'
import CacheSection from '@/components/business/settings/CacheSection.vue'
import AuditLogSection from '@/components/business/settings/AuditLogSection.vue'
import SecuritySection from '@/components/business/settings/SecuritySection.vue'
import TmdbSection from '@/components/business/settings/system/TmdbSection.vue'
import AiConfigSection from '@/components/business/monitor/AiConfigSection.vue'
import MagicRegexSection from '@/components/business/settings/system/MagicRegexSection.vue'
import TransferSection from '@/components/business/settings/system/TransferSection.vue'
import ResourceSearchSection from '@/components/business/settings/system/ResourceSearchSection.vue'
import OpenListSection from '@/components/business/settings/system/OpenListSection.vue'
import OutboundProxySection from '@/components/business/settings/system/OutboundProxySection.vue'
import LoginBackgroundSection from '@/components/business/settings/system/LoginBackgroundSection.vue'

type SettingsCategory = {
  key: string
  label: string
  icon: Component
  component: Component
}

const categories: SettingsCategory[] = [
  { key: 'plugins', label: '插件管理', icon: markRaw(Puzzle), component: markRaw(PluginsSection) },
  { key: 'notifications', label: '通知配置', icon: markRaw(Bell), component: markRaw(NotificationsSection) },
  { key: 'subreq', label: '订阅请求', icon: markRaw(Inbox), component: markRaw(SubreqSection) },
  { key: 'tmdb', label: 'TMDB 设置', icon: markRaw(Clapperboard), component: markRaw(TmdbSection) },
  { key: 'ai', label: 'AI 识别配置', icon: markRaw(Bot), component: markRaw(AiConfigSection) },
  { key: 'magic_regex', label: '重命名规则', icon: markRaw(Wand2), component: markRaw(MagicRegexSection) },
  { key: 'transfer', label: '转存设置', icon: markRaw(ArrowLeftRight), component: markRaw(TransferSection) },
  { key: 'resource_search', label: '资源搜索', icon: markRaw(Search), component: markRaw(ResourceSearchSection) },
  { key: 'openlist', label: 'OpenList', icon: markRaw(FolderTree), component: markRaw(OpenListSection) },
  { key: 'outbound_proxy', label: '出站代理', icon: markRaw(Network), component: markRaw(OutboundProxySection) },
  { key: 'login_background', label: '登录页外观', icon: markRaw(ImageIcon), component: markRaw(LoginBackgroundSection) },
  { key: 'cache', label: '缓存管理', icon: markRaw(Database), component: markRaw(CacheSection) },
  { key: 'security', label: '安全与凭据', icon: markRaw(ShieldCheck), component: markRaw(SecuritySection) },
  { key: 'audit', label: '审计日志', icon: markRaw(ScrollText), component: markRaw(AuditLogSection) },
]

const route = useRoute()
const validKeys = categories.map((c) => c.key)

function resolveKey(value: unknown): string {
  const key = String(value || '')
  return validKeys.includes(key) ? key : 'plugins'
}

const activeKey = ref(resolveKey(route.query.section))

watch(
  () => route.query.section,
  (value) => {
    const key = String(value || '')
    if (validKeys.includes(key)) activeKey.value = key
  },
)

const activeCategory = () => categories.find((c) => c.key === activeKey.value)!
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="系统设置"
      subtitle="配置插件、通知推送、TMDB 与 AI 识别、重命名规则、缓存及安全审计"
      :icon="Settings"
    />

    <!-- Mobile: wrapped pill tabs (F-082 unified no-clip wrapping) -->
    <div class="flex flex-wrap gap-1.5 border-b border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.65)] px-4 py-2.5 md:hidden">
      <button
        v-for="cat in categories"
        :key="cat.key"
        type="button"
        class="inline-flex shrink-0 items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-medium whitespace-nowrap transition-all"
        :class="activeKey === cat.key
          ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold'
          : 'border border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))]'"
        @click="activeKey = cat.key"
      >
        <component :is="cat.icon" class="h-3.5 w-3.5" />
        {{ cat.label }}
      </button>
    </div>

    <!-- Content area (aligned with 1440px Swiss Editorial grid) -->
    <div class="mx-auto flex w-full max-w-[1440px] flex-1 gap-6 overflow-hidden px-4 py-6 sm:px-6">
      <!-- Desktop: Editorial sticky sub-nav card -->
      <aside class="hidden w-[228px] shrink-0 md:block">
        <div class="glass-card sticky top-0 p-2.5">
          <nav class="flex flex-col gap-1">
            <button
              v-for="cat in categories"
              :key="cat.key"
              type="button"
              class="flex items-center gap-2.5 rounded-xl px-3.5 py-2.5 text-[13px] font-medium transition-all cursor-pointer"
              :class="activeKey === cat.key
                ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold'
                : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'"
              @click="activeKey = cat.key"
            >
              <component :is="cat.icon" class="h-4 w-4 shrink-0" />
              <span class="truncate">{{ cat.label }}</span>
            </button>
          </nav>
        </div>
      </aside>

      <!-- Right content -->
      <main class="min-w-0 flex-1 overflow-y-auto">
        <div class="mx-auto max-w-5xl">
          <component :is="activeCategory().component" />
        </div>
      </main>
    </div>
  </div>
</template>
