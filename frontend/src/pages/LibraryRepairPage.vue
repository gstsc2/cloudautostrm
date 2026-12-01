<script setup lang="ts">
import { Wrench } from 'lucide-vue-next'
import LibraryRepairSection from '@/components/business/tools/LibraryRepairSection.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="库内重整"
      subtitle="扫描已入库媒体目录，预览历史分裂目录合并与重命名差异，人工确认后执行并支持一键回滚。"
      :icon="Wrench"
    />
    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <LibraryRepairSection />
      </div>
    </div>
  </div>
</template>
