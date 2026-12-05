<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Activity, Database, FileSearch, RefreshCw } from 'lucide-vue-next'

import LibraryHealthSection from '@/components/business/mediaTargets/LibraryHealthSection.vue'
import MediaTargetsSection from '@/components/business/mediaTargets/MediaTargetsSection.vue'
import StrmScrapeSection from '@/components/business/scrape/StrmScrapeSection.vue'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { Button } from '@/components/ui/button'

type MediaTab = 'scrape' | 'health' | 'targets'

const MEDIA_RAIL_ITEMS: SettingsSubRailItem[] = [
  { key: 'scrape', label: 'NFO 刮削', description: '扫描本地 STRM 补全 NFO 与海报', icon: FileSearch },
  { key: 'health', label: '库健康周报', description: '缺集、孤立与异常巡检周报', icon: Activity },
  { key: 'targets', label: '媒体库目标', description: 'Emby / Plex / 飞牛连接配置', icon: Database },
]

const route = useRoute()
const router = useRouter()

function resolveTab(val: unknown): MediaTab {
  const s = String(val || '')
  if (s === 'scrape' || s === 'health' || s === 'targets') return s
  return 'scrape'
}

const activeTab = ref<MediaTab>(resolveTab(route.query.tab))
watch(
  () => route.query.tab,
  (val) => {
    const s = String(val || '')
    if (s === 'scrape' || s === 'health' || s === 'targets') activeTab.value = s
  },
)

function selectTab(tab: MediaTab) {
  activeTab.value = tab
  void router.replace({ path: route.path, query: { ...route.query, tab } })
}

const refreshKey = ref(0)
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="媒体库与刮削补全"
      subtitle="统一管理本地 STRM 的 NFO 与海报刮削、每周库健康巡检周报，以及 Emby / Plex / 飞牛影视连接目标"
      :icon="Database"
    >
      <template #actions>
        <Button variant="outline" size="sm" @click="refreshKey += 1">
          <RefreshCw class="mr-1.5 h-4 w-4" />
          刷新
        </Button>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <SettingsSubRail
            :items="MEDIA_RAIL_ITEMS"
            :model-value="activeTab"
            :top-divider="false"
            aria-label="媒体库与刮削补全导航"
            @update:model-value="selectTab($event as MediaTab)"
          >
            <StrmScrapeSection v-if="activeTab === 'scrape'" :key="`scrape-${refreshKey}`" />
            <LibraryHealthSection v-else-if="activeTab === 'health'" :key="`health-${refreshKey}`" />
            <MediaTargetsSection v-else :key="`targets-${refreshKey}`" />
          </SettingsSubRail>
        </PageFrame>
      </div>
    </div>
  </div>
</template>
