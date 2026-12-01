<script lang="ts">
import { cva, type VariantProps } from 'class-variance-authority'

export const badgeVariants = cva(
  'inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold transition-all duration-150 focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2',
  {
    variants: {
      variant: {
        default: 'border-transparent mp-gradient-btn text-[hsl(var(--primary-foreground))]',
        secondary: 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--secondary)/0.9)] text-[hsl(var(--secondary-foreground))] hover:bg-[hsl(var(--secondary))]',
        destructive: 'border-transparent bg-destructive text-destructive-foreground hover:bg-destructive/85',
        outline: 'border-[hsl(var(--border))] bg-[hsl(var(--card)/0.6)] text-[hsl(var(--foreground))]',
      },
    },
    defaultVariants: {
      variant: 'default',
    },
  },
)

export type BadgeVariants = VariantProps<typeof badgeVariants>
</script>

<script setup lang="ts">
import { type HTMLAttributes } from 'vue'
import { cn } from '@/lib/utils'

interface Props {
  variant?: NonNullable<BadgeVariants['variant']>
  class?: HTMLAttributes['class']
}

const props = withDefaults(defineProps<Props>(), {
  variant: 'default',
})
</script>

<template>
  <div :class="cn(badgeVariants({ variant }), props.class)">
    <slot />
  </div>
</template>
