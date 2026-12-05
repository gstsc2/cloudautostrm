<script setup lang="ts">
import { FolderCog } from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import MonitorTasksSettingsSection from '@/components/business/settings/system/MonitorTasksSettingsSection.vue'
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="监控与整理目录"
      subtitle="集中管理存储网盘浏览与自动监控整理目录卡，一站配置源路径、入库目标库、整理动作与后处理"
      :icon="FolderCog"
    />
    <div class="mx-auto w-full max-w-[1440px] flex-1 overflow-y-auto px-4 py-4 pb-24 sm:px-6">
      <PageFrame>
        <MonitorTasksSettingsSection />
      </PageFrame>
    </div>
  </div>
</template>
