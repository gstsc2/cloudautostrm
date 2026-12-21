<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ChevronDown, ChevronUp, ArrowUp, ArrowDown, FileText, ChevronRight, GripVertical, Check, X } from 'lucide-vue-next'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  plugins,
  syncTasks,
  isSyncTaskMissing,
  removeSyncTask,
  clearSyncTasks,
  state,
  advancedOpen,
  qualityPolicyOpen,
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
            <span class="text-sm font-medium text-[hsl(var(--foreground))]">{{ (plugin as any).name || plugin.plugin_key }}</span>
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
    <div v-if="state.runweek_mode === 'manual'" class="space-y-1.5">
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
      <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
        未选任何星期 = 每天按全局周期自动巡检
      </p>
    </div>
    <div>
      <label class="field-label">截止日期</label>
      <Input v-model="state.enddate" type="date" />
    </div>
  </section>

  <!-- ===== 画质策略覆盖（默认折叠，跟随全局 / 单任务自定义 / 关闭） ===== -->
  <section class="space-y-3">
    <button
      type="button"
      class="flex w-full items-center justify-between section-heading hover:text-[hsl(var(--primary))] transition-colors cursor-pointer"
      @click="qualityPolicyOpen = !qualityPolicyOpen"
    >
      <span class="flex flex-wrap items-center gap-2">
        <span>画质策略覆盖（等待高画质 / 自动洗版）</span>
        <span
          class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] px-2 py-0.5 text-[10px] font-medium"
          :class="
            state.quality_override === 'custom'
              ? 'border-[hsl(var(--primary)/0.45)] text-[hsl(var(--primary))]'
              : state.quality_override === 'disabled'
                ? 'text-[hsl(var(--muted-foreground))]'
                : 'text-[hsl(var(--muted-foreground))]'
          "
        >
          {{
            state.quality_override === 'custom'
              ? '单任务自定义'
              : state.quality_override === 'disabled'
                ? '本任务关闭'
                : '跟随全局'
          }}
        </span>
      </span>
      <ChevronUp v-if="qualityPolicyOpen" class="h-4 w-4 shrink-0" />
      <ChevronDown v-else class="h-4 w-4 shrink-0" />
    </button>

    <div v-if="qualityPolicyOpen" class="space-y-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3.5">
      <div class="flex flex-wrap gap-2">
        <button
          v-for="opt in [
            { value: 'inherit', label: '跟随全局（默认）' },
            { value: 'custom', label: '单任务自定义' },
            { value: 'disabled', label: '关闭画质策略' },
          ]"
          :key="opt.value"
          type="button"
          class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition cursor-pointer"
          :class="
            state.quality_override === opt.value
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="state.quality_override = opt.value as 'inherit' | 'custom' | 'disabled'"
        >
          {{ opt.label }}
        </button>
      </div>

      <p v-if="state.quality_override === 'inherit'" class="text-[11px] text-[hsl(var(--muted-foreground))]">
        自动继承「系统设置 → 识别与命名中心 → 4. 画质等待与洗版」的全局与分档配置。
      </p>
      <p v-else-if="state.quality_override === 'disabled'" class="text-[11px] text-[hsl(var(--muted-foreground))]">
        对本任务强制关闭等待高画质与自动洗版，发现新集立刻极速直存。
      </p>

      <div v-else class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div class="sm:col-span-2">
          <label class="field-label">运行模式</label>
          <select v-model="state.quality_mode" class="field-input">
            <option value="fast">极速直存（仅过滤枪版/超体积）</option>
            <option value="wait_quality">先等高画质，超时兜底</option>
            <option value="upgrade">先存后自动洗版升级</option>
            <option value="wait_then_upgrade">先等高画质 + 后续自动洗版</option>
          </select>
        </div>
        <div>
          <label class="field-label">目标画质</label>
          <select v-model="state.quality_target" class="field-input">
            <option value="4k">4K / 2160p</option>
            <option value="1080p">1080p</option>
            <option value="720p">720p</option>
          </select>
        </div>
        <div>
          <label class="field-label">洗版封顶</label>
          <select v-model="state.quality_cutoff" class="field-input">
            <option value="4k">4K / 2160p</option>
            <option value="1080p">1080p</option>
            <option value="720p">720p</option>
          </select>
        </div>
        <div>
          <label class="field-label">最长等待小时（0–72）</label>
          <Input v-model.number="state.quality_wait_max_hours" type="number" min="0" max="72" step="1" />
        </div>
        <div>
          <label class="field-label">最晚等待时间（可留空）</label>
          <Input v-model="state.quality_wait_cutoff_time" type="text" placeholder="如 19:30" class="font-mono" />
        </div>
        <div>
          <label class="field-label">高动态范围与杜比视界偏好</label>
          <select v-model="state.quality_hdr_preference" class="field-input">
            <option value="any">不限</option>
            <option value="prefer_hdr_dv">优先高动态范围或杜比视界</option>
            <option value="exclude_dv_only">排除纯杜比视界</option>
          </select>
        </div>
        <div>
          <label class="field-label">单个文件大小上限（单位为吉字节，填 0 不限）</label>
          <Input v-model.number="state.quality_max_file_size_gb" type="number" min="0" max="500" step="0.5" />
        </div>
        <label class="sm:col-span-2 flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer">
          <input
            v-model="state.quality_block_cam_ts"
            type="checkbox"
            class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
          />
          自动拦截影院偷拍片源，保留正规片源和繁体字幕版本
        </label>
      </div>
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

      <!-- 关联同步任务（可排序多选；可选列表与已选顺序区解耦，避免空列表下残留关联无法解除） -->
      <div class="space-y-2.5">
        <label class="field-label">关联同步任务</label>
        <div
          v-if="syncTasks.length === 0"
          class="rounded-[0.6rem] border border-dashed border-[hsl(var(--border))] px-3 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          暂无同步任务
        </div>
        <!-- 可选列表 -->
        <div
          v-else
          class="max-h-44 overflow-y-auto rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--background))]"
        >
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

        <!-- 已选执行顺序（即使同步任务列表为空，只要仍有已关联项也必须展示以支持解绑/清空） -->
        <div
          v-if="state.sync_task_uids.length > 0"
          class="rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-2"
        >
          <div class="mb-1.5 flex flex-wrap items-center justify-between gap-2 px-0.5">
            <span class="text-[11px] font-medium text-[hsl(var(--foreground))]/75">
              执行顺序 · {{ state.sync_task_uids.length }} 项
            </span>
            <div class="flex items-center gap-2">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">拖拽或用箭头调整</span>
              <button
                type="button"
                class="text-[11px] font-medium text-rose-600 hover:text-rose-700 dark:text-rose-400 dark:hover:text-rose-300 cursor-pointer"
                @click="clearSyncTasks"
              >
                清空全部
              </button>
            </div>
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
              <span class="sync-order__name flex items-center gap-1.5 min-w-0">
                <span class="truncate">{{ syncTasks.find(s => s.uid === uid)?.name || uid }}</span>
                <span
                  v-if="isSyncTaskMissing(uid)"
                  class="shrink-0 rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400"
                >
                  已删除
                </span>
              </span>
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
              <button
                type="button"
                class="icon-action h-6 w-6 text-rose-600 hover:bg-rose-500/15 dark:text-rose-400"
                title="移除（解绑）"
                @click="removeSyncTask(uid)"
              >
                <X class="h-3 w-3" />
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- 排序权重 -->
      <div>
        <label class="field-label">排序优先级</label>
        <Input
          :model-value="state.sort_index ?? ''"
          type="number"
          placeholder="数字越小排越前"
          @update:model-value="state.sort_index = $event ? Number($event) : null"
        />
      </div>

      <!-- 起始文件定位 -->
      <div>
        <label class="field-label">起始文件定位</label>
        <div class="flex gap-2">
          <Input v-model="state.startfid" placeholder="仅转存此文件之后的更新（可点右侧选择）" class="flex-1" />
          <Button variant="outline" size="sm" @click="openStartfidPicker" :disabled="!state.shareurl.trim()">
            <FileText class="h-4 w-4 mr-1" />
            选择
          </Button>
        </div>
      </div>

      <!-- 更新子目录 -->
      <div>
        <label class="field-label">仅监控指定子目录</label>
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
