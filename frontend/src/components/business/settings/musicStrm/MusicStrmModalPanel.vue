<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Music, Plus, Trash2, Play, Square, ScanSearch } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import {
  getMusicConfig, saveMusicConfig, previewMusic, runMusic, cancelMusic, getMusicStatus,
  type MusicSettings, type MusicStatus, type MusicPreview,
} from '@/api/musicStrm'

const props = defineProps<{ canWrite: boolean }>()
const { toast } = useToast()
const settings = ref<MusicSettings>()
const config = computed(() => settings.value?.config)
const saved = ref('')
const dirty = computed(() => saved.value !== JSON.stringify(config.value))
const status = ref<MusicStatus>({ running: false, progress: null, history: [] })
const preview = ref<MusicPreview>()
const busy = ref('')
const error = ref('')
const pollError = ref(false)
const account = computed(() => settings.value?.accounts.find(a => a.enabled))
const locked = computed(() => !props.canWrite || !!busy.value || status.value.running)
const ready = computed(() => config.value?.sources.some(source => source.enabled))
const controller = new AbortController()
const { signal } = controller
let timer: ReturnType<typeof setTimeout> | undefined
let seq = 0
let inFlight = false
const field = 'mt-1.5 h-9 w-full min-w-0 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-sm focus-visible:outline-[hsl(var(--ring))]'
const panel = 'space-y-3 rounded-2xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card)/0.5)] p-4'
const muted = 'text-xs leading-relaxed text-[hsl(var(--muted-foreground))]'

watch(config, () => { preview.value = undefined }, { deep: true })

function addSource() {
  if (!account.value || !config.value) return
  const id = Array.from(crypto.getRandomValues(new Uint32Array(3)), n => n.toString(36)).join('-')
  config.value.sources.push({ id, account_id: account.value.id, cloud_path: '/', subdir_name: '', enabled: true })
}

async function poll() {
  if (inFlight || signal.aborted) return
  clearTimeout(timer)
  inFlight = true
  const current = seq
  try {
    const result = await getMusicStatus(signal)
    if (!signal.aborted && current === seq) {
      status.value = result
      pollError.value = false
    }
  } catch {
    if (!signal.aborted) pollError.value = true
  } finally {
    inFlight = false
    if (!signal.aborted && (status.value.running || pollError.value || current !== seq))
      timer = setTimeout(poll, current !== seq ? 0 : pollError.value ? 5000 : 1800)
  }
}

async function act(action: 'load' | 'save' | 'preview' | 'run' | 'cancel') {
  if (busy.value || signal.aborted) return
  busy.value = action
  error.value = ''
  try {
    if (action === 'load') {
      const data = await getMusicConfig(signal)
      if (signal.aborted) return
      saved.value = JSON.stringify(data.config)
      settings.value = data
      if (data.last_run) status.value.history = [data.last_run]
      await poll()
    } else if (config.value && settings.value && props.canWrite) {
      if (action === 'save') {
        const result = await saveMusicConfig(config.value, signal)
        if (signal.aborted) return
        settings.value.config = result
        saved.value = JSON.stringify(result)
        toast.success('音乐库设置已保存')
      } else if (action === 'preview') {
        preview.value = await previewMusic(config.value, signal)
      } else {
        if (action === 'run') {
          await runMusic(signal)
          status.value.running = true
          preview.value = undefined
        } else {
          await cancelMusic(signal)
          if (status.value.progress) status.value.progress.stopping = true
        }
        seq++
        await poll()
      }
    }
  } catch (e) {
    if (!signal.aborted) {
      error.value = extractErrorMessage(e, '操作未完成，请稍后重试。')
      if (action === 'run' || action === 'cancel') await poll()
    }
  } finally {
    busy.value = ''
  }
}

onMounted(() => act('load'))
onBeforeUnmount(() => {
  seq++
  controller.abort()
  clearTimeout(timer)
})
</script>

<template>
  <div class="space-y-4 text-sm">
    <div class="flex gap-3 rounded-2xl border border-[#E5B869]/35 bg-[#E5B869]/10 p-4">
      <Music class="mt-0.5 size-5 shrink-0 text-amber-700 dark:text-[#E5B869]" />
      <div class="space-y-1 leading-relaxed">
        <p>只为音频生成 STRM 播放文件，独立存放，不干扰影视库。将音乐目录添加到 Emby / Jellyfin 即可播放。</p>
        <p :class="muted">使用 Navidrome / Subsonic 听歌时，可直接挂载本站 WebDAV 网盘目录（/dav/）。</p>
      </div>
    </div>
    <p v-if="error" role="alert" class="text-rose-700 dark:text-rose-300">{{ error }}</p>
    <template v-if="settings && config">
      <p v-if="!settings.enabled" :class="muted">插件尚未启用。可以先保存设置和预演，再回到插件卡片开启同步。</p>
      <fieldset :disabled="locked" class="min-w-0 space-y-4">
        <section :class="panel">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h3 class="font-semibold">音乐来源</h3>
            <Button variant="outline" size="sm" :disabled="!account || locked" @click="addSource">
              <Plus class="mr-1 size-4" />添加来源
            </Button>
          </div>
          <p :class="muted">{{ account ? '每个来源使用不同的本地子目录。建议选择专辑所在的文件夹，避免扫描整个网盘。' : '请先在网盘管理中添加并启用账号。' }}</p>
          <div v-for="(source, index) in config.sources" :key="source.id"
            class="grid min-w-0 grid-cols-1 items-end gap-3 border-t border-[hsl(var(--border)/0.6)] pt-3 sm:grid-cols-[1fr_1.2fr_1fr_auto]">
            <label class="min-w-0 text-xs">网盘账号
              <select v-model="source.account_id" :class="field">
                <option v-for="item in settings.accounts" :key="item.id" :value="item.id" :disabled="!item.enabled">
                  {{ item.name }}{{ item.enabled ? '' : '（已停用）' }}
                </option>
              </select>
            </label>
            <label class="min-w-0 text-xs">网盘目录
              <input v-model.trim="source.cloud_path" :class="field" placeholder="/音乐/专辑" />
            </label>
            <label class="min-w-0 text-xs">本地子目录
              <input v-model.trim="source.subdir_name" :class="field" placeholder="例如 华语专辑" />
            </label>
            <div class="flex h-9 items-center justify-between gap-3">
              <ToggleSwitch v-model="source.enabled" aria-label="启用此来源" :disabled="locked" />
              <button type="button" aria-label="移除此来源" class="rounded-lg p-2 hover:bg-rose-500/10 hover:text-rose-600"
                @click="config.sources.splice(index, 1)"><Trash2 class="size-4" /></button>
            </div>
          </div>
        </section>

        <section :class="panel">
          <h3 class="font-semibold">保存与同步</h3>
          <div class="grid gap-3 sm:grid-cols-2">
            <label>音乐输出目录<input v-model.trim="config.output_dir" :class="field" /></label>
            <label>同步间隔
              <select v-model="config.interval_hours" :class="field">
                <option :value="0">只手动同步</option>
                <option v-for="n in [1, 6, 12, 24]" :key="n" :value="n">每 {{ n }} 小时</option>
              </select>
            </label>
          </div>
          <p :class="muted">默认写入 /strm-music。请确保本站可以写入此目录，且它与影视目录互不包含。</p>
          <div class="flex flex-wrap items-center gap-x-6 gap-y-3">
            <label class="flex items-center gap-2"><ToggleSwitch v-model="config.sync_lyrics" :disabled="locked" />同步歌词</label>
            <label class="flex items-center gap-2"><ToggleSwitch v-model="config.sync_covers" :disabled="locked" />同步封面</label>
            <label v-if="config.sync_lyrics || config.sync_covers" class="flex items-center gap-2">
              单个附件上限<input v-model.number="config.max_companion_size_mb" type="number" min="1" max="30"
                class="h-8 w-16 rounded-lg border bg-transparent px-2" />兆
            </label>
          </div>
          <details>
            <summary class="cursor-pointer text-xs">音频格式（{{ config.audio_extensions.length }} 种）</summary>
            <label class="mt-2 block text-xs">请用空格或逗号分隔，例如 .flac .mp3
              <input :class="field" :value="config.audio_extensions.join(' ')"
                @change="config.audio_extensions = ($event.target as HTMLInputElement).value.trim().toLowerCase().split(/[，,\s]+/)" />
            </label>
          </details>
          <div class="flex items-start justify-between gap-3 border-t border-[hsl(var(--border)/0.6)] pt-3">
            <div>清理网盘已移除的文件
              <p :class="muted">默认保留。开启后只清理本插件生成且未经修改的文件。扫描失败或目录为空时保留原文件。</p>
            </div>
            <ToggleSwitch v-model="config.delete_removed" :disabled="locked" aria-label="清理已移除的文件" />
          </div>
          <div class="flex items-center justify-between gap-3">
            <div>刷新 Emby / Jellyfin 音乐库<p :class="muted">只通知有变化的专辑目录。</p></div>
            <ToggleSwitch v-model="config.refresh_media_server" :disabled="locked" aria-label="刷新音乐库" />
          </div>
          <label v-if="config.refresh_media_server" class="block">媒体服务器
            <select v-model="config.media_server_target_id" :class="field">
              <option :value="null">所有已启用的 Emby / Jellyfin 服务器</option>
              <option v-for="item in settings.targets" :key="item.id" :disabled="!item.enabled" :value="item.id">
                {{ item.name }}{{ item.enabled ? '' : '（已停用）' }}
              </option>
            </select>
          </label>
        </section>
      </fieldset>

      <div v-if="canWrite" class="flex flex-wrap items-center gap-2">
        <Button variant="outline" :disabled="locked || !dirty" @click="act('save')">保存设置</Button>
        <Button variant="outline" :disabled="locked || !ready" @click="act('preview')">
          <ScanSearch class="mr-1.5 size-4" />{{ busy === 'preview' ? '正在预演…' : '预演扫描（不写文件）' }}
        </Button>
        <Button v-if="status.running" variant="outline" :disabled="!!busy || status.progress?.stopping" @click="act('cancel')">
          <Square class="mr-1.5 size-4" />{{ status.progress?.stopping ? '正在停止…' : '停止同步' }}
        </Button>
        <Button v-else :disabled="locked || dirty || !ready || !settings.enabled" @click="act('run')">
          <Play class="mr-1.5 size-4" />立即同步
        </Button>
        <span v-if="dirty" :class="muted">同步前请先保存设置。</span>
      </div>
      <p v-else :class="muted">当前账号只能查看音乐库设置。</p>
      <p v-if="pollError" role="status">暂时无法获取进度，正在重试。</p>
      <p v-if="status.running" role="status">正在同步音乐…
        <span v-if="status.progress?.total">当前来源已处理 {{ status.progress.done }} / {{ status.progress.total }} 个文件</span>
      </p>
      <section v-if="preview" :class="panel" aria-live="polite">
        <h3 class="font-semibold">{{ preview.message }}</h3>
        <p>预计写入 {{ preview.strm }} 首歌曲、{{ preview.lyrics }} 份歌词、{{ preview.covers }} 张封面，跳过 {{ preview.skipped }} 个，清理 {{ preview.deleted }} 个。</p>
        <details v-if="preview.samples.length" open>
          <summary class="cursor-pointer text-xs">预计写入的文件（最多展示 50 个）</summary>
          <ul class="mt-2 space-y-1 break-all text-xs"><li v-for="path in preview.samples" :key="path">{{ path }}</li></ul>
        </details>
      </section>
      <section :class="panel">
        <h3 class="font-semibold">最近同步</h3>
        <p v-if="!status.history.length" :class="muted">本次启动后还没有同步记录。</p>
        <div v-for="run in status.history" :key="run.finished_at" class="space-y-1">
          <p>{{ run.message }} <span :class="muted">{{ new Date(run.finished_at).toLocaleString('zh-CN') }}</span></p>
          <p :class="muted">歌曲 {{ run.strm }} · 歌词 {{ run.lyrics }} · 封面 {{ run.covers }} · 跳过 {{ run.skipped }} · 清理 {{ run.deleted }} · 失败 {{ run.errors }}</p>
        </div>
      </section>
    </template>
    <Button v-else-if="error" variant="outline" @click="act('load')">重新加载</Button>
    <p v-else>正在加载音乐库…</p>
  </div>
</template>
