<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Activity, Database, RefreshCw } from 'lucide-vue-next'

import LibraryHealthSection from '@/components/business/mediaTargets/LibraryHealthSection.vue'
import MediaTargetsSection from '@/components/business/mediaTargets/MediaTargetsSection.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { Button } from '@/components/ui/button'

const route = useRoute()
const activeTab = ref<'targets' | 'health'>(String(route.query.tab || '') === 'health' ? 'health' : 'targets')
watch(
  () => route.query.tab,
  (val) => {
    if (val === 'health' || val === 'targets') activeTab.value = val
  },
)
const refreshKey = ref(0)
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="媒体库目标"
      subtitle="管理自建 Emby / Plex / 飞牛影视媒体库，查看每周只读库健康巡检周报"
      :icon="Database"
    >
      <template #actions>
        <Button variant="outline" size="sm" @click="refreshKey += 1">
          <RefreshCw class="mr-1.5 h-4 w-4" />
          刷新
        </Button>
      </template>

      <template #tabs>
        <div class="mp-tabs">
          <button
            type="button"
            class="mp-tab"
            :class="{ 'mp-tab--active': activeTab === 'targets' }"
            @click="activeTab = 'targets'"
          >
            <Database class="h-4 w-4" />
            <span>媒体库目标</span>
          </button>
          <button
            type="button"
            class="mp-tab"
            :class="{ 'mp-tab--active': activeTab === 'health' }"
            @click="activeTab = 'health'"
          >
            <Activity class="h-4 w-4" />
            <span>库健康周报</span>
          </button>
        </div>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <MediaTargetsSection v-if="activeTab === 'targets'" :key="`targets-${refreshKey}`" />
        <LibraryHealthSection v-else :key="`health-${refreshKey}`" />
      </div>
    </div>
  </div>
</template>
