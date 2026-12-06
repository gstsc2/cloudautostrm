<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { X, Loader2, Folder, ArrowUp, FileText } from 'lucide-vue-next'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  state,
  showPathBrowser,
  browsePath,
  browseItems,
  browseLoading,
  browseError,
  showStartfidPicker,
  startfidItems,
  startfidLoading,
  startfidError,
  formatSize,
  formatTime,
  enterDir,
  browseUp,
  confirmPath,
  useCurrentPath,
  selectStartfid,
} = useCreateTaskFormContext()
</script>

<template>
  <!-- ===== StartFID Picker Modal ===== -->
  <Teleport to="body">
    <div v-if="showStartfidPicker" class="fixed inset-0 z-[100] flex items-end justify-center p-0 sm:items-center sm:p-4">
      <div class="modal-backdrop absolute inset-0" @click="showStartfidPicker = false" />
      <div class="modal-surface relative z-10 flex max-h-[84dvh] w-full max-w-[560px] flex-col overflow-hidden rounded-t-[24px] rounded-b-none sm:max-h-[75dvh] sm:rounded-[28px]">
        <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-4 py-3 sm:px-5">
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">选择起始文件</h3>
          <button class="icon-action" @click="showStartfidPicker = false">
            <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
          </button>
        </div>
        <div class="px-4 py-2 border-b border-[hsl(var(--border))] sm:px-5">
          <p class="text-xs text-[hsl(var(--muted-foreground))]">选择一个文件作为转存起始点，排在此文件之前的文件将被跳过（按日期从新到旧排序）</p>
        </div>
        <!-- Table Header -->
        <div class="grid grid-cols-[1fr_64px] sm:grid-cols-[1fr_70px_110px] gap-2 px-4 sm:px-5 py-2 border-b border-[hsl(var(--border))] text-xs font-medium text-[hsl(var(--muted-foreground))]">
          <span>文件名</span><span>大小</span><span class="hidden sm:inline">日期</span>
        </div>
        <div class="flex-1 overflow-y-auto overscroll-y-contain px-4 sm:px-5 py-3">
          <div v-if="startfidLoading" class="flex items-center justify-center py-8">
            <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
          </div>
          <div v-else-if="startfidError" class="text-xs text-red-500 py-4 text-center">{{ startfidError }}</div>
          <div v-else-if="startfidItems.length === 0" class="text-xs text-[hsl(var(--muted-foreground))] py-4 text-center">无文件可选</div>
          <div v-else class="space-y-0.5">
            <div
              v-for="item in startfidItems"
              :key="item.fid"
              class="grid grid-cols-[1fr_64px] sm:grid-cols-[1fr_70px_110px] gap-2 items-center px-3 py-2.5 sm:py-2 rounded-xl cursor-pointer hover:bg-[hsl(var(--accent))] text-sm"
              :class="state.startfid === item.fid ? 'bg-[hsl(var(--accent))] ring-1 ring-[hsl(var(--primary))]' : ''"
              @click="selectStartfid(item)"
            >
              <div class="flex items-center gap-2 min-w-0">
                <FileText class="h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
                <span class="truncate text-[hsl(var(--foreground))]">{{ item.name }}</span>
              </div>
              <span class="text-[hsl(var(--muted-foreground))] text-xs">{{ item.size ? formatSize(item.size) : '-' }}</span>
              <span class="hidden sm:inline text-[hsl(var(--muted-foreground))] text-xs">{{ formatTime(item.updated_at) }}</span>
            </div>
          </div>
        </div>
        <div
          class="modal-bar flex items-center justify-between border-t border-[hsl(var(--border))] px-4 pt-3 sm:px-5 sm:py-3"
          style="padding-bottom: max(0.75rem, env(safe-area-inset-bottom, 0px))"
        >
          <Button v-if="state.startfid" size="sm" variant="outline" class="rounded-full" @click="state.startfid = ''; showStartfidPicker = false">
            清除选择
          </Button>
          <div v-else />
          <Button size="sm" variant="outline" class="rounded-full" @click="showStartfidPicker = false">
            关闭
          </Button>
        </div>
      </div>
    </div>
  </Teleport>

  <!-- ===== Path Browser Modal ===== -->
  <Teleport to="body">
    <div v-if="showPathBrowser" class="fixed inset-0 z-[100] flex items-end justify-center p-0 sm:items-center sm:p-4">
      <div class="modal-backdrop absolute inset-0" @click="showPathBrowser = false" />
      <div class="modal-surface relative z-10 flex max-h-[86dvh] w-full max-w-[600px] flex-col overflow-hidden rounded-t-[24px] rounded-b-none sm:max-h-[80dvh] sm:rounded-[28px]">
        <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3">
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">浏览保存路径</h3>
          <button class="icon-action" @click="showPathBrowser = false">
            <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
          </button>
        </div>
        <div class="px-5 py-3 border-b border-[hsl(var(--border))] flex items-center justify-between">
          <span class="text-xs text-[hsl(var(--muted-foreground))] truncate max-w-[360px]">当前: {{ browsePath }}</span>
          <button class="text-xs text-[hsl(var(--primary))] hover:underline flex items-center gap-1 shrink-0" @click="browseUp">
            <ArrowUp class="h-3 w-3" /> 返回上级
          </button>
        </div>
        <div class="flex-1 overflow-y-auto px-5 py-3">
          <div v-if="browseLoading" class="flex items-center justify-center py-8">
            <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
          </div>
          <div v-else-if="browseError" class="text-xs text-red-500 py-4 text-center">{{ browseError }}</div>
          <div v-else-if="browseItems.length === 0" class="text-xs text-[hsl(var(--muted-foreground))] py-4 text-center">无文件或目录</div>
          <div v-else class="space-y-0.5">
            <div
              v-for="item in browseItems"
              :key="item.fid"
              class="flex items-center gap-2 px-2 py-2 rounded text-sm"
              :class="item.is_dir ? 'cursor-pointer hover:bg-[hsl(var(--accent))]' : 'opacity-80'"
              @click="item.is_dir && enterDir(item)"
            >
              <component
                :is="item.is_dir ? Folder : FileText"
                class="h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0"
              />
              <span class="truncate text-[hsl(var(--foreground))] flex-1 min-w-0">{{ item.file_name || item.name }}</span>
              <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">
                {{ item.is_dir ? `${item.include_items || 0}项` : formatSize(item.size || 0) || '-' }}
              </span>
            </div>
          </div>
        </div>
        <div class="modal-bar flex gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button size="sm" class="rounded-full" @click="useCurrentPath(false)">使用当前文件夹</Button>
          <Button v-if="state.taskname?.trim()" size="sm" variant="outline" class="rounded-full" @click="useCurrentPath(true)">
            当前文件夹/{{ state.taskname.trim() }}
          </Button>
          <div class="flex-1" />
          <Button size="sm" class="rounded-full" @click="confirmPath">确认选择此路径</Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>