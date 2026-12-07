<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { AlertTriangle, FolderTree, HardDrive } from 'lucide-vue-next'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import { Button } from '@/components/ui/button'
import { fetchDL302Config } from '@/api/dl302'

const router = useRouter()
const strmGlobalEnabled = ref<boolean | null>(null)

onMounted(() => {
  fetchDL302Config()
    .then((cfg) => {
      strmGlobalEnabled.value = Boolean(cfg?.strm_enabled)
    })
    .catch(() => {
      strmGlobalEnabled.value = null
    })
})
</script>

<template>
  <div class="space-y-4">
    <!-- 跨页联动提醒（配置完监控/媒体目录后若全局 STRM 开关未开启，醒目引导） -->
    <div
      v-if="strmGlobalEnabled === false"
      class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-800 dark:text-amber-200"
    >
      <div class="flex items-start gap-2 min-w-0">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div class="space-y-0.5">
          <div class="font-semibold">全局「STRM 生成总开关」尚未开启（必选项）</div>
          <p class="opacity-90">配置完媒体整理目录后，还需前往开启 STRM 生成总开关，整理入库才会自动生成 .strm 文件。</p>
        </div>
      </div>
      <Button size="sm" variant="outline" class="shrink-0" @click="router.push('/drives/strm?sub=config')">
        前往开启 STRM
      </Button>
    </div>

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
