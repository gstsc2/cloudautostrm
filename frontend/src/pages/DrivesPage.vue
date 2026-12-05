<script setup lang="ts">
import { HardDrive } from 'lucide-vue-next'
import DriveAccountsSection from '@/components/business/settings/DriveAccountsSection.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="网盘账号"
      subtitle="统一管理 115 / 夸克 / 阿里云盘 / 天翼云盘 / UC / 迅雷等账号凭证、扫码登录与空间监控"
      :icon="HardDrive"
    />
    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <DriveAccountsSection />
        </PageFrame>
      </div>
    </div>
  </div>
</template>
