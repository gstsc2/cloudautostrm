<script setup lang="ts">
import {
  TooltipArrow,
  TooltipContent,
  TooltipPortal,
  TooltipProvider,
  TooltipRoot,
  TooltipTrigger,
} from 'radix-vue'

withDefaults(
  defineProps<{
    text: string
    side?: 'top' | 'bottom' | 'left' | 'right'
    delayDuration?: number
  }>(),
  {
    side: 'top',
    delayDuration: 150,
  },
)
</script>

<template>
  <TooltipProvider :delay-duration="delayDuration" :skip-delay-duration="100">
    <TooltipRoot>
      <TooltipTrigger as-child>
        <span class="inline-flex">
          <slot />
        </span>
      </TooltipTrigger>
      <TooltipPortal>
        <TooltipContent
          :side="side"
          :side-offset="6"
          :collision-padding="10"
          class="z-[90] max-w-[260px] rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--popover)/0.96)] px-2.5 py-1.5 text-[11px] leading-relaxed text-[hsl(var(--popover-foreground))] shadow-lg backdrop-blur-md select-none"
        >
          {{ text }}
          <TooltipArrow class="fill-[hsl(var(--popover)/0.96)]" :width="8" :height="4" />
        </TooltipContent>
      </TooltipPortal>
    </TooltipRoot>
  </TooltipProvider>
</template>
