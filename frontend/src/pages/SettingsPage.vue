<script setup lang="ts">
import { computed, ref, watch, markRaw, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Puzzle,
  Bell,
  Database,
  Clapperboard,
  Bot,
  Wand2,
  Search,
  Network,
  Settings,
  Image as ImageIcon,
  X,
} from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PluginsSection from '@/components/business/settings/PluginsSection.vue'
import NotificationsSection from '@/components/business/settings/NotificationsSection.vue'
import CacheSection from '@/components/business/settings/CacheSection.vue'
import TmdbSection from '@/components/business/settings/system/TmdbSection.vue'
import AiConfigSection from '@/components/business/monitor/AiConfigSection.vue'
import TransferAndRenameSection from '@/components/business/settings/system/TransferAndRenameSection.vue'
import ResourceSearchSection from '@/components/business/settings/system/ResourceSearchSection.vue'
import NetworkAndConnectionsSection from '@/components/business/settings/system/NetworkAndConnectionsSection.vue'
import LoginBackgroundSection from '@/components/business/settings/system/LoginBackgroundSection.vue'

type SettingsCategory = {
  key: string
  group: string
  label: string
  keywords: string[]
  icon: Component
  component: Component
}

const categories: SettingsCategory[] = [
  // 1. 识别与规则
  {
    key: 'tmdb',
    group: '识别与规则',
    label: 'TMDB 设置',
    keywords: ['tmdb', 'api', 'key', '模板', '刮削', '语言'],
    icon: markRaw(Clapperboard),
    component: markRaw(TmdbSection),
  },
  {
    key: 'ai',
    group: '识别与规则',
    label: 'AI 识别配置',
    keywords: ['ai', 'llm', 'opencode', 'deepseek', 'openai', '模型', '兜底'],
    icon: markRaw(Bot),
    component: markRaw(AiConfigSection),
  },
  {
    key: 'magic_regex',
    group: '识别与规则',
    label: '重命名正则规则',
    keywords: ['正则', '魔法', '重命名', 'regex', '规则', '命名'],
    icon: markRaw(Wand2),
    component: markRaw(TransferAndRenameSection),
  },
  // 2. 通知与搜索
  {
    key: 'notifications',
    group: '通知与搜索',
    label: '通知与企微应用',
    keywords: ['通知', '企微', '企业微信', '菜单', '飞书', 'telegram', 'bark', '推送', '模板', 'webpush'],
    icon: markRaw(Bell),
    component: markRaw(NotificationsSection),
  },
  {
    key: 'resource_search',
    group: '通知与搜索',
    label: '资源搜索与 HDHive',
    keywords: ['搜索', '聚影', 're0', 'hdhive', '盘搜', '签到', 'search'],
    icon: markRaw(Search),
    component: markRaw(ResourceSearchSection),
  },
  // 3. 网络与系统
  {
    key: 'outbound_proxy',
    group: '网络与系统',
    label: '网络与连接',
    keywords: ['代理', 'proxy', 'http', 'socks5', '透明代理', '网络', 'openlist', 'alist', '挂载'],
    icon: markRaw(Network),
    component: markRaw(NetworkAndConnectionsSection),
  },
  {
    key: 'plugins',
    group: '网络与系统',
    label: '插件管理',
    keywords: ['插件', 'plugin', '扩展', '自定义'],
    icon: markRaw(Puzzle),
    component: markRaw(PluginsSection),
  },
  {
    key: 'cache',
    group: '网络与系统',
    label: '缓存与维护',
    keywords: ['缓存', 'cache', 'lsdir', '清理', '数据库', '维护', 'vacuum'],
    icon: markRaw(Database),
    component: markRaw(CacheSection),
  },
  {
    key: 'login_background',
    group: '网络与系统',
    label: '登录页外观',
    keywords: ['登录', '背景', '壁纸', '外观', '豆瓣', '模糊'],
    icon: markRaw(ImageIcon),
    component: markRaw(LoginBackgroundSection),
  },
]

const GROUP_ORDER = ['识别与规则', '通知与搜索', '网络与系统'] as const

/** 已迁出设置页的分区：旧书签 /settings?section=xxx 自动跳转到新的唯一入口 */
const MOVED_SECTIONS: Record<string, string> = {
  subreq: '/tools/subscriptions-hub?tab=subreq',
  audit: '/logs?tab=audit',
  security: '/logs?tab=backup',
}

const route = useRoute()
const router = useRouter()
const validKeys = categories.map((c) => c.key)
const filterText = ref('')

function redirectMovedSection(value: unknown): boolean {
  const target = MOVED_SECTIONS[String(value || '')]
  if (!target) return false
  void router.replace(target)
  return true
}

function resolveKey(value: unknown): string {
  const key = String(value || '')
  if (key === 'transfer') return 'magic_regex'
  if (key === 'openlist') return 'outbound_proxy'
  return validKeys.includes(key) ? key : 'tmdb'
}

redirectMovedSection(route.query.section)
const activeKey = ref(resolveKey(route.query.section))

function selectSection(key: string) {
  activeKey.value = key
  void router.replace({ path: route.path, query: { ...route.query, section: key, sub: undefined } })
}

watch(
  () => route.query.section,
  (value) => {
    if (redirectMovedSection(value)) return
    const key = String(value || '')
    if (key === 'transfer') activeKey.value = 'magic_regex'
    else if (key === 'openlist') activeKey.value = 'outbound_proxy'
    else if (validKeys.includes(key)) activeKey.value = key
  },
)

const filteredCategories = computed(() => {
  const q = filterText.value.trim().toLowerCase()
  if (!q) return categories
  return categories.filter((c) => {
    const hay = `${c.label} ${c.group} ${c.key} ${c.keywords.join(' ')}`.toLowerCase()
    return hay.includes(q)
  })
})

const groupedCategories = computed(() => {
  const list = filteredCategories.value
  return GROUP_ORDER
    .map((groupName) => ({
      name: groupName,
      items: list.filter((c) => c.group === groupName),
    }))
    .filter((g) => g.items.length > 0)
})

const activeCategory = computed(() => categories.find((c) => c.key === activeKey.value) || categories[0])

const activeGroup = computed<string>(() => activeCategory.value?.group || GROUP_ORDER[0])

const activeGroupItems = computed(() => categories.filter((c) => c.group === activeGroup.value))

function selectGroup(groupName: string) {
  if (activeGroup.value === groupName) return
  const firstItem = categories.find((c) => c.group === groupName)
  if (firstItem) selectSection(firstItem.key)
}
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="系统设置"
      subtitle="按「识别与规则 / 通知与搜索 / 网络与系统」3 大分组管理全局配置（审计与安全凭据已统一收口至「运维与日志」）"
      :icon="Settings"
    />

    <!-- Mobile: search + two-level group/section segmented tabs -->
    <div class="space-y-2.5 border-b border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.65)] px-4 py-2.5 md:hidden">
      <div class="relative">
        <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
        <input
          v-model="filterText"
          type="text"
          placeholder="搜索设置项（如 TMDB、企微、代理、缓存）..."
          class="h-8 w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-8 pr-7 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
        />
        <button
          v-if="filterText"
          type="button"
          class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))]"
          @click="filterText = ''"
        >
          <X class="h-3.5 w-3.5" />
        </button>
      </div>

      <!-- 搜索态：按分组呈现匹配结果 -->
      <div v-if="filterText.trim()" class="space-y-2">
        <div v-for="grp in groupedCategories" :key="grp.name" class="space-y-1">
          <div class="px-0.5 text-[10.5px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))]">
            {{ grp.name }}
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="cat in grp.items"
              :key="cat.key"
              type="button"
              class="inline-flex shrink-0 items-center gap-1.5 rounded-full px-3 py-1 text-xs font-medium whitespace-nowrap transition-all"
              :class="activeKey === cat.key
                ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold'
                : 'border border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))]'"
              @click="selectSection(cat.key)"
            >
              <component :is="cat.icon" class="h-3.5 w-3.5" />
              {{ cat.label }}
            </button>
          </div>
        </div>
        <div v-if="!groupedCategories.length" class="py-1 text-center text-xs text-[hsl(var(--muted-foreground))]">
          未找到匹配的设置项
        </div>
      </div>

      <!-- 常态：与网页端一致的两级分类（一级 3 大分组分段栏 + 二级当前分组子项） -->
      <template v-else>
        <div class="grid grid-cols-3 gap-1 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.55)] p-1">
          <button
            v-for="grpName in GROUP_ORDER"
            :key="grpName"
            type="button"
            class="rounded-lg px-2 py-1.5 text-xs font-medium transition-all"
            :class="activeGroup === grpName
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-sm'
              : 'text-[hsl(var(--muted-foreground))]'"
            @click="selectGroup(grpName)"
          >
            {{ grpName }}
          </button>
        </div>
        <div class="flex items-center gap-1.5 overflow-x-auto pb-0.5 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
          <button
            v-for="cat in activeGroupItems"
            :key="cat.key"
            type="button"
            class="inline-flex shrink-0 items-center gap-1.5 rounded-full px-3 py-1 text-xs font-medium whitespace-nowrap transition-all"
            :class="activeKey === cat.key
              ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold'
              : 'border border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))]'"
            @click="selectSection(cat.key)"
          >
            <component :is="cat.icon" class="h-3.5 w-3.5" />
            {{ cat.label }}
          </button>
        </div>
      </template>
    </div>

    <!-- Content area (aligned with 1440px Swiss Editorial grid) -->
    <div class="mx-auto flex w-full max-w-[1440px] flex-1 gap-6 overflow-hidden px-4 py-6 sm:px-6">
      <!-- Desktop: Editorial sticky grouped sub-nav card with live search -->
      <aside class="hidden w-[240px] shrink-0 overflow-y-auto md:block">
        <div class="glass-card sticky top-0 space-y-3 p-2.5">
          <div class="relative">
            <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
            <input
              v-model="filterText"
              type="text"
              placeholder="搜索设置项..."
              class="h-8 w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.8)] pl-8 pr-7 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
            />
            <button
              v-if="filterText"
              type="button"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="filterText = ''"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>

          <nav v-if="groupedCategories.length" class="space-y-3">
            <div v-for="grp in groupedCategories" :key="grp.name" class="space-y-1">
              <div class="px-2.5 text-[10.5px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))]">
                {{ grp.name }}
              </div>
              <button
                v-for="cat in grp.items"
                :key="cat.key"
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-[13px] font-medium transition-all cursor-pointer"
                :class="activeKey === cat.key
                  ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold'
                  : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'"
                @click="selectSection(cat.key)"
              >
                <component :is="cat.icon" class="h-4 w-4 shrink-0" />
                <span class="truncate">{{ cat.label }}</span>
              </button>
            </div>
          </nav>

          <div v-else class="py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
            无匹配设置项
          </div>
        </div>
      </aside>

      <!-- Right content -->
      <main class="min-w-0 flex-1 overflow-y-auto">
        <div class="mx-auto max-w-5xl">
          <component :is="activeCategory.component" />
        </div>
      </main>
    </div>
  </div>
</template>
