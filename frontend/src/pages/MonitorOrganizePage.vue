<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Archive,
  BookmarkPlus,
  ChevronDown,
  FolderCog,
  FolderSync,
  FolderTree,
  LayoutGrid,
  ListChecks,
  Radar,
  RefreshCw,
  ScanSearch,
  Wrench,
} from 'lucide-vue-next'

import CategoryRulesSection from '@/components/business/monitor/CategoryRulesSection.vue'
import IdentifyTestSection from '@/components/business/monitor/IdentifyTestSection.vue'
import ItemTemplatesSection from '@/components/business/monitor/ItemTemplatesSection.vue'
import LibraryRepairSection from '@/components/business/tools/LibraryRepairSection.vue'
import MonitorSourcesSection from '@/components/business/monitor/MonitorSourcesSection.vue'
import OrganizeBoardSection from '@/components/business/monitor/OrganizeBoardSection.vue'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import RedundantSection from '@/components/business/monitor/RedundantSection.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { Button } from '@/components/ui/button'

type TabKey = 'tasks' | 'sources' | 'repair' | 'board' | 'rules' | 'templates' | 'redundant' | 'identify'

const PRIMARY_TABS: { key: TabKey; label: string; icon: typeof Radar }[] = [
  { key: 'tasks', label: '监控与整理', icon: ListChecks },
  { key: 'repair', label: '库内重整', icon: FolderSync },
  { key: 'board', label: '计划校对', icon: LayoutGrid },
]

const TOOL_TABS: { key: TabKey; label: string; desc: string; icon: typeof Radar }[] = [
  { key: 'sources', label: '监控源管理', desc: '高级视图：批量查看、扫描或清理独立监控源', icon: Radar },
  { key: 'rules', label: '分类规则', desc: '电影 / 剧集二级目录归类规则', icon: FolderTree },
  { key: 'templates', label: '任务模板', desc: '可复用的监控与整理套装模板', icon: BookmarkPlus },
  { key: 'redundant', label: '冗余区', desc: '重复或洗版移入的冗余文件清理', icon: Archive },
  { key: 'identify', label: '识别测试', desc: '单文件名测试三阶识别与 TMDB 命中', icon: ScanSearch },
]

const ALL_TABS = [...PRIMARY_TABS, ...TOOL_TABS]

/**
 * AI 兜底识别配置由「监控整理」与「AI 助手」共用，唯一入口收敛到「设置 → AI 识别配置」；
 * 旧书签 ?tab=ai 自动跳转到设置页对应分区。
 */
const AI_CONFIG_PATH = '/settings?section=ai'

const route = useRoute()
const router = useRouter()
const validTabs: TabKey[] = ALL_TABS.map((tab) => tab.key)
const toolKeys = new Set<TabKey>(TOOL_TABS.map((t) => t.key))

function resolveTab(val: unknown): TabKey {
  const s = String(val || '') as TabKey
  return validTabs.includes(s) ? s : 'tasks'
}

function openAiConfig() {
  void router.push(AI_CONFIG_PATH)
}

if (String(route.query.tab || '') === 'ai') {
  void router.replace(AI_CONFIG_PATH)
}

const activeTab = ref<TabKey>(resolveTab(route.query.tab))
const repairInitialMode = ref<'repair' | 'variety_renumber'>(
  String(route.query.sub || '') === 'variety' ? 'variety_renumber' : 'repair',
)
const repairInitialAccountId = computed<number | null>(() => {
  const n = Number(route.query.account_id)
  return Number.isFinite(n) && n > 0 ? n : null
})
const repairInitialPath = computed<string>(() => String(route.query.path || '').trim())
const toolsMenuOpen = ref(false)
const toolsMenuRef = ref<HTMLElement | null>(null)

const activeToolTab = computed(() => (toolKeys.has(activeTab.value) ? TOOL_TABS.find((t) => t.key === activeTab.value) : null))

function selectTab(tab: TabKey) {
  activeTab.value = tab
  toolsMenuOpen.value = false
  const nextQuery: Record<string, any> = { ...route.query, tab }
  if (tab !== 'repair') delete nextQuery.sub
  void router.replace({ path: route.path, query: nextQuery })
}

watch(
  () => route.query.tab,
  (val) => {
    const t = String(val || '')
    if (t === 'ai') {
      openAiConfig()
      return
    }
    if (validTabs.includes(t as TabKey)) activeTab.value = t as TabKey
  },
)
watch(
  () => route.query.sub,
  (val) => {
    if (String(val || '') === 'variety') repairInitialMode.value = 'variety_renumber'
  },
)

const refreshKeys = reactive<Record<TabKey, number>>({
  tasks: 0,
  sources: 0,
  repair: 0,
  board: 0,
  rules: 0,
  templates: 0,
  redundant: 0,
  identify: 0,
})

const activeLabel = computed(() => ALL_TABS.find((tab) => tab.key === activeTab.value)?.label ?? '')

function refreshActive() {
  refreshKeys[activeTab.value] += 1
}

function handleDocumentClick(e: MouseEvent) {
  if (toolsMenuOpen.value && toolsMenuRef.value && !toolsMenuRef.value.contains(e.target as Node)) {
    toolsMenuOpen.value = false
  }
}

onMounted(() => document.addEventListener('mousedown', handleDocumentClick))
onBeforeUnmount(() => document.removeEventListener('mousedown', handleDocumentClick))
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="监控整理"
      subtitle="一站式配置监控目录与自动整理任务，支持库内重整与计划校对；监控源高级视图与规则工具收于「规则与工具」"
      :icon="FolderCog"
    >
      <template #actions>
        <Button v-if="activeTab !== 'identify'" variant="outline" size="sm" @click="refreshActive">
          <RefreshCw class="mr-1.5 h-4 w-4" />
          刷新{{ activeLabel }}
        </Button>
      </template>

      <template #tabs>
        <div class="flex flex-wrap items-center gap-2">
          <div class="mp-tabs">
            <button
              v-for="tab in PRIMARY_TABS"
              :key="tab.key"
              type="button"
              class="mp-tab"
              :class="{ 'mp-tab--active': activeTab === tab.key }"
              @click="selectTab(tab.key)"
            >
              <component :is="tab.icon" class="h-4 w-4" />
              <span>{{ tab.label }}</span>
            </button>
          </div>

          <!-- 二级「规则与工具」收纳菜单 -->
          <div ref="toolsMenuRef" class="relative">
            <button
              type="button"
              class="inline-flex h-9 items-center gap-1.5 rounded-xl border px-3 text-xs font-medium transition-all cursor-pointer"
              :class="
                activeToolTab
                  ? 'border-[hsl(var(--primary)/0.5)] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] font-semibold'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
              "
              @click="toolsMenuOpen = !toolsMenuOpen"
            >
              <component :is="activeToolTab ? activeToolTab.icon : Wrench" class="h-3.5 w-3.5" />
              <span>{{ activeToolTab ? `工具：${activeToolTab.label}` : '规则与工具' }}</span>
              <ChevronDown
                class="h-3.5 w-3.5 opacity-70 transition-transform duration-150"
                :class="toolsMenuOpen ? 'rotate-180' : ''"
              />
            </button>

            <div
              v-if="toolsMenuOpen"
              class="cinema-dropdown absolute left-0 top-[calc(100%+8px)] z-40 w-64 p-1.5 sm:left-auto sm:right-0"
            >
              <button
                v-for="tool in TOOL_TABS"
                :key="tool.key"
                type="button"
                class="flex w-full items-start gap-2.5 rounded-xl px-3 py-2 text-left transition-colors cursor-pointer"
                :class="
                  activeTab === tool.key
                    ? 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                    : 'text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))]'
                "
                @click="selectTab(tool.key)"
              >
                <component :is="tool.icon" class="mt-0.5 h-4 w-4 shrink-0" />
                <div class="min-w-0">
                  <div class="text-xs font-medium">{{ tool.label }}</div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ tool.desc }}</div>
                </div>
              </button>
            </div>
          </div>
        </div>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <MonitorSourcesSection v-show="activeTab === 'sources'" :key="`sources-${refreshKeys.sources}`" />
        <OrganizeTasksSection v-show="activeTab === 'tasks'" :key="`tasks-${refreshKeys.tasks}`" />
        <ItemTemplatesSection v-if="activeTab === 'templates'" :key="`templates-${refreshKeys.templates}`" />
        <OrganizeBoardSection v-if="activeTab === 'board'" :key="`board-${refreshKeys.board}`" />
        <RedundantSection v-if="activeTab === 'redundant'" :key="`redundant-${refreshKeys.redundant}`" />
        <!-- 识别与规则区快捷互通条（对齐规则集中体验：一键横跳全局转存/正则/TMDB 模板） -->
        <div
          v-if="activeTab === 'rules' || activeTab === 'identify'"
          class="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.72)] px-4 py-2.5 text-xs"
        >
          <span class="text-[hsl(var(--muted-foreground))]">关联识别与命名规则：</span>
          <div class="flex flex-wrap items-center gap-3">
            <button
              type="button"
              class="font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
              @click="router.push('/settings?section=magic_regex&sub=identify_words')"
            >
              全局自定义识别词 →
            </button>
            <button
              type="button"
              class="font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
              @click="router.push('/settings?section=magic_regex')"
            >
              设置 · 重命名正则规则 →
            </button>
            <button
              type="button"
              class="font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
              @click="router.push('/settings?section=tmdb')"
            >
              设置 · TMDB 命名模板 →
            </button>
            <button
              type="button"
              class="font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
              @click="router.push('/tasks')"
            >
              追剧任务 · 调度与转存策略 →
            </button>
          </div>
        </div>

        <LibraryRepairSection
          v-if="activeTab === 'repair'"
          :key="`repair-${refreshKeys.repair}`"
          :initial-mode="repairInitialMode"
          :initial-account-id="repairInitialAccountId"
          :initial-path="repairInitialPath"
        />
        <CategoryRulesSection v-show="activeTab === 'rules'" :key="`rules-${refreshKeys.rules}`" />
        <IdentifyTestSection v-show="activeTab === 'identify'" :key="`identify-${refreshKeys.identify}`" @open-ai-config="openAiConfig" />
      </div>
    </div>
  </div>
</template>
