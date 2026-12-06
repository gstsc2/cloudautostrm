<script setup lang="ts">
import type { Component } from 'vue'

export type SettingsSubRailDot = 'ok' | 'warn' | 'error' | 'idle'

export interface SettingsSubRailItem {
  key: string
  label: string
  description?: string
  icon?: Component
  badge?: string
  dot?: SettingsSubRailDot
}

const props = withDefaults(
  defineProps<{
    items: SettingsSubRailItem[]
    modelValue: string
    ariaLabel?: string
    topDivider?: boolean
  }>(),
  {
    ariaLabel: '子设置导航',
    topDivider: true,
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

function selectItem(key: string) {
  if (key !== props.modelValue) {
    emit('update:modelValue', key)
  }
}

function dotClass(dot?: SettingsSubRailDot, active?: boolean): string {
  if (dot === 'ok') return 'bg-emerald-500'
  if (dot === 'warn') return 'bg-amber-500'
  if (dot === 'error') return 'bg-rose-500'
  if (dot === 'idle') return 'bg-[hsl(var(--muted-foreground)/0.45)]'
  return active ? 'settings-sub-rail__dot--active' : 'bg-transparent'
}
</script>

<template>
  <div
    class="settings-sub-rail flex flex-col gap-5 lg:flex-row lg:items-stretch lg:gap-6"
    :class="topDivider ? 'lg:border-t lg:border-[hsl(var(--border)/0.85)] lg:pt-5' : ''"
  >
    <!-- 平板与手机端（< lg）：单行横向可滑动底线 Tab（隐藏副标题，下滑吸顶贴紧顶栏零缝隙） -->
    <div class="sticky top-0 z-20 -mx-2 flex min-h-[42px] items-center gap-2 border-b border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.98)] px-2 backdrop-blur-md lg:hidden">
      <nav
        class="no-scrollbar flex min-w-0 flex-1 items-center gap-1 overflow-x-auto"
        :aria-label="ariaLabel"
      >
        <button
          v-for="item in items"
          :key="item.key"
          type="button"
          class="settings-sub-rail__mobile-tab relative inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap px-3 py-2.5 text-xs transition-colors cursor-pointer"
          :class="
            modelValue === item.key
              ? 'settings-sub-rail__mobile-tab--active font-semibold text-[hsl(var(--foreground))]'
              : 'font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectItem(item.key)"
        >
          <component :is="item.icon" v-if="item.icon" class="h-3.5 w-3.5 shrink-0" />
          <span>{{ item.label }}</span>
          <span
            v-if="item.badge"
            class="rounded px-1 py-0.5 text-[9.5px] leading-none bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]"
          >
            {{ item.badge }}
          </span>
          <span
            v-if="item.dot"
            class="h-1.5 w-1.5 shrink-0 rounded-full"
            :class="dotClass(item.dot, modelValue === item.key)"
          />
          <span
            v-if="modelValue === item.key"
            class="settings-sub-rail__underline absolute inset-x-2 bottom-0 h-[2px] rounded-full"
          />
        </button>
      </nav>
      <div v-if="$slots['rail-footer']" class="shrink-0 pb-1.5">
        <slot name="rail-footer" />
      </div>
    </div>

    <!-- 桌面端（lg: 及以上）：左侧 216px 轻竖栏（全高 1px 右分隔线 + 选中态边框卡片 + 香槟金选中竖条） -->
    <aside
      class="hidden lg:flex lg:w-[216px] lg:shrink-0 lg:flex-col lg:border-r lg:border-[hsl(var(--border)/0.9)] lg:pr-4"
      :aria-label="ariaLabel"
    >
      <nav class="flex flex-col gap-1.5 lg:sticky lg:top-4">
        <button
          v-for="item in items"
          :key="item.key"
          type="button"
          class="settings-sub-rail__item group relative flex w-full flex-col gap-0.5 rounded-[13px] border py-2.5 pl-3.5 pr-3 text-left transition-all cursor-pointer"
          :class="
            modelValue === item.key
              ? 'settings-sub-rail__item--active text-[hsl(var(--foreground))]'
              : 'border-transparent text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--border)/0.65)] hover:bg-[hsl(var(--muted)/0.45)] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectItem(item.key)"
        >
          <!-- 左侧香槟金选中竖条 -->
          <span
            class="settings-sub-rail__bar absolute left-[-1px] top-2.5 bottom-2.5 w-[3px] rounded-full transition-opacity duration-150"
            :class="modelValue === item.key ? 'opacity-100' : 'opacity-0'"
          />

          <div class="flex items-center justify-between gap-2">
            <div class="flex min-w-0 items-center gap-1.5">
              <component
                :is="item.icon"
                v-if="item.icon"
                class="h-3.5 w-3.5 shrink-0 transition-colors"
                :class="modelValue === item.key ? 'settings-sub-rail__icon--active' : 'opacity-75'"
              />
              <span
                class="truncate text-[13px] leading-snug"
                :class="modelValue === item.key ? 'font-semibold' : 'font-medium'"
              >
                {{ item.label }}
              </span>
              <span
                v-if="item.badge"
                class="shrink-0 rounded px-1 py-0.5 text-[9.5px] leading-none bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]"
              >
                {{ item.badge }}
              </span>
            </div>

            <!-- 状态点 -->
            <span
              class="h-1.5 w-1.5 shrink-0 rounded-full transition-opacity"
              :class="dotClass(item.dot, modelValue === item.key)"
            />
          </div>

          <p
            v-if="item.description"
            class="pl-5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))] line-clamp-2"
          >
            {{ item.description }}
          </p>
        </button>
      </nav>

      <div
        v-if="$slots['rail-footer']"
        class="mt-4 border-t border-[hsl(var(--border)/0.75)] pt-3"
      >
        <slot name="rail-footer" />
      </div>
    </aside>

    <!-- 右侧主内容区 -->
    <div class="min-w-0 flex-1">
      <slot />
    </div>
  </div>
</template>

<style>
.settings-sub-rail__bar,
.settings-sub-rail__underline,
.settings-sub-rail__dot--active {
  background-color: #a67626;
}

.settings-sub-rail__icon--active {
  color: #a67626;
}

.settings-sub-rail__item--active {
  background-color: #f8fafc;
  border-color: rgba(15, 23, 42, 0.11);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}

html.dark .settings-sub-rail__bar,
html.dark .settings-sub-rail__underline,
html.dark .settings-sub-rail__dot--active {
  background-color: #e6bf73;
  box-shadow: 0 0 8px rgba(230, 191, 115, 0.38);
}

html.dark .settings-sub-rail__icon--active {
  color: #e6bf73;
}

html.dark .settings-sub-rail__item--active {
  background-color: rgba(255, 255, 255, 0.048);
  border-color: rgba(255, 255, 255, 0.13);
  color: #f5f5f7;
  box-shadow: inset 0 1px 0 rgba(255, 245, 224, 0.06);
}
</style>
