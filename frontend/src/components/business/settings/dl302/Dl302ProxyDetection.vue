<script setup lang="ts">
import { computed } from 'vue'
import { Button } from '@/components/ui/button'
import type { RoutingWorkbenchV2 } from '@/types/dl302'

const props = defineProps<{ state: RoutingWorkbenchV2; trusted: string[] }>()
defineEmits<{ trust: [address: string] }>()
const suggestions = computed(() => {
  const d = props.state.proxy_detection
  const out: string[] = []
  const push = (cidr: string) => {
    const clean = String(cidr || '').trim()
    if (clean && !props.trusted.includes(clean) && !out.includes(clean)) out.push(clean)
  }
  if (d.requires_confirmation && d.egress_trust === 'ambiguous') push(d.suggested_cidr)
  for (const cidr of d.playback_suggested_cidrs || []) push(cidr)
  return out
})
const fromPlayback = computed(() => props.state.proxy_detection.source === 'playback_telemetry')
</script>

<template>
  <aside v-if="suggestions.length" data-testid="proxy-detection" class="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/5 p-2.5 text-xs">
    <div v-for="cidr in suggestions" :key="cidr" class="flex flex-wrap items-center justify-between gap-2">
      <div class="min-w-0 space-y-0.5">
        <p v-if="fromPlayback">最近播放时，反向代理服务器 <strong class="break-all">{{ cidr }}</strong> 转发了观看地址，网盘因地址限制拒绝了播放。</p>
        <p v-else>以下反向代理服务器可能在转发观看地址： <strong class="break-all">{{ cidr }}</strong></p>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">只信任自己管理的反向代理服务器。确认并保存后，将按它提供的真实地址区分观众。</p>
      </div>
      <Button variant="outline" size="sm" @click="$emit('trust', cidr)">确认信任此反向代理</Button>
    </div>
  </aside>
</template>
