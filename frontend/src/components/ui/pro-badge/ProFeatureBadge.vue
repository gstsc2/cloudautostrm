<script setup lang="ts">
defineProps<{ hint?: string }>()
</script>

<template>
  <a
    href="/settings?section=license"
    target="_blank"
    rel="noopener"
    :title="hint || '查看授权与版本'"
    :aria-label="`Pro · ${hint || '查看授权与版本'}（在新标签页打开）`"
    class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[#E5B869]/50 bg-[#E5B869]/15 px-2 py-0.5 text-[11px] font-semibold leading-4 text-[#795018] transition-colors hover:bg-[#E5B869]/25 focus-visible:outline-2 focus-visible:outline-[#E5B869] dark:text-[#E5B869]"
    @click.stop
  >
    Pro
  </a>
</template>
