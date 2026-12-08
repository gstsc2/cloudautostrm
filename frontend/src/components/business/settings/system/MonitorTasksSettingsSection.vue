<script setup lang="ts">
import { useRouter } from 'vue-router'
import { FolderTree, HardDrive } from 'lucide-vue-next'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import { Button } from '@/components/ui/button'

const router = useRouter()
</script>

<template>
  <div class="space-y-4">
    <!-- 聚焦主区：监控与整理目录 -->
    <section class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 class="text-sm font-semibold text-[hsl(var(--foreground))]">监控与整理目录</h2>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            每个目录卡一体化配置源路径、入库目标库、整理动作与后处理（删除目录卡会自动清理未被其他任务共用的监控源）
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            class="h-8 rounded-xl text-xs"
            @click="router.push('/drives')"
          >
            <HardDrive class="mr-1.5 h-3.5 w-3.5" />
            管理网盘账号
          </Button>
          <Button
            size="sm"
            variant="outline"
            class="h-8 rounded-xl text-xs"
            @click="router.push('/settings?section=category_rules')"
          >
            <FolderTree class="mr-1.5 h-3.5 w-3.5" />
            前往分类规则
          </Button>
        </div>
      </div>

      <OrganizeTasksSection />
    </section>
  </div>
</template>
