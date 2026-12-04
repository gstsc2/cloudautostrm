<script setup lang="ts">
import { reactive, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Save, Loader2, Clapperboard, BookOpen } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { useTMDBConfigQuery } from '@/hooks/queries/settings'
import { usePatchTMDBConfigMutation } from '@/hooks/mutations/settings'

const { toast } = useToast()

const { data: tmdbData } = useTMDBConfigQuery()
const mutation = usePatchTMDBConfigMutation()

const form = reactive({
  apiKeyInput: '',
  language: 'zh-CN',
  posterLanguage: 'zh-CN',
  enableGuessitFallbackRename: true,
  tvRenameTemplate: '{title}.S{season}E{episode}{ext}',
  movieRenameTemplate: '{title_dot}.{year}{ext}',
})

watch(tmdbData, (d) => {
  if (!d) return
  form.language = d.language || 'zh-CN'
  form.posterLanguage = d.poster_language || 'zh-CN'
  form.enableGuessitFallbackRename = !d.disable_guessit_tmdb_fallback_rename
  form.tvRenameTemplate = d.guessit_tmdb_tv_rename_template || '{title}.S{season}E{episode}{ext}'
  form.movieRenameTemplate = d.guessit_tmdb_movie_rename_template || '{title_dot}.{year}{ext}'
}, { immediate: true })

const LANGS = [
  { value: 'zh-CN', label: '中文 (zh-CN)' },
  { value: 'en-US', label: 'English (en-US)' },
  { value: 'ja-JP', label: '日本語 (ja-JP)' },
  { value: 'ko-KR', label: '한국어 (ko-KR)' },
]

function applyPreset(preset: 'simple' | 'mp_auto') {
  if (preset === 'simple') {
    form.tvRenameTemplate = '{title}.S{season}E{episode}{ext}'
    form.movieRenameTemplate = '{title_dot}.{year}{ext}'
    toast.info('已切换为「标准简洁」模板，点击下方保存生效')
  } else {
    form.tvRenameTemplate = '{title}.S{season}E{episode}.{media_tags}{ext}'
    form.movieRenameTemplate = '{title_dot}.{year}.{media_tags}{ext}'
    toast.info('已切换为「MoviePilot 自动保留画质/多版本」模板（HDR/SDR/杜比自动分开），点击下方保存生效')
  }
}

function save() {
  const payload: Parameters<typeof mutation.mutate>[0] = {
    language: form.language.trim() || null,
    poster_language: form.posterLanguage.trim() || null,
    disable_guessit_tmdb_fallback_rename: !form.enableGuessitFallbackRename,
    guessit_tmdb_tv_rename_template: form.tvRenameTemplate.trim() || null,
    guessit_tmdb_movie_rename_template: form.movieRenameTemplate.trim() || null,
  }
  const apiKey = form.apiKeyInput.trim()
  if (apiKey) (payload as any).api_key = apiKey
  mutation.mutate(payload, {
    onSuccess: () => { form.apiKeyInput = ''; toast.success('TMDB 配置已保存') },
    onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
  })
}
</script>

<template>
  <div class="w-full space-y-5">
    <SettingCard title="🎬 TMDB 配置" description="用于影视元数据刮削、海报与重命名" :icon="Clapperboard">
      <template #actions>
        <Badge v-if="tmdbData?.has_api_key" variant="outline" class="text-[10px]">API Key 已设置</Badge>
        <Badge v-else variant="destructive" class="text-[10px]">未设置</Badge>
      </template>

      <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
        <div class="space-y-4 xl:col-span-5">
          <div data-tour="tmdb-api-key">
            <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">API Key</label>
            <Input v-model="form.apiKeyInput" type="password" :placeholder="tmdbData?.has_api_key ? '已设置（留空不修改）' : '输入 TMDB API Key'" />
          </div>

          <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">语言</label>
              <select v-model="form.language" class="h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]">
                <option v-for="l in LANGS" :key="l.value" :value="l.value">{{ l.label }}</option>
              </select>
            </div>
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">海报语言</label>
              <select v-model="form.posterLanguage" class="h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]">
                <option v-for="l in LANGS" :key="l.value" :value="l.value">{{ l.label }}</option>
              </select>
            </div>
          </div>
        </div>

        <div class="space-y-4 xl:col-span-7">
          <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
            <div class="min-w-0">
              <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用 TMDB 智能兜底重命名</div>
              <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                当追剧任务已关联 TMDB 且未配置自定义正则时生效：常规剧集用 Guessit + 中文季集解析；<strong>综艺优先按 TMDB 播出日期（±2 天容差）与期数精准映射真实 SxxEyy</strong>，并对上/下/加更/纯享自动附加 Emby 多版本后缀（<code class="rounded bg-[hsl(var(--muted))] px-1">- 上</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">- 加更版</code>）防止同集覆盖。
              </p>
            </div>
            <ToggleSwitch v-model="form.enableGuessitFallbackRename" />
          </div>

          <div>
            <div class="mb-1.5 flex flex-wrap items-center justify-between gap-2">
              <span class="text-sm font-medium text-[hsl(var(--foreground))]">全局重命名模板（追剧任务与监控整理共享同步）</span>
              <div class="flex flex-wrap items-center gap-2">
                <Button type="button" variant="outline" size="sm" class="h-7 text-[11px]" @click="applyPreset('simple')">
                  标准简洁
                </Button>
                <Button type="button" variant="outline" size="sm" class="h-7 text-[11px]" @click="applyPreset('mp_auto')">
                  ✨ MP 自动多版本（HDR/SDR/杜比分开）
                </Button>
                <a
                  href="/docs#tmdb-variables"
                  target="_blank"
                  rel="noopener noreferrer"
                  title="查看模板变量说明（新页面打开）"
                  class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
                >
                  <BookOpen class="h-3 w-3" />
                  模板变量说明
                </a>
              </div>
            </div>
            <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div>
                <label class="mb-1.5 block text-xs text-[hsl(var(--muted-foreground))]">剧集模板</label>
                <Input v-model="form.tvRenameTemplate" placeholder="{title}.S{season}E{episode}.{media_tags}{ext}" />
              </div>
              <div>
                <label class="mb-1.5 block text-xs text-[hsl(var(--muted-foreground))]">电影模板</label>
                <Input v-model="form.movieRenameTemplate" placeholder="{title_dot}.{year}.{media_tags}{ext}" />
              </div>
            </div>
            <p class="mt-1.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              此模板同时作用于<strong>追剧任务 TMDB 兜底重命名</strong>与<strong>监控整理默认文件名模板</strong>（两边自动同步）。支持
              <code class="rounded bg-[hsl(var(--muted))] px-1">{media_tags}</code>（自动提取分辨率/片源/HDR/SDR/DV/帧率/编码/音轨，自动分开多版本）、
              <code class="rounded bg-[hsl(var(--muted))] px-1">{hdr}</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">{fps}</code>、
              <code class="rounded bg-[hsl(var(--muted))] px-1">{screen_size}</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">{video_codec}</code> 等全部变量与 MoviePilot 别名。
            </p>
          </div>
        </div>
      </div>

      <template #footer>
        <Button :disabled="mutation.isPending.value" @click="save">
          <Loader2 v-if="mutation.isPending.value" class="mr-2 h-4 w-4 animate-spin" />
          <Save v-else class="mr-2 h-4 w-4" />
          保存 TMDB 配置
        </Button>
      </template>
    </SettingCard>
  </div>
</template>
