<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Bot, Loader2, ScanSearch, Sparkles, TriangleAlert } from 'lucide-vue-next'

import { fetchAIConfig, testIdentify } from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import { mediaTypeText, stageText } from '@/lib/monitorOrganize'
import type { AIConfigItem, IdentifyCandidate, IdentifyTestResult } from '@/types/monitorOrganize'

const emit = defineEmits<{ (e: 'open-ai-config'): void }>()

const aiStatus = ref<AIConfigItem | null>(null)
onMounted(async () => {
  try {
    aiStatus.value = await fetchAIConfig()
  } catch {
    aiStatus.value = null
  }
})

const selectClass =
  'h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]'

const { toast } = useToast()

const identify = reactive({
  loading: false,
  filename: '',
  parentDir: '',
  mediaType: 'auto' as 'auto' | 'movie' | 'tv',
  useTmdb: true,
  aiEnabled: true,
  result: null as IdentifyTestResult | null,
})

const typeText = computed(() => {
  const type = identify.result?.type
  if (type === 'movie') return '电影'
  if (type === 'episode') return '剧集'
  return '—'
})

const confidencePercent = computed(() => Math.round(Number(identify.result?.confidence || 0) * 100))

const candidateKeys = computed(() => {
  const first = identify.result?.candidates?.[0]
  return first ? Object.keys(first) : []
})

const resultFields = computed(() => {
  const result = identify.result
  if (!result) return []
  return [
    { label: '原始文件名', value: result.filename, mono: true },
    { label: '清洗后名称', value: result.cleaned_name || '—' },
    { label: '标题', value: result.title || '—' },
    { label: '备用标题', value: result.title_alt || '—' },
    { label: '类型', value: typeText.value },
    { label: '年份', value: result.year ?? '—' },
    { label: '季', value: result.season ?? '—' },
    { label: '集', value: result.episode ?? '—' },
    ...(result.episode_range ? [{ label: '多集区间', value: `第 ${result.episode_range} 集` }] : []),
    { label: '分辨率', value: result.screen_size || '—' },
    { label: '媒体类型', value: mediaTypeText(result.media_type || '') },
    { label: 'TMDB ID', value: result.tmdb_id || '—' },
    { label: '整季合集', value: result.is_pack ? '是' : '否' },
    { label: '父目录', value: result.folder_name || '—' },
    { label: '原因', value: result.reason || '—' },
  ]
})

function formatCandidateValue(value: unknown) {
  if (value === null || value === undefined) return ''
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

async function runIdentify() {
  if (!identify.filename.trim()) {
    toast.error('请先填写文件名')
    return
  }
  identify.loading = true
  try {
    identify.result = await testIdentify({
      filename: identify.filename.trim(),
      parent_dir: identify.parentDir.trim(),
      media_type: identify.mediaType,
      use_tmdb: identify.useTmdb,
      ai_enabled: identify.aiEnabled,
    })
  } catch (error) {
    toast.error(extractErrorMessage(error, '识别测试失败'))
  } finally {
    identify.loading = false
  }
}
</script>

<template>
  <div class="space-y-4">
    <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
      <span class="font-medium text-[hsl(var(--foreground))]">用途说明：</span>
      「识别测试」为<strong>纯只读演练工具</strong>，输入任意文件名（及可选父目录）即可预览「规则 / TMDB / AI」识别结果、命中的分类目录与最终命名，不会对网盘做任何移动或改名操作。
    </div>
    <section class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 sm:p-5">
      <div class="space-y-4">
        <label class="block">
          <span class="field-label">文件名</span>
          <Input
            v-model="identify.filename"
            placeholder="例如：低智商犯罪.S01E02.2026.2160p.WEB-DL.mkv"
            @keyup.enter="runIdentify"
          />
        </label>
        <label class="block">
          <span class="field-label">父目录（可选，填了会按「作品目录优先」识别，和真实整理一致）</span>
          <Input v-model="identify.parentDir" placeholder="例如：/媒体库/待整理/低智商犯罪 (2026)" />
        </label>
        <div class="grid items-end gap-4 sm:grid-cols-4">
          <label class="block">
            <span class="field-label">媒体类型</span>
            <select v-model="identify.mediaType" :class="selectClass">
              <option value="auto">自动判断</option>
              <option value="movie">强制电影</option>
              <option value="tv">强制剧集</option>
            </select>
          </label>
          <div>
            <span class="field-label">使用 TMDB</span>
            <ToggleSwitch v-model="identify.useTmdb" />
          </div>
          <div>
            <div class="flex items-center justify-between gap-2">
              <span class="field-label">AI 兜底识别</span>
              <button
                type="button"
                class="mb-1 inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline"
                @click="emit('open-ai-config')"
              >
                <Bot class="h-3 w-3" />
                {{ aiStatus?.available ? `已就绪 (${aiStatus.model})` : '去配置 AI' }}
              </button>
            </div>
            <ToggleSwitch v-model="identify.aiEnabled" />
          </div>
          <Button :disabled="identify.loading" @click="runIdentify">
            <Loader2 v-if="identify.loading" class="mr-1 h-4 w-4 animate-spin" />
            <ScanSearch v-else class="mr-1 h-4 w-4" />
            开始识别
          </Button>
        </div>
      </div>
    </section>

    <section
      v-if="identify.result"
      class="space-y-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 sm:p-5"
    >
      <header class="flex flex-wrap items-center justify-between gap-2">
        <h3 class="flex items-center gap-2 text-sm font-semibold">
          <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
          识别结果
        </h3>
        <div class="flex flex-wrap items-center gap-2">
          <span class="pill" :class="identify.result.needs_confirm ? 'pill--warning' : 'pill--success'">
            {{ identify.result.needs_confirm ? '需要人工确认' : '可直接入库' }}
          </span>
          <span class="pill pill--info">阶段：{{ stageText(identify.result.stage) }}</span>
        </div>
      </header>

      <dl class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <div
          v-for="field in resultFields"
          :key="field.label"
          class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 px-3 py-2"
        >
          <dt class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ field.label }}</dt>
          <dd class="mt-0.5 break-words text-xs" :class="field.mono ? 'font-mono' : ''">{{ field.value }}</dd>
        </div>
      </dl>

      <div class="rounded-lg border border-[hsl(var(--border))] px-3 py-2">
        <div class="mb-1.5 flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
          <span>置信度</span>
          <span class="font-semibold text-[hsl(var(--foreground))]">{{ confidencePercent }}%</span>
        </div>
        <div class="h-2.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
          <div
            class="h-full rounded-full transition-all"
            :class="
              identify.result.needs_confirm
                ? 'bg-[hsl(35_92%_50%)]'
                : confidencePercent >= 80
                  ? 'bg-[hsl(145_63%_42%)]'
                  : 'bg-[hsl(var(--primary))]'
            "
            :style="{ width: `${confidencePercent}%` }"
          />
        </div>
      </div>

      <div v-if="candidateKeys.length">
        <div class="mb-1.5 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
          候选（{{ identify.result.candidates.length }}）
        </div>
        <div class="max-h-[320px] overflow-auto rounded-lg border border-[hsl(var(--border))]">
          <table class="mp-table w-full text-xs">
            <thead class="sticky top-0 bg-[hsl(var(--muted))]/80 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th v-for="key in candidateKeys" :key="key" class="px-3 py-2 font-medium">{{ key }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(candidate, index) in identify.result.candidates" :key="index" class="border-t border-[hsl(var(--border))]">
                <td
                  v-for="key in candidateKeys"
                  :key="key"
                  class="max-w-[260px] truncate px-3 py-1.5"
                  :title="formatCandidateValue((candidate as IdentifyCandidate)[key])"
                >
                  {{ formatCandidateValue((candidate as IdentifyCandidate)[key]) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <div v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-14 text-center">
      <TriangleAlert class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground))]" />
      <p class="mt-3 text-sm text-[hsl(var(--muted-foreground))]">填一个文件名，点「开始识别」看看会识别成什么</p>
    </div>
  </div>
</template>
