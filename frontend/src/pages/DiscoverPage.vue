<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { Compass } from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import MediaDiscover from '@/components/business/drama/MediaDiscover.vue'
import DramaTaskLauncher from '@/components/business/drama/DramaTaskLauncher.vue'
import { useDramaTaskLauncher } from '@/composables/useDramaTaskLauncher'
import type { DramaTaskPreset } from '@/types/dramaLauncher'

const route = useRoute()
const initialQuery = computed(() => String(route.query.q || ''))
const launcher = useDramaTaskLauncher()

function openCreateWithTMDB(payload: DramaTaskPreset) {
  launcher.openFromPreset(payload)
}
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="影视发现"
      subtitle="浏览豆瓣热门榜单或搜索 TMDB 影视库，一键加入自动追更"
      :icon="Compass"
    />

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <MediaDiscover :initial-query="initialQuery" :tracked-keys="launcher.trackedKeys.value" @add-task="openCreateWithTMDB" />
        </PageFrame>
      </div>
    </div>

    <DramaTaskLauncher :launcher="launcher" />
  </div>
</template>
