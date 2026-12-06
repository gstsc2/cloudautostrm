<script setup lang="ts">
import { useRouter } from 'vue-router'

const router = useRouter()
</script>

<template>
  <div
    class="flex min-h-[100dvh] flex-col items-center justify-center gap-4 p-4"
    style="background: linear-gradient(135deg, hsl(var(--primary) / 0.08) 0%, hsl(var(--background)) 55%, hsl(var(--accent) / 0.08) 100%)"
  >
    <div class="glass-card flex max-w-md flex-col items-center gap-3 px-8 py-9 text-center sm:px-10 sm:py-10">
      <h1 class="text-5xl font-bold tracking-tight text-[hsl(var(--foreground))]">404</h1>
      <p class="text-base font-medium text-[hsl(var(--foreground))]">页面不存在或路径已迁移</p>
      <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
        如果您是从旧书签进入，可返回首页通过顶部导航或快捷键 <kbd class="rounded border border-[hsl(var(--border))] px-1.5 py-0.5 font-mono text-[11px]">Ctrl+K</kbd> 直达对应功能。
      </p>
      <div class="mt-2 flex flex-wrap items-center justify-center gap-2">
        <button
          type="button"
          class="rounded-full bg-[hsl(var(--primary))] px-5 py-2 text-sm font-medium text-[hsl(var(--primary-foreground))] transition hover:opacity-90 cursor-pointer"
          @click="router.push('/')"
        >
          返回首页
        </button>
        <button
          type="button"
          class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-4 py-2 text-sm font-medium text-[hsl(var(--foreground))] transition hover:bg-[hsl(var(--accent))] cursor-pointer"
          @click="router.back()"
        >
          返回上一页
        </button>
      </div>
    </div>
  </div>
</template>
