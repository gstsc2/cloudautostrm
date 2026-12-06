<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Loader2, RefreshCw } from 'lucide-vue-next'

import { fetchRemoteLibraries } from '@/api/mediaTargets'
import MonitorModal from '@/components/business/monitor/MonitorModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type {
  MediaTargetFormPayload,
  MediaTargetItem,
  MediaTargetKind,
  RemoteLibraryItem,
} from '@/types/mediaTargets'

const props = defineProps<{
  open: boolean
  /** null = 新建 */
  target: MediaTargetItem | null
  saving?: boolean
}>()

const emit = defineEmits<{ close: []; submit: [payload: MediaTargetFormPayload] }>()

const { toast } = useToast()

const selectClass =
  'h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] outline-none focus:border-[hsl(var(--ring))]'

const KIND_OPTIONS: { value: MediaTargetKind; label: string }[] = [
  { value: 'emby', label: 'Emby / Jellyfin' },
  { value: 'plex', label: 'Plex' },
  { value: 'fnv', label: '飞牛影视 (fnv)' },
]

const dialog = reactive({
  form: {
    name: '',
    kind: 'emby' as MediaTargetKind,
    url: '',
    token: '',
    username: '',
    password: '',
    secret: '',
    api_key: '',
    remove_useless_wait: 180,
    strm_path_map: '',
    library_id_or_path: '',
    path_prefix: '',
    enabled: true,
  },
})

const remoteLibraries = ref<RemoteLibraryItem[]>([])
const loadingRemote = ref(false)

const isEdit = computed(() => Boolean(props.target))
const isFnv = computed(() => dialog.form.kind === 'fnv')

const urlPlaceholder = computed(() => {
  const map: Record<MediaTargetKind, string> = {
    emby: 'http://192.168.1.10:8096',
    plex: 'http://192.168.1.10:32400',
    fnv: 'http://192.168.1.10:5666',
  }
  return map[dialog.form.kind]
})

const libraryPlaceholder = computed(() => {
  const map: Record<MediaTargetKind, string> = {
    emby: '媒体库 ID（支持逗号多选，如 4,7；留空 = 整库刷新）',
    plex: '媒体库文件夹路径，如 /media/jellyfin/媒体库',
    fnv: '媒体库 guid（支持逗号多选；留空按路径前缀自动匹配）',
  }
  return map[dialog.form.kind]
})

const tokenHint = computed(() => {
  const map: Record<MediaTargetKind, string> = {
    emby: 'Emby / Jellyfin API Key',
    plex: 'X-Plex-Token',
    fnv: '飞牛 fnv_token（填了用户名密码可留空）',
  }
  return map[dialog.form.kind]
})

// v2.50.0 (B-06/UX-02): STRM 路径替换映射实时预览（模拟后端 apply_strm_path_mapping 算法）
const sampleContainerStrmPath = '/strm/115/Movies/Dune (2021)'
const mappedSamplePreview = computed(() => {
  const rawMap = dialog.form.strm_path_map.trim()
  if (rawMap) {
    const lines = rawMap.split(/\r?\n/).map((l) => l.trim()).filter(Boolean)
    const pairs: Array<[string, string]> = []
    for (const line of lines) {
      const m = line.match(/^(.+?)\s*(?:=>|->|=)\s*(.+)$/)
      if (m) {
        pairs.push([m[1].trim().replace(/\/+$/, '') || '/', m[2].trim().replace(/\/+$/, '') || '/'])
      }
    }
    pairs.sort((a, b) => b[0].length - a[0].length)
    for (const [src, dst] of pairs) {
      if (sampleContainerStrmPath === src || sampleContainerStrmPath.startsWith(`${src}/`)) {
        const tail = sampleContainerStrmPath.slice(src.length)
        return `${dst === '/' ? '' : dst}${tail}` || '/'
      }
    }
  }
  const prefix = dialog.form.path_prefix.trim().replace(/\/+$/, '')
  if (prefix) {
    const strmRoot = '/strm'
    if (sampleContainerStrmPath.startsWith(`${strmRoot}/`)) {
      return `${prefix}${sampleContainerStrmPath.slice(strmRoot.length)}`
    }
    return `${prefix}${sampleContainerStrmPath}`
  }
  return sampleContainerStrmPath
})

function resetForm() {
  const row = props.target
  dialog.form.name = row?.name || ''
  dialog.form.kind = (row?.kind as MediaTargetKind) || 'emby'
  dialog.form.url = row?.url || ''
  dialog.form.token = ''
  dialog.form.username = row?.username || ''
  dialog.form.password = ''
  dialog.form.secret = ''
  dialog.form.api_key = ''
  const ec = (row?.extra_config || {}) as Record<string, any>
  dialog.form.remove_useless_wait = Number(ec.remove_useless_wait ?? 180)
  dialog.form.strm_path_map = typeof ec.strm_path_map === 'string' ? ec.strm_path_map : ''
  dialog.form.library_id_or_path = row?.library_id_or_path || ''
  dialog.form.path_prefix = row?.path_prefix || ''
  dialog.form.enabled = row ? Boolean(row.enabled) : true
  remoteLibraries.value = []
}

watch(
  () => props.open,
  (open) => {
    if (open) resetForm()
  },
)

async function loadRemoteLibs() {
  if (!props.target?.id) return
  loadingRemote.value = true
  try {
    const res = await fetchRemoteLibraries(props.target.id)
    if (res.ok) {
      remoteLibraries.value = res.libraries || []
      toast.success(res.message || `已拉取 ${remoteLibraries.value.length} 个远端媒体库`)
    } else {
      toast.error(res.message || '拉取远端媒体库失败')
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '拉取远端媒体库失败'))
  } finally {
    loadingRemote.value = false
  }
}

function togglePickRemoteLib(lib: RemoteLibraryItem) {
  const val = dialog.form.kind === 'plex' ? lib.paths[0] || lib.id : lib.id
  const current = dialog.form.library_id_or_path
    .split(/[,，;]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  const idx = current.indexOf(val)
  if (idx >= 0) current.splice(idx, 1)
  else current.push(val)
  dialog.form.library_id_or_path = current.join(',')
}

function isLibPicked(lib: RemoteLibraryItem): boolean {
  const val = dialog.form.kind === 'plex' ? lib.paths[0] || lib.id : lib.id
  return dialog.form.library_id_or_path
    .split(/[,，;]+/)
    .map((s) => s.trim())
    .includes(val)
}

function handleSubmit() {
  const form = dialog.form
  const url = form.url.trim()
  if (!form.name.trim()) {
    toast.error('请填写名称')
    return
  }
  if (!url || !/^https?:\/\//i.test(url)) {
    toast.error('地址需以 http:// 或 https:// 开头')
    return
  }
  if (!isEdit.value && form.kind !== 'fnv' && !form.token.trim()) {
    toast.error('请填写 Token / API Key')
    return
  }
  if (!isEdit.value && form.kind === 'fnv' && !form.token.trim() && !(form.username.trim() && form.password.trim())) {
    toast.error('飞牛影视需填写 Token 或 用户名+密码')
    return
  }

  const payload: MediaTargetFormPayload = {
    name: form.name.trim(),
    kind: form.kind,
    url,
    library_id_or_path: form.library_id_or_path.trim() || null,
    path_prefix: form.path_prefix.trim() || null,
    enabled: form.enabled,
  }
  if (form.token.trim()) payload.token = form.token.trim()
  const extraConfig: Record<string, unknown> = {}
  if (form.strm_path_map.trim()) {
    extraConfig.strm_path_map = form.strm_path_map.trim()
  }
  if (form.kind === 'fnv') {
    payload.username = form.username.trim() || null
    if (form.password.trim()) payload.password = form.password.trim()
    if (form.secret.trim()) payload.secret = form.secret.trim()
    if (form.api_key.trim()) payload.api_key = form.api_key.trim()
    extraConfig.remove_useless_wait = Number(form.remove_useless_wait) || 180
  }
  payload.extra_config = Object.keys(extraConfig).length ? extraConfig : null
  emit('submit', payload)
}
</script>

<template>
  <MonitorModal
    :open="open"
    :title="isEdit ? '编辑媒体库目标' : '新建媒体库目标'"
    :subtitle="isEdit ? '敏感字段（Token / 密码 / 签名密钥）留空表示不修改' : '支持 Emby / Jellyfin / Plex / 飞牛影视完整协议（Jellyfin 自动兼容无 /emby 路由）'"
    width="max-w-2xl"
    @close="emit('close')"
  >
    <div class="space-y-4">
      <label class="block">
        <span class="field-label">名称</span>
        <Input v-model="dialog.form.name" placeholder="例如：主库 Emby / 飞牛影视" />
      </label>

      <div class="grid gap-4 sm:grid-cols-2">
        <label class="block">
          <span class="field-label">类型</span>
          <select v-model="dialog.form.kind" :class="selectClass">
            <option v-for="option in KIND_OPTIONS" :key="option.value" :value="option.value">
              {{ option.label }}
            </option>
          </select>
        </label>
        <label class="block">
          <span class="field-label">启用</span>
          <div class="flex h-10 items-center">
            <ToggleSwitch v-model="dialog.form.enabled" />
            <span class="ml-2 text-xs text-[hsl(var(--muted-foreground))]">
              {{ dialog.form.enabled ? '整理后自动刷新该库' : '暂不参与自动刷新' }}
            </span>
          </div>
        </label>
      </div>

      <label class="block">
        <span class="field-label">地址</span>
        <Input v-model="dialog.form.url" :placeholder="urlPlaceholder" />
      </label>

      <label class="block">
        <span class="field-label">
          Token / API Key
          <span v-if="isEdit && target?.token" class="ml-1 font-normal text-[hsl(var(--muted-foreground))]">
            （当前 ***，留空 = 不修改）
          </span>
        </span>
        <Input
          v-model="dialog.form.token"
          type="password"
          autocomplete="new-password"
          :placeholder="isEdit ? '留空表示不修改' : tokenHint"
        />
      </label>

      <!-- 飞牛影视完整认证与签名字段 -->
      <div v-if="isFnv" class="space-y-3 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 p-3">
        <div class="text-xs font-medium text-[hsl(var(--foreground))]">
          飞牛影视完整协议配置（支持账密登录与自动提取签名密钥）
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">用户名（飞牛影视账号）</span>
            <Input v-model="dialog.form.username" placeholder="可选，配了账密自动登录拿 token" />
          </label>
          <label class="block">
            <span class="field-label">
              密码
              <span v-if="isEdit && target?.password" class="font-normal text-[hsl(var(--muted-foreground))]">（已保存）</span>
            </span>
            <Input v-model="dialog.form.password" type="password" autocomplete="new-password" placeholder="留空表示不修改" />
          </label>
        </div>
        <div class="grid gap-3 sm:grid-cols-3">
          <label class="block">
            <span class="field-label">签名 Secret（可选，留空自动提取）</span>
            <Input v-model="dialog.form.secret" type="password" placeholder="自动从前端提取" />
          </label>
          <label class="block">
            <span class="field-label">签名 API Key（可选，留空自动提取）</span>
            <Input v-model="dialog.form.api_key" type="password" placeholder="自动从前端提取" />
          </label>
          <label class="block">
            <span class="field-label">刷新后清理等待（秒）</span>
            <Input v-model.number="dialog.form.remove_useless_wait" type="number" min="0" />
          </label>
        </div>
      </div>

      <div>
        <div class="mb-1 flex items-center justify-between">
          <span class="field-label mb-0">媒体库 ID / guid 或路径</span>
          <Button
            v-if="isEdit"
            variant="outline"
            size="sm"
            :disabled="loadingRemote"
            @click="loadRemoteLibs"
          >
            <Loader2 v-if="loadingRemote" class="mr-1 h-3 w-3 animate-spin" />
            <RefreshCw v-else class="mr-1 h-3 w-3" />
            拉取远端媒体库列表
          </Button>
        </div>
        <Input v-model="dialog.form.library_id_or_path" :placeholder="libraryPlaceholder" />
        <div v-if="remoteLibraries.length" class="mt-2 flex flex-wrap gap-1.5">
          <button
            v-for="lib in remoteLibraries"
            :key="lib.id"
            type="button"
            class="rounded-full border px-2.5 py-1 text-xs transition-colors"
            :class="
              isLibPicked(lib)
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 font-medium text-[hsl(var(--primary))]'
                : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))]/40'
            "
            @click="togglePickRemoteLib(lib)"
          >
            {{ lib.name }} ({{ lib.id }})
          </button>
        </div>
      </div>

      <label class="block">
        <span class="field-label">路径前缀（可选，整理后相对路径或 STRM 根替换）</span>
        <Input v-model="dialog.form.path_prefix" placeholder="媒体库侧看到的路径前缀，如 /media 或 /vol1/strm" />
        <p class="mt-1.5 text-xs text-[hsl(var(--muted-foreground))]">
          STRM 自动局部刷库时，系统会用此前缀<strong>替换</strong>本容器 <code>/strm</code> 根目录（绝不会拼成 <code>/vol1/strm/strm/...</code>）。
        </p>
      </label>

      <label class="block">
        <span class="field-label">STRM 路径替换映射（可选，优先级高于路径前缀，支持多行）</span>
        <textarea
          v-model="dialog.form.strm_path_map"
          rows="2"
          class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs text-[hsl(var(--foreground))] outline-none focus:border-[hsl(var(--ring))]"
          placeholder="/strm => /vol3/strm&#10;/media/cloud => /mnt/cloud"
        />
        <div class="mt-1.5 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-2.5 py-1.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
          映射预览：<span class="text-[hsl(var(--foreground))]">{{ sampleContainerStrmPath }}</span>
          <span class="mx-1.5">→</span>
          <span class="font-semibold text-emerald-600 dark:text-emerald-400">{{ mappedSamplePreview }}</span>
        </div>
      </label>
    </div>

    <template #footer>
      <Button variant="outline" size="sm" :disabled="saving" @click="emit('close')">取消</Button>
      <Button size="sm" :disabled="saving" @click="handleSubmit">
        {{ saving ? '保存中…' : '保存' }}
      </Button>
    </template>
  </MonitorModal>
</template>
