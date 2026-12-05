<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Archive,
  FolderCog,
  FolderSync,
  FolderTree,
  LayoutGrid,
  ListChecks,
  RefreshCw,
  ScanSearch,
} from 'lucide-vue-next'

import CategoryRulesSection from '@/components/business/monitor/CategoryRulesSection.vue'
import IdentifyTestSection from '@/components/business/monitor/IdentifyTestSection.vue'
import LibraryRepairSection from '@/components/business/tools/LibraryRepairSection.vue'
import OrganizeBoardSection from '@/components/business/monitor/OrganizeBoardSection.vue'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import RedundantSection from '@/components/business/monitor/RedundantSection.vue'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { Button } from '@/components/ui/button'

type TabKey = 'tasks' | 'repair' | 'board' | 'rules' | 'redundant' | 'identify'

const RAIL_ITEMS: SettingsSubRailItem[] = [
  { key: 'tasks', label: '监控与整理', description: '实时目录监控与自动归档任务', icon: ListChecks },
  { key: 'repair', label: '库内重整', description: '存量媒体库一键重命名与规范化', icon: FolderSync },
  { key: 'board', label: '计划校对', description: '待执行整理计划与人工校对看板', icon: LayoutGrid },
  { key: 'rules', label: '分类规则', description: '电影 / 剧集二级目录归类规则', icon: FolderTree, badge: '工具' },
  { key: 'redundant', label: '冗余区', description: '重复或洗版移入的冗余文件清理', icon: Archive, badge: '工具' },
  { key: 'identify', label: '识别测试', description: '单文件名三阶识别与 TMDB 命中', icon: ScanSearch, badge: '工具' },
]

/**
 * AI 兜底识别配置由「监控整理」与「AI 助手」共用，唯一入口收敛到「设置 → AI 识别配置」；
 * 旧书签 ?tab=ai 自动跳转到设置页对应分区。
 */
const AI_CONFIG_PATH = '/settings?section=ai'

const route = useRoute()
const router = useRouter()
const validTabs: TabKey[] = RAIL_ITEMS.map((tab) => tab.key as TabKey)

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

function selectTab(tab: TabKey) {
  activeTab.value = tab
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
  repair: 0,
  board: 0,
  rules: 0,
  redundant: 0,
  identify: 0,
})

const activeLabel = computed(() => RAIL_ITEMS.find((tab) => tab.key === activeTab.value)?.label ?? '')

function refreshActive() {
  refreshKeys[activeTab.value] += 1
}
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="监控整理"
      subtitle="一站式配置监控目录与自动整理任务，支持库内重整、计划校对、分类规则与冗余区清理"
      :icon="FolderCog"
    >
      <template #actions>
        <Button v-if="activeTab !== 'identify'" variant="outline" size="sm" @click="refreshActive">
          <RefreshCw class="mr-1.5 h-4 w-4" />
          刷新{{ activeLabel }}
        </Button>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <SettingsSubRail
            :items="RAIL_ITEMS"
            :model-value="activeTab"
            :top-divider="false"
            aria-label="监控整理功能导航"
            @update:model-value="selectTab($event as TabKey)"
          >
            <OrganizeTasksSection v-show="activeTab === 'tasks'" :key="`tasks-${refreshKeys.tasks}`" />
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
          </SettingsSubRail>
        </PageFrame>
      </div>
    </div>
  </div>
</template>
