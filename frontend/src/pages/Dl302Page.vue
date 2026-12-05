<script setup lang="ts">
import { Globe } from 'lucide-vue-next'
import Dl302Section from '@/components/business/settings/Dl302Section.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="播放与 302"
      subtitle="内置 dl302 直链转发与反代、CAS 索引同步、STRM 生成运维，以及播放统计 / 会话日志 / 播放质量"
      :icon="Globe"
    />
    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <Dl302Section />
        </PageFrame>
      </div>
    </div>
  </div>
</template>
