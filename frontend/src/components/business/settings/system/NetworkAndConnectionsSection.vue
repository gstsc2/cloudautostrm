<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { FolderTree, Network } from 'lucide-vue-next'
import OutboundProxySection from '@/components/business/settings/system/OutboundProxySection.vue'
import OpenListSection from '@/components/business/settings/system/OpenListSection.vue'

type SubTab = 'proxy' | 'openlist'

const route = useRoute()
const router = useRouter()

function resolveSub(): SubTab {
  if (String(route.query.section || '') === 'openlist' || String(route.query.sub || '') === 'openlist') {
    return 'openlist'
  }
  return 'proxy'
}

const subTab = ref<SubTab>(resolveSub())

watch(
  () => [route.query.section, route.query.sub],
  () => {
    subTab.value = resolveSub()
  },
)

function selectSub(next: SubTab) {
  subTab.value = next
  void router.replace({
    path: route.path,
    query: { ...route.query, section: 'outbound_proxy', sub: next === 'openlist' ? 'openlist' : undefined },
  })
}
</script>

<template>
  <div class="space-y-4">
    <div class="mx-auto flex max-w-3xl flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.7)] px-3.5 py-2.5">
      <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
          :class="
            subTab === 'proxy'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('proxy')"
        >
          <Network class="h-3.5 w-3.5" />
          出站代理
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
          :class="
            subTab === 'openlist'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('openlist')"
        >
          <FolderTree class="h-3.5 w-3.5" />
          OpenList 对接
        </button>
      </div>
      <span class="text-[11px] text-[hsl(var(--muted-foreground))]">统一管理外部网络出口与服务挂载连接</span>
    </div>

    <OutboundProxySection v-if="subTab === 'proxy'" />
    <OpenListSection v-else />
  </div>
</template>
