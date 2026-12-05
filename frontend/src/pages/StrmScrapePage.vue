<script setup lang="ts">
import { FileSearch } from 'lucide-vue-next'
import StrmScrapeSection from '@/components/business/scrape/StrmScrapeSection.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="NFO 刮削"
      subtitle="扫描本地 STRM 目录并独立补全 / 覆盖 Emby 兼容 NFO（含演员、导演、海报与背景图）"
      :icon="FileSearch"
    />

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <StrmScrapeSection />
        </PageFrame>
      </div>
    </div>
  </div>
</template>
