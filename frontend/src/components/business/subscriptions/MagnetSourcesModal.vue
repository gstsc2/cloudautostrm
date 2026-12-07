<script setup lang="ts">
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ExternalLink, Loader2, Magnet, Save, X } from 'lucide-vue-next'
import { http } from '@/api/http'
import { fetchMagnetPresets, type MagnetPreset } from '@/api/magnetTelegram'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
  canWrite: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'saved'): void
}>()

const { toast } = useToast()
const loading = ref(false)
const savingSource = ref<string | null>(null)
const presets = ref<MagnetPreset[]>([])
const torznabForm = reactive({ enabled: false, server: '', token: '' })
const magnetRssForm = reactive({ enabled: false, server: '' })

async function loadSources() {
  loading.value = true
  try {
    const [pList, srcResp] = await Promise.all([
      fetchMagnetPresets(),
      http.get<{
        sources: Array<{ key: string; enabled: boolean; server?: string | null }>
      }>('/resource-search/sources'),
    ])
    presets.value = pList
    const sources = srcResp.data?.sources || []
    const tz = sources.find((s) => s.key === 'torznab')
    if (tz) {
      torznabForm.enabled = Boolean(tz.enabled)
      torznabForm.server = String(tz.server || '')
    }
    const rss = sources.find((s) => s.key === 'magnet_rss')
    if (rss) {
      magnetRssForm.enabled = Boolean(rss.enabled)
      magnetRssForm.server = String(rss.server || '')
    }
  } catch {
    toast.error('加载磁力搜索源配置失败')
  } finally {
    loading.value = false
  }
}

function applyPreset(p: MagnetPreset) {
  if (p.kind === 'torznab') {
    torznabForm.server = p.url
    torznabForm.enabled = true
    toast.success(`已填入 ${p.name} 模板，请补充 API Key 后保存`)
  } else {
    const cur = magnetRssForm.server
      .split(/[\r\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (!cur.includes(p.url)) cur.push(p.url)
    magnetRssForm.server = cur.join('\n')
    magnetRssForm.enabled = true
    toast.success(`已追加 ${p.name} 到磁力 RSS 源，请点击保存`)
  }
}

async function saveSearchSource(key: 'torznab' | 'magnet_rss') {
  savingSource.value = key
  try {
    const trimmedToken = torznabForm.token.trim()
    const payload =
      key === 'torznab'
        ? {
            enabled: torznabForm.enabled,
            server: torznabForm.server.trim(),
            ...(trimmedToken ? { token: trimmedToken } : {}),
          }
        : {
            enabled: magnetRssForm.enabled,
            server: magnetRssForm.server.trim(),
          }
    await http.patch(`/resource-search/sources/${key}`, payload)
    if (key === 'torznab') {
      torznabForm.token = ''
    }
    toast.success(`已保存 ${key === 'torznab' ? 'Torznab' : '磁力 RSS'} 搜索源`)
    emit('saved')
  } catch {
    // 全局拦截器提示
  } finally {
    savingSource.value = null
  }
}

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) {
    emit('close')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    torznabForm.token = ''
    if (isOpen) {
      window.addEventListener('keydown', handleKeydown)
      void loadSources()
    } else {
      window.removeEventListener('keydown', handleKeydown)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5"
      role="dialog"
      aria-modal="true"
      aria-label="磁力搜索源配置"
      @click.self="emit('close')"
    >
      <div class="modal-surface flex max-h-[90dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <!-- 顶栏 -->
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex min-w-0 items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
              <Magnet class="h-4.5 w-4.5" />
            </span>
            <div class="min-w-0">
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">磁力搜索源配置</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                Torznab（Prowlarr / Jackett）与磁力 RSS 聚合源，全局搜索与 115 磁力自动订阅共用
              </p>
            </div>
          </div>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 内容区 -->
        <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-4">
          <div v-if="loading" class="flex items-center justify-center gap-2 py-10 text-xs text-[hsl(var(--muted-foreground))]">
            <Loader2 class="h-4 w-4 animate-spin" />
            加载磁力搜索源配置中...
          </div>

          <template v-else>
            <div v-if="presets.length" class="flex flex-wrap items-center gap-1.5">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">快捷预设：</span>
              <button
                v-for="p in presets"
                :key="p.id"
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary))] hover:text-[hsl(var(--primary))] cursor-pointer"
                :title="p.note"
                @click="applyPreset(p)"
              >
                + {{ p.name }}
              </button>
            </div>

            <div class="grid gap-4 md:grid-cols-2">
              <div class="modal-inset rounded-2xl p-4 space-y-3">
                <div class="flex items-center justify-between gap-2">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">Torznab（Prowlarr / Jackett）</span>
                  <ToggleSwitch v-model="torznabForm.enabled" :disabled="!canWrite" />
                </div>
                <Input v-model="torznabForm.server" :disabled="!canWrite" placeholder="http://127.0.0.1:9696/1/api" class="text-xs" />
                <Input v-model="torznabForm.token" :disabled="!canWrite" type="password" placeholder="API Key（留空保持不变）" class="text-xs" />
                <Button size="sm" class="rounded-full" :disabled="!canWrite || savingSource === 'torznab'" @click="saveSearchSource('torznab')">
                  <Save class="mr-1.5 h-3.5 w-3.5" />
                  保存 Torznab
                </Button>
              </div>

              <div class="modal-inset rounded-2xl p-4 space-y-3">
                <div class="flex items-center justify-between gap-2">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">磁力 RSS 聚合源</span>
                  <ToggleSwitch v-model="magnetRssForm.enabled" :disabled="!canWrite" />
                </div>
                <textarea
                  v-model="magnetRssForm.server"
                  :disabled="!canWrite"
                  rows="3"
                  placeholder="支持多行地址与 {q} 关键词占位，例如：&#10;https://share.dmhy.org/topics/rss/rss.xml?keyword={q}"
                  class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs"
                />
                <Button size="sm" class="rounded-full" :disabled="!canWrite || savingSource === 'magnet_rss'" @click="saveSearchSource('magnet_rss')">
                  <Save class="mr-1.5 h-3.5 w-3.5" />
                  保存磁力 RSS
                </Button>
              </div>
            </div>
          </template>
        </div>

        <!-- 底栏 -->
        <div class="modal-footer flex flex-wrap items-center justify-between gap-2 px-5 py-3.5 sm:px-6">
          <RouterLink
            to="/settings?section=resource_search"
            class="inline-flex items-center gap-1 text-xs text-[hsl(var(--muted-foreground))] transition hover:text-[hsl(var(--primary))]"
            @click="emit('close')"
          >
            <span>管理全部网盘 / 磁力搜索源</span>
            <ExternalLink class="h-3.5 w-3.5" />
          </RouterLink>
          <Button variant="outline" size="sm" class="rounded-full" @click="emit('close')">关闭</Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
