<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Archive, BookmarkPlus, Bot, FolderCog, FolderSync, FolderTree, LayoutGrid, ListChecks, Radar, RefreshCw, ScanSearch } from 'lucide-vue-next'

import AiConfigSection from '@/components/business/monitor/AiConfigSection.vue'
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

type TabKey = 'sources' | 'tasks' | 'templates' | 'board' | 'redundant' | 'repair' | 'rules' | 'identify' | 'ai'

const TABS: { key: TabKey; label: string; icon: typeof Radar }[] = [
  { key: 'sources', label: '监控源', icon: Radar },
  { key: 'tasks', label: '整理任务', icon: ListChecks },
  { key: 'templates', label: '任务模板', icon: BookmarkPlus },
  { key: 'board', label: '整理看板', icon: LayoutGrid },
  { key: 'redundant', label: '冗余区', icon: Archive },
  { key: 'repair', label: '库内重整', icon: FolderSync },
  { key: 'rules', label: '分类规则', icon: FolderTree },
  { key: 'identify', label: '识别测试', icon: ScanSearch },
  { key: 'ai', label: 'AI 兜底', icon: Bot },
]

const route = useRoute()
const validTabs: TabKey[] = ['sources', 'tasks', 'templates', 'board', 'redundant', 'repair', 'rules', 'identify', 'ai']
function resolveTab(val: unknown): TabKey {
  const s = String(val || '') as TabKey
  return validTabs.includes(s) ? s : 'sources'
}

const activeTab = ref<TabKey>(resolveTab(route.query.tab))
const repairInitialMode = ref<'repair' | 'variety_renumber'>(
  String(route.query.sub || '') === 'variety' ? 'variety_renumber' : 'repair',
)
watch(
  () => route.query.tab,
  (val) => {
    const t = String(val || '') as TabKey
    if (validTabs.includes(t)) activeTab.value = t
  },
)
watch(
  () => route.query.sub,
  (val) => {
    if (String(val || '') === 'variety') repairInitialMode.value = 'variety_renumber'
  },
)

const refreshKeys = reactive<Record<TabKey, number>>({ sources: 0, tasks: 0, templates: 0, board: 0, redundant: 0, repair: 0, rules: 0, identify: 0, ai: 0 })

const activeLabel = computed(() => TABS.find((tab) => tab.key === activeTab.value)?.label ?? '')

function refreshActive() {
  refreshKeys[activeTab.value] += 1
}

function switchTab(tab: TabKey) {
  activeTab.value = tab
}

function openVarietyRenumber() {
  repairInitialMode.value = 'variety_renumber'
  activeTab.value = 'repair'
}
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="监控整理"
      subtitle="监控目录变动、按规则整理入库、维护分类规则并调试 TMDB / AI 兜底识别"
      :icon="FolderCog"
    >
      <template #actions>
        <Button v-if="activeTab !== 'identify'" variant="outline" size="sm" @click="refreshActive">
          <RefreshCw class="mr-1.5 h-4 w-4" />
          刷新{{ activeLabel }}
        </Button>
      </template>

      <template #tabs>
        <div class="mp-tabs">
          <button
            v-for="tab in TABS"
            :key="tab.key"
            type="button"
            class="mp-tab"
            :class="{ 'mp-tab--active': activeTab === tab.key }"
            @click="activeTab = tab.key"
          >
            <component :is="tab.icon" class="h-4 w-4" />
            <span>{{ tab.label }}</span>
          </button>
        </div>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <MonitorSourcesSection v-show="activeTab === 'sources'" :key="`sources-${refreshKeys.sources}`" />
        <OrganizeTasksSection
          v-show="activeTab === 'tasks'"
          :key="`tasks-${refreshKeys.tasks}`"
          @open-variety-renumber="openVarietyRenumber"
        />
        <ItemTemplatesSection v-if="activeTab === 'templates'" :key="`templates-${refreshKeys.templates}`" />
        <OrganizeBoardSection v-if="activeTab === 'board'" :key="`board-${refreshKeys.board}`" />
        <RedundantSection v-if="activeTab === 'redundant'" :key="`redundant-${refreshKeys.redundant}`" />
        <LibraryRepairSection
          v-if="activeTab === 'repair'"
          :key="`repair-${refreshKeys.repair}`"
          :initial-mode="repairInitialMode"
        />
        <CategoryRulesSection v-show="activeTab === 'rules'" :key="`rules-${refreshKeys.rules}`" />
        <IdentifyTestSection v-show="activeTab === 'identify'" :key="`identify-${refreshKeys.identify}`" @open-ai-config="switchTab('ai')" />
        <AiConfigSection v-show="activeTab === 'ai'" :key="`ai-${refreshKeys.ai}`" />
      </div>
    </div>
  </div>
</template>
