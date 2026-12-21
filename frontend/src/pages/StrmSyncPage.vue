<script setup lang="ts">
import { FileCode2 } from 'lucide-vue-next'
import Dl302Section from '@/components/business/settings/Dl302Section.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="STRM 同步"
      subtitle="为已接入网盘生成、同步与巡检本地 .strm 播放索引文件（302 播放策略已归入「系统设置 → 播放与 302 策略」，播放记录已归入「运维与日志」）"
      :icon="FileCode2"
    />
    <div class="px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-[1680px]">
        <PageFrame>
          <Dl302Section mode="strm" />
        </PageFrame>
      </div>
    </div>
  </div>
</template>
