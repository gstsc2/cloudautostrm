<script setup lang="ts">
import { Globe } from 'lucide-vue-next'
import Dl302Section from '@/components/business/settings/Dl302Section.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="302 代理与 STRM"
      subtitle="配置内置 dl302 直链转发、CAS 索引同步任务与 STRM 媒体库文件生成"
      :icon="Globe"
    />
    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <Dl302Section />
      </div>
    </div>
  </div>
</template>
