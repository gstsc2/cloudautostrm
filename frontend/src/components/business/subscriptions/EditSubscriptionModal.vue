<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useModalLeaveGuard } from '@/lib/useModalLeaveGuard'
import { Check, Loader2, Pencil, X } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { updateDoubanSub, type DoubanSub } from '@/api/extensionsHub'
import {
  updateKeywordSub,
  updateRssSub,
  updateTmdbSub,
  type KeywordSubscriptionItem,
  type RssSubscriptionItem,
  type TmdbSubscriptionItem,
} from '@/api/opsCenter'
import { updateMagnetSubscription, type MagnetSubscriptionItem } from '@/api/magnetTelegram'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

export type EditableSubPayload =
  | { source: 'douban'; item: DoubanSub }
  | { source: 'keyword'; item: KeywordSubscriptionItem }
  | { source: 'rss'; item: RssSubscriptionItem }
  | { source: 'tmdb'; item: TmdbSubscriptionItem }
  | { source: 'magnet'; item: MagnetSubscriptionItem }

const props = defineProps<{
  open: boolean
  target: EditableSubPayload | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'saved'): void
}>()

const { toast } = useToast()
const saving = ref(false)

const DOUBAN_OPTIONS = [
  { value: 'user_wish', label: '豆瓣用户「想看」' },
  { value: 'user_do', label: '豆瓣用户「在看」' },
  { value: 'user_collect', label: '豆瓣用户「看过」' },
  { value: 'doulist', label: '豆瓣片单 / 豆列' },
  { value: 'movie_hot', label: '豆瓣热门电影榜' },
  { value: 'tv_hot', label: '豆瓣热门剧集榜' },
  { value: 'tv_variety_show', label: '豆瓣热门综艺榜' },
  { value: 'movie_top250', label: '豆瓣电影 Top250' },
]

const form = reactive({
  name: '',
  enabled: true,
  auto_create_task: true,
  // douban
  main_category: 'user_wish',
  sub_category: '',
  top_n: 20,
  min_rating: 0,
  // keyword
  keywordsText: '',
  excludeText: '',
  qualityText: '',
  // rss
  feed_url: '',
  include_regex: '',
  exclude_regex: '',
  // tmdb
  kind: 'discover' as 'discover' | 'list' | 'person',
  media_type: 'tv' as 'tv' | 'movie' | 'all',
  target_id: '',
  min_vote: 7.5,
  // magnet
  keyword: '',
  savepath: '/离线下载',
  account_name: '',
  min_size_mb: 0,
  max_size_mb: 0,
  max_per_run: 5,
})

const initialForm = ref('')
const isDirty = computed(() => props.open && !!props.target && JSON.stringify(form) !== initialForm.value)

watch(
  () => [props.open, props.target] as const,
  ([isOpen, t]) => {
    if (!isOpen || !t) return
    if (t.source === 'douban') {
      form.name = t.item.name
      form.enabled = Boolean(t.item.enabled)
      form.auto_create_task = Boolean(t.item.auto_create_task)
      form.main_category = t.item.main_category || 'user_wish'
      form.sub_category = t.item.sub_category || ''
      form.top_n = Number(t.item.top_n || 20)
      form.min_rating = Number(t.item.min_rating || 0)
    } else if (t.source === 'keyword') {
      form.name = t.item.name
      form.enabled = Boolean(t.item.enabled)
      form.auto_create_task = Boolean(t.item.auto_create_task)
      form.keywordsText = (t.item.keywords || []).join(', ')
      form.excludeText = (t.item.exclude || []).join(', ')
      form.qualityText = (t.item.quality || []).join(', ')
      form.top_n = Number(t.item.top_n || 5)
    } else if (t.source === 'rss') {
      form.name = t.item.name
      form.enabled = Boolean(t.item.enabled)
      form.auto_create_task = Boolean(t.item.auto_create_task)
      form.feed_url = t.item.feed_url || ''
      form.include_regex = t.item.include_regex || ''
      form.exclude_regex = t.item.exclude_regex || ''
    } else if (t.source === 'tmdb') {
      form.name = t.item.name
      form.enabled = Boolean(t.item.enabled)
      form.auto_create_task = Boolean(t.item.auto_create_task)
      form.kind = t.item.kind || 'discover'
      form.media_type = t.item.media_type || 'tv'
      form.target_id = String(t.item.params?.list_id ?? t.item.params?.person_id ?? '')
      form.min_vote = Number(t.item.min_vote || 0)
      form.top_n = Number(t.item.top_n || 10)
    } else if (t.source === 'magnet') {
      form.name = t.item.name
      form.enabled = Boolean(t.item.enabled)
      form.keyword = t.item.keyword || ''
      form.include_regex = t.item.include_regex || ''
      form.exclude_regex = t.item.exclude_regex || ''
      form.savepath = t.item.savepath || '/离线下载'
      form.account_name = t.item.account_name || ''
      form.min_size_mb = Number(t.item.min_size_mb || 0)
      form.max_size_mb = Number(t.item.max_size_mb || 0)
      form.max_per_run = Number(t.item.max_per_run || 5)
    }
    initialForm.value = JSON.stringify(form)
  },
  { immediate: true },
)

const requestClose = useModalLeaveGuard(isDirty, () => emit('close'))

async function handleSave() {
  const t = props.target
  if (!t || saving.value) return
  if (!form.name.trim()) {
    toast.error('请填写订阅名称')
    return
  }
  saving.value = true
  try {
    if (t.source === 'douban') {
      if (!form.sub_category.trim()) {
        toast.error('请填写子分类 / 用户 ID / 豆列链接')
        return
      }
      await updateDoubanSub(t.item.id, {
        name: form.name.trim(),
        main_category: form.main_category,
        sub_category: form.sub_category.trim(),
        top_n: Number(form.top_n) || 20,
        min_rating: Number(form.min_rating) || 0,
        enabled: form.enabled,
        auto_create_task: form.auto_create_task,
      })
    } else if (t.source === 'keyword') {
      const keywords = form.keywordsText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean)
      if (!keywords.length) {
        toast.error('请至少填写一个关键词')
        return
      }
      await updateKeywordSub(t.item.id, {
        name: form.name.trim(),
        enabled: form.enabled,
        keywords,
        exclude: form.excludeText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean),
        quality: form.qualityText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean),
        top_n: Number(form.top_n) || 5,
        auto_create_task: form.auto_create_task,
      })
    } else if (t.source === 'rss') {
      if (!form.feed_url.trim()) {
        toast.error('请填写 RSS / Atom 地址')
        return
      }
      await updateRssSub(t.item.id, {
        name: form.name.trim(),
        enabled: form.enabled,
        feed_url: form.feed_url.trim(),
        include_regex: form.include_regex.trim() || null,
        exclude_regex: form.exclude_regex.trim() || null,
        auto_create_task: form.auto_create_task,
      })
    } else if (t.source === 'tmdb') {
      if (form.kind !== 'discover' && !form.target_id.trim()) {
        toast.error(`请填写 ${form.kind === 'list' ? 'List ID' : 'Person ID'}`)
        return
      }
      const nextParams: Record<string, any> = { ...(t.item.params || {}) }
      if (form.kind === 'list') {
        nextParams.list_id = form.target_id.trim()
      } else if (form.kind === 'person') {
        nextParams.person_id = Number(form.target_id.trim()) || form.target_id.trim()
      }
      await updateTmdbSub(t.item.id, {
        name: form.name.trim(),
        enabled: form.enabled,
        kind: form.kind,
        media_type: form.media_type,
        params: nextParams,
        min_vote: Number(form.min_vote) || 0,
        top_n: Number(form.top_n) || 10,
        auto_create_task: form.auto_create_task,
      })
    } else if (t.source === 'magnet') {
      if (!form.keyword.trim()) {
        toast.error('请填写搜索关键词')
        return
      }
      await updateMagnetSubscription(t.item.id, {
        name: form.name.trim(),
        enabled: form.enabled,
        keyword: form.keyword.trim(),
        include_regex: form.include_regex.trim(),
        exclude_regex: form.exclude_regex.trim(),
        savepath: form.savepath.trim() || '/离线下载',
        account_name: form.account_name.trim(),
        min_size_mb: Number(form.min_size_mb) || 0,
        max_size_mb: Number(form.max_size_mb) || 0,
        max_per_run: Number(form.max_per_run) || 5,
      })
    }
    toast.success(`已保存订阅「${form.name.trim()}」`)
    emit('saved')
    emit('close')
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存订阅失败'))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <BaseModal
    :open="open"
    hide-header
    width="max-w-xl"
    z-class="z-[85]"
    aria-label="编辑订阅"
    @close="requestClose"
  >
    <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
      <div class="flex min-w-0 items-center gap-2.5">
        <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
          <Pencil class="h-4 w-4" />
        </span>
        <div class="min-w-0">
          <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">编辑订阅规则</h3>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">修改规则参数后保存立即生效</p>
        </div>
      </div>
      <button
        type="button"
        class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
        aria-label="关闭"
        @click="requestClose"
      >
        <X class="h-4 w-4" />
      </button>
    </div>

    <div v-if="target" class="flex-1 space-y-4 overflow-y-auto px-5 py-4 sm:px-6 text-xs">
      <div class="grid gap-3 sm:grid-cols-2">
        <div class="space-y-1 sm:col-span-2">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">订阅名称</label>
          <Input v-model="form.name" placeholder="订阅名称" />
        </div>

        <template v-if="target.source === 'douban'">
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">来源类型</label>
            <select v-model="form.main_category" class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
              <option v-for="opt in DOUBAN_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">用户 ID / 豆列 / 子分类</label>
            <Input v-model="form.sub_category" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">拉取前 N 条</label>
            <Input v-model.number="form.top_n" type="number" min="1" max="100" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最低评分（0 不限）</label>
            <Input v-model.number="form.min_rating" type="number" step="0.1" min="0" max="10" />
          </div>
        </template>

        <template v-else-if="target.source === 'keyword'">
          <div class="space-y-1 sm:col-span-2">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">关键词（逗号或换行分隔）</label>
            <Input v-model="form.keywordsText" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">排除词（可选）</label>
            <Input v-model="form.excludeText" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">画质偏好</label>
            <Input v-model="form.qualityText" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单次最多保留条数</label>
            <Input v-model.number="form.top_n" type="number" min="1" max="50" />
          </div>
        </template>

        <template v-else-if="target.source === 'rss'">
          <div class="space-y-1 sm:col-span-2">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">RSS / Atom 地址</label>
            <Input v-model="form.feed_url" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">包含正则（可选）</label>
            <Input v-model="form.include_regex" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">排除正则（可选）</label>
            <Input v-model="form.exclude_regex" />
          </div>
        </template>

        <template v-else-if="target.source === 'tmdb'">
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">发现类型</label>
            <select v-model="form.kind" class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
              <option value="discover">热门 / 高分条件发现</option>
              <option value="list">公开片单 (List ID)</option>
              <option value="person">演员 / 导演作品集 (Person ID)</option>
            </select>
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">媒体类型</label>
            <select v-model="form.media_type" class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
              <option value="tv">剧集</option>
              <option value="movie">电影</option>
              <option value="all">全部</option>
            </select>
          </div>
          <div v-if="form.kind !== 'discover'" class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">{{ form.kind === 'list' ? 'TMDB List ID' : 'TMDB Person ID' }}</label>
            <Input v-model="form.target_id" />
          </div>
          <div v-else class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最低评分</label>
            <Input v-model.number="form.min_vote" type="number" step="0.1" min="0" max="10" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">拉取前 N 条</label>
            <Input v-model.number="form.top_n" type="number" min="1" max="50" />
          </div>
        </template>

        <template v-else-if="target.source === 'magnet'">
          <div class="space-y-1 sm:col-span-2">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">搜索关键词</label>
            <Input v-model="form.keyword" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">包含正则（可选）</label>
            <Input v-model="form.include_regex" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">排除正则（可选）</label>
            <Input v-model="form.exclude_regex" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">115 保存目录</label>
            <Input v-model="form.savepath" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">指定 115 账号名（留空自动）</label>
            <Input v-model="form.account_name" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最小体积 MB（0 不限）</label>
            <Input v-model.number="form.min_size_mb" type="number" min="0" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单次最多提交条数</label>
            <Input v-model.number="form.max_per_run" type="number" min="1" max="50" />
          </div>
        </template>
      </div>

      <div class="flex flex-wrap items-center gap-5 pt-1">
        <label class="inline-flex items-center gap-2 cursor-pointer">
          <ToggleSwitch v-model="form.enabled" />
          <span>启用此订阅</span>
        </label>
        <label v-if="target.source !== 'magnet'" class="inline-flex items-center gap-2 cursor-pointer">
          <ToggleSwitch v-model="form.auto_create_task" />
          <span>命中新片自动创建追剧任务</span>
        </label>
      </div>
    </div>

    <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
      <Button variant="outline" size="sm" class="rounded-full" @click="requestClose">取消</Button>
      <Button size="sm" class="rounded-full" :disabled="saving" @click="handleSave">
        <Loader2 v-if="saving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
        <Check v-else class="mr-1.5 h-3.5 w-3.5" />
        保存修改
      </Button>
    </div>
  </BaseModal>
</template>
