<script setup lang="ts">
import { computed } from 'vue'
import { Button } from '@/components/ui/button'
import type { RoutingWorkbenchV2 } from '@/types/dl302'
import { describeProxyDetectionItem, normalizeProxyDetectionItems } from './proxyDetectionHelpers'

const props = defineProps<{ state: RoutingWorkbenchV2; trusted: string[] }>()
defineEmits<{ trust: [address: string] }>()

const fromPlayback = computed(() => props.state.proxy_detection.source === 'playback_telemetry')
const items = computed(() =>
  normalizeProxyDetectionItems(props.state.proxy_detection, props.trusted).map((item) => ({
    item,
    copy: describeProxyDetectionItem(item, fromPlayback.value),
  })),
)
</script>

<template>
  <aside v-if="items.length" data-testid="proxy-detection" class="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/5 p-2.5 text-xs">
    <div
      v-for="{ item, copy } in items"
      :key="(item.kind || 'legacy') + ':' + item.cidr"
      :data-testid="'proxy-detection-item-' + (item.kind || 'legacy')"
      class="flex flex-wrap items-center justify-between gap-2 rounded-lg p-1.5"
      :class="copy.tone === 'sky' ? 'bg-sky-500/10 text-sky-900 dark:text-sky-200' : ''"
    >
      <div class="min-w-0 flex-1 space-y-0.5">
        <p class="font-medium break-all">{{ copy.title }}</p>
        <p class="text-[11px] leading-relaxed opacity-85">{{ copy.detail }}</p>
      </div>
      <Button
        v-if="item.can_quick_trust && copy.buttonLabel"
        variant="outline"
        size="sm"
        :data-testid="'proxy-detection-trust-' + item.cidr"
        @click="$emit('trust', item.cidr)"
      >
        {{ copy.buttonLabel }}
      </Button>
    </div>
  </aside>
</template>
