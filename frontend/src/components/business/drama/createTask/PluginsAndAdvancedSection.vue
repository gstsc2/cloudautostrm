<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ChevronDown, ChevronUp, ArrowUp, ArrowDown, FileText, ChevronRight, GripVertical, Check } from 'lucide-vue-next'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  plugins,
  syncTasks,
  state,
  advancedOpen,
  expandedPlugins,
  togglePluginExpand,
  isPluginEnabled,
  togglePluginEnabled,
  weekdays,
  openStartfidPicker,
  toggleWeekday,
  syncDragIndex,
  moveSyncTask,
  onSyncDragStart,
  onSyncDragOver,
  onSyncDrop,
  onSyncDragEnd,
} = useCreateTaskFormContext()
</script>

<template>
  <!-- ===== 插件选项（紧凑折叠式，已内置的 auto_unarchive 不再重复展示） ===== -->
  <section v-if="plugins.filter((p) => p.plugin_key !== 'auto_unarchive').length > 0" class="space-y-4">
    <h3 class="section-heading">
      插件选项
    </h3>
    <div class="space-y-2">
      <div v-for="plugin in plugins.filter((p) => p.plugin_key !== 'auto_unarchive')" :key="plugin.plugin_key"
        class="overflow-hidden rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30">
        <!-- 标题行：点击展开/折叠 -->
        <div class="flex items-center justify-between px-3 py-2 cursor-pointer transition-colors hover:bg-[hsl(var(--accent))]"
          @click="togglePluginExpand(plugin.plugin_key)">
          <div class="flex items-center gap-2">
            <ChevronRight class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))] transition-transform"
              :class="expandedPlugins.has(plugin.plugin_key) ? 'rotate-90' : ''" />
            <span class="text-sm font-medium text-[hsl(var(--foreground))]">{{ plugin.plugin_key }}</span>
          </div>
          <!-- 启用开关（点击不冒泡） -->
          <div @click.stop>
            <input type="checkbox"
              :checked="isPluginEnabled(plugin.plugin_key)"
              @change="togglePluginEnabled(plugin.plugin_key, $event)"
              class="h-4 w-4 rounded border-[hsl(var(--border))]" />
          </div>
        </div>
        <!-- 展开内容 -->
        <div v-if="expandedPlugins.has(plugin.plugin_key)" class="px-3 pb-3 space-y-2 border-t border-[hsl(var(--border))] bg-[hsl(var(--background))]">
          <div v-for="field in plugin.task_config_fields" :key="field.key" class="space-y-0.5 pt-2">
            <label class="field-label field-label--inline">{{ field.description || field.label || field.key }}</label>
            <!-- switch -->
            <div v-if="field.input_type === 'switch'" class="flex items-center">
              <input type="checkbox"
                :checked="state.addition[plugin.plugin_key]?.[field.key]"
                class="h-4 w-4 rounded border-[hsl(var(--border))]"
                @change="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: ($event.target as HTMLInputElement).checked }" />
            </div>
            <!-- number -->
            <Input v-else-if="field.input_type === 'number'" type="number"
              :model-value="state.addition[plugin.plugin_key]?.[field.key] ?? ''"
              class="h-8 text-sm"
              @update:model-value="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: $event ? Number($event) : null }" />
            <!-- textarea -->
            <textarea v-else-if="field.input_type === 'textarea'"
              :value="state.addition[plugin.plugin_key]?.[field.key] ?? ''"
              rows="2"
              class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-1 text-sm"
              @input="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: ($event.target as HTMLTextAreaElement).value }" />
            <!-- text/password -->
            <Input v-else
              :type="field.input_type === 'password' ? 'password' : 'text'"
              :model-value="state.addition[plugin.plugin_key]?.[field.key] ?? ''"
              class="h-8 text-sm"
              @update:model-value="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: $event }" />
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- ===== 调度配置 ===== -->
  <section class="space-y-4">
    <h3 class="section-heading">
      调度配置（可选）
    </h3>
    <div>
      <label class="field-label">更新日模式</label>
      <select
        v-model="state.runweek_mode"
        class="field-input"
      >
        <option value="auto">自动（TMDB）</option>
        <option value="manual">手动</option>
      </select>
    </div>
    <div v-if="state.runweek_mode === 'manual'">
      <label class="field-label">更新日（周几）</label>
      <div class="flex flex-wrap gap-2">
        <button
          v-for="day in weekdays"
          :key="day.value"
          type="button"
          class="h-8 w-8 rounded-full text-xs font-medium border transition-colors"
          :class="state.runweek.includes(day.value)
            ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] border-[hsl(var(--primary))]'
            : 'bg-[hsl(var(--background))] text-[hsl(var(--foreground))] border-[hsl(var(--border))] hover:bg-[hsl(var(--accent))]'"
          @click="toggleWeekday(day.value)"
        >
          {{ day.label }}
        </button>
      </div>
    </div>
    <div>
      <label class="field-label">截止日期</label>
      <Input v-model="state.enddate" type="date" />
    </div>
  </section>

  <!-- ===== 高级选项（折叠） ===== -->
  <section class="space-y-3">
    <button
      type="button"
      class="flex w-full items-center justify-between section-heading hover:text-[hsl(var(--primary))] transition-colors"
      @click="advancedOpen = !advancedOpen"
    >
      <span>高级选项</span>
      <ChevronUp v-if="advancedOpen" class="h-4 w-4" />
      <ChevronDown v-else class="h-4 w-4" />
    </button>

    <div v-if="advancedOpen" class="space-y-4 pt-1">
      <label class="flex items-center gap-2 text-sm text-[hsl(var(--foreground))] cursor-pointer">
        <input v-model="state.enabled" type="checkbox" class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
        启用任务
      </label>

      <!-- 关联同步任务（可排序多选） -->
      <div>
        <label class="field-label">关联同步任务</label>
        <div
          v-if="syncTasks.length === 0"
          class="rounded-[0.6rem] border border-dashed border-[hsl(var(--border))] px-3 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          暂无同步任务
        </div>
        <div v-else class="space-y-2.5">
          <!-- 可选列表 -->
          <div class="max-h-44 overflow-y-auto rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--background))]">
            <label
              v-for="st in syncTasks"
              :key="st.uid"
              class="sync-option"
              :class="{ 'sync-option--on': state.sync_task_uids.includes(st.uid) }"
            >
              <input
                type="checkbox"
                class="sr-only"
                :checked="state.sync_task_uids.includes(st.uid)"
                @change="
                  state.sync_task_uids.includes(st.uid)
                    ? state.sync_task_uids = state.sync_task_uids.filter(u => u !== st.uid)
                    : state.sync_task_uids = [...state.sync_task_uids, st.uid]
                "
              />
              <span class="sync-option__box"><Check class="h-3 w-3" /></span>
              <span class="sync-option__name">{{ st.name }}</span>
            </label>
          </div>
          <!-- 已选执行顺序 -->
          <div
            v-if="state.sync_task_uids.length > 0"
            class="rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-2"
          >
            <div class="mb-1.5 flex items-center justify-between gap-2 px-0.5">
              <span class="text-[11px] font-medium text-[hsl(var(--foreground))]/75">
                执行顺序 · {{ state.sync_task_uids.length }} 项
              </span>
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">拖拽或用箭头调整</span>
            </div>
            <div class="space-y-1">
              <div
                v-for="(uid, index) in state.sync_task_uids"
                :key="uid"
                class="sync-order"
                :class="{ 'sync-order--dragging': syncDragIndex === index }"
                draggable="true"
                @dragstart="onSyncDragStart(index, $event)"
                @dragover.prevent="onSyncDragOver(index, $event)"
                @drop="onSyncDrop(index)"
                @dragend="onSyncDragEnd"
              >
                <GripVertical class="sync-order__grip" />
                <span class="sync-order__index">{{ index + 1 }}</span>
                <span class="sync-order__name">{{ syncTasks.find(s => s.uid === uid)?.name || uid }}</span>
                <button
                  type="button"
                  class="icon-action h-6 w-6"
                  title="上移"
                  :disabled="index === 0"
                  @click="moveSyncTask(index, -1)"
                >
                  <ArrowUp class="h-3 w-3" />
                </button>
                <button
                  type="button"
                  class="icon-action h-6 w-6"
                  title="下移"
                  :disabled="index === state.sync_task_uids.length - 1"
                  @click="moveSyncTask(index, 1)"
                >
                  <ArrowDown class="h-3 w-3" />
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 排序索引 -->
      <div>
        <label class="field-label">排序索引 (sort_index)</label>
        <Input
          :model-value="state.sort_index ?? ''"
          type="number"
          placeholder="排序优先级"
          @update:model-value="state.sort_index = $event ? Number($event) : null"
        />
      </div>

      <!-- 起始文件ID -->
      <div>
        <label class="field-label">起始文件ID (startfid)</label>
        <div class="flex gap-2">
          <Input v-model="state.startfid" placeholder="从此fid开始转存" class="flex-1" />
          <Button variant="outline" size="sm" @click="openStartfidPicker" :disabled="!state.shareurl.trim()">
            <FileText class="h-4 w-4 mr-1" />
            选择
          </Button>
        </div>
      </div>

      <!-- 更新子目录 -->
      <div>
        <label class="field-label">更新子目录 (update_subdir)</label>
        <Input v-model="state.update_subdir" placeholder="如 Season 1" />
      </div>

      <!-- 子目录重存模式 -->
      <div>
        <label class="field-label">子目录重存模式</label>
        <select
          v-model="state.update_subdir_resave_mode"
          class="field-input"
        >
          <option value="none">不重存</option>
          <option value="resave">重存新文件</option>
          <option value="resave_all">全量重存</option>
        </select>
      </div>
    </div>
  </section>
</template>
<style scoped>
/* ===== 关联同步任务：可选行（iOS 分组列表风格，自绘勾选框代替原生 checkbox） ===== */
.sync-option {
  display: flex;
  align-items: center;
  gap: 0.55rem;
  padding: 0.5rem 0.7rem;
  font-size: 0.78rem;
  color: hsl(var(--foreground));
  cursor: pointer;
  transition: background-color 0.15s ease;
}

.sync-option + .sync-option {
  border-top: 1px solid hsl(var(--border) / 0.7);
}

.sync-option:hover {
  background: hsl(var(--accent));
}

.sync-option--on {
  background: hsl(var(--primary) / 0.07);
}

.sync-option--on:hover {
  background: hsl(var(--primary) / 0.12);
}

.sync-option__box {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 1.05rem;
  width: 1.05rem;
  flex-shrink: 0;
  border-radius: 0.35rem;
  border: 1.5px solid hsl(var(--border));
  background: hsl(var(--background));
  color: transparent;
  transition:
    background-color 0.16s cubic-bezier(0.32, 0.72, 0, 1),
    border-color 0.16s ease,
    color 0.16s ease;
}

.sync-option--on .sync-option__box {
  border-color: hsl(var(--primary));
  background: hsl(var(--primary));
  color: hsl(var(--primary-foreground));
}

/* 原生 checkbox 被 sr-only 隐藏，用 focus-within 补回键盘焦点可见性 */
.sync-option:focus-within .sync-option__box {
  box-shadow: 0 0 0 3px hsl(var(--ring) / 0.25);
}

.sync-option__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sync-option--on .sync-option__name {
  font-weight: 500;
}

/* ===== 关联同步任务：执行顺序行 ===== */
.sync-order {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.3rem 0.35rem 0.3rem 0.2rem;
  border-radius: 0.5rem;
  border: 1px solid hsl(var(--border));
  background: hsl(var(--background));
  font-size: 0.75rem;
  color: hsl(var(--foreground));
  transition:
    box-shadow 0.18s ease,
    opacity 0.18s ease;
}

.sync-order:hover {
  box-shadow: 0 2px 8px rgb(0 0 0 / 0.06);
}

.sync-order--dragging {
  opacity: 0.45;
}

.sync-order__grip {
  height: 0.85rem;
  width: 0.85rem;
  flex-shrink: 0;
  color: hsl(var(--muted-foreground));
  cursor: grab;
}

.sync-order__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 1.15rem;
  width: 1.15rem;
  flex-shrink: 0;
  border-radius: 9999px;
  background: hsl(var(--primary) / 0.12);
  color: hsl(var(--primary));
  font-size: 0.625rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.sync-order__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
