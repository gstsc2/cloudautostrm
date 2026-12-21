<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { provide } from 'vue'
import { useModalLeaveGuard } from '@/lib/useModalLeaveGuard'
import { Button } from '@/components/ui/button'
import { X, Loader2, Play, Film } from 'lucide-vue-next'
import ResourceSearchDialog from '@/components/business/drama/ResourceSearchDialog.vue'
import SharePreviewDialog from '@/components/business/drama/SharePreviewDialog.vue'
import CreateTaskPickers from './createTask/CreateTaskPickers.vue'
import ShareAndAccountSection from './createTask/ShareAndAccountSection.vue'
import TmdbAndNamingSection from './createTask/TmdbAndNamingSection.vue'
import PluginsAndAdvancedSection from './createTask/PluginsAndAdvancedSection.vue'
import {
  CREATE_TASK_FORM_KEY,
  useCreateTaskForm,
  type CreateTaskSheetProps,
} from './createTask/useCreateTaskForm'

defineOptions({ inheritAttrs: false })
const props = defineProps<CreateTaskSheetProps>()

const emit = defineEmits<{
  close: []
  'run-once': [payload: Record<string, any>]
}>()

const ctx = useCreateTaskForm(props, emit)
useModalLeaveGuard(ctx.isDirty, ctx.resetAndClose)
provide(CREATE_TASK_FORM_KEY, ctx)

const {
  isEditing,
  title,
  state,
  showPreviewModal,
  submitting,
  showResourceSearch,
  resourceSearchQuery,
  backupPreviewVisible,
  backupPreviewUrl,
  resourceSearchActions,
  sharePreviewContext,
  onMainPreviewLoaded,
  onMainPasscodeApplied,
  onPickShareFolder,
  onBackupPasscodeApplied,
  onPickBackupFolder,
  onPreviewTransferSelected,
  onPreviewSetOnlyAfter,
  handleOverlayClick,
  requestClose,
  handleRunOnce,
  handleSubmit,
  resourceSearchDriveType,
  resourceSearchDriveTypes,
  onResourceSelected,
  onResourceAction,
} = ctx
</script>

<template>
  <!-- ===== 主链接预览（可选目录 + 可勾选文件按选转存）：复用通用预览组件 ===== -->
  <SharePreviewDialog
    v-model:visible="showPreviewModal"
    :shareurl="state.shareurl"
    :readonly="false"
    :selectable-files="true"
    :preview-context="sharePreviewContext"
    :z-index="110"
    @loaded="onMainPreviewLoaded"
    @passcode-applied="onMainPasscodeApplied"
    @pick-folder="onPickShareFolder"
    @transfer-selected="onPreviewTransferSelected($event, 'main')"
    @set-only-after="onPreviewSetOnlyAfter"
  />

  <!-- ===== StartFID Picker & Path Browser Modals ===== -->
  <CreateTaskPickers />

  <!-- ===== Main Dialog (BaseModal unified) ===== -->
  <BaseModal
    :open="props.open"
    hide-header
    width="max-w-[740px]"
    z-class="z-[80]"
    @close="handleOverlayClick"
  >
          <!-- Header -->
          <div class="modal-header relative z-10 flex items-center justify-between gap-3 px-4 py-3.5 sm:px-5 sm:py-4">
            <div class="flex min-w-0 items-center gap-2.5">
              <span class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]">
                <Film class="h-3.5 w-3.5" />
              </span>
              <h2 class="truncate text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">{{ title }}</h2>
            </div>
            <button
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              aria-label="关闭"
              @click="requestClose"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <!-- Scrollable Form -->
          <div class="relative z-10 flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 space-y-4 sm:px-5 sm:py-4">
            <TmdbAndNamingSection />
            <ShareAndAccountSection />
            <PluginsAndAdvancedSection />
          </div>

          <!-- Footer -->
          <div class="modal-footer relative z-10 flex items-center justify-between gap-2 px-4 py-3 sm:px-5">
            <Button variant="outline" size="sm" class="modal-btn rounded-xl" @click="handleRunOnce" :disabled="submitting">
              <Play class="h-3.5 w-3.5 mr-1" />
              运行一次
            </Button>
            <div class="flex items-center gap-2">
              <Button variant="outline" size="sm" class="modal-btn rounded-xl" @click="requestClose">取消</Button>
              <Button size="sm" class="rounded-xl" :disabled="submitting" @click="handleSubmit">
                <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                {{ isEditing ? '保存修改' : '创建任务' }}
              </Button>
            </div>
          </div>
  </BaseModal>

    <!-- 资源搜索弹窗 -->
    <ResourceSearchDialog
      v-model:visible="showResourceSearch"
      :initial-query="resourceSearchQuery"
      :drive-type="resourceSearchDriveType"
      :drive-types="resourceSearchDriveTypes"
      :tmdb-id="state.tmdb_id"
      :media-type="state.tmdb_media_type"
      :multi-select="true"
      :actions="resourceSearchActions"
      :preview-context="sharePreviewContext"
      @select="onResourceSelected"
      @action="onResourceAction"
    />

    <!-- 备用链接预览：与主链接预览一致（可刷新/导航/选目录/勾选文件按选转存），选目录写回该条备用链接 -->
    <SharePreviewDialog
      v-model:visible="backupPreviewVisible"
      :shareurl="backupPreviewUrl"
      :readonly="false"
      :selectable-files="true"
      :preview-context="sharePreviewContext"
      :z-index="110"
      @passcode-applied="onBackupPasscodeApplied"
      @pick-folder="onPickBackupFolder"
      @transfer-selected="onPreviewTransferSelected($event, 'backup')"
      @set-only-after="onPreviewSetOnlyAfter"
    />
</template>

<style scoped>
.sheet-right-enter-active,
.sheet-right-leave-active {
  transition: opacity 0.2s ease;
}
.sheet-right-enter-active > div:last-child,
.sheet-right-leave-active > div:last-child {
  transition: transform 0.32s cubic-bezier(0.32, 0.72, 0, 1);
}
.sheet-right-enter-from,
.sheet-right-leave-to {
  opacity: 0;
}
.sheet-right-enter-from > div:last-child,
.sheet-right-leave-to > div:last-child {
  transform: translateX(100%);
}
</style>
