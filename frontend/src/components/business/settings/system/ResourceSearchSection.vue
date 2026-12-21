<script setup lang="ts">
import { computed, onMounted, reactive, ref, toRaw, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Save, Loader2, RefreshCw, Search, CalendarCheck } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useResourceSearchSourcesQuery } from '@/hooks/queries/settings'
import { usePatchResourceSearchSourceMutation } from '@/hooks/mutations/settings'
import { useSearchRequest } from '@/lib/searchRequest'
import { enableBuiltinSources, checkinJuyingSource, checkinRe0Source, testTgUserSearch, type patchResourceSearchSource, type TgUserSearchTestResult } from '@/api/resourceSearch'
import { fetchResourceSearchHealth, type ResourceSearchHealthItem } from '@/api/opsCenter'
import { registerSettingsDirtyChecker } from '@/composables/useSettingsDirtyGuard'
import Re0CredentialFields from './Re0CredentialFields.vue'

const router = useRouter()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()

const { data: rsData, isLoading, isFetching, refetch } = useResourceSearchSourcesQuery()
const mutation = usePatchResourceSearchSourceMutation()
const checkingInJuying = ref(false)
const checkingInRe0 = ref(false)
const refreshing = ref(false)
const probingHealth = ref(false)
const sourceHealthMap = ref<Record<string, ResourceSearchHealthItem>>({})
const tgTestKeyword = ref('')
const tgTesting = ref(false)
const tgTestResult = ref<TgUserSearchTestResult | null>(null)

const healthRequest = useSearchRequest(() => { probingHealth.value = false })
const testRequest = useSearchRequest(() => { tgTesting.value = false })
const refreshRequest = useSearchRequest(() => { refreshing.value = false })
const enabling = ref(false)
const enableRequest = useSearchRequest(() => { enabling.value = false })
const telegram = computed(() => rsData.value?.sources.find(s => s.key === 'tg_web'))
const channelNames = computed(() => telegram.value?.default_channels ?? [])
const enabledCount = computed(() => rsData.value?.sources.filter(s => s.enabled).length ?? 0)
const builtins = ['tg_web', 'mikan'] as const

async function enableSources(includeTelegram: boolean) {
  const req = enableRequest.start()
  enabling.value = true
  try {
    await enableBuiltinSources(req.signal, includeTelegram)
    if (!req.current()) return
    await refetch()
    if (req.current()) void loadSourceHealth(true)
  } catch (err) {
    if (!req.ignore(err)) {
      toast.error('未能启用全部搜索源，请检查设置')
      void refetch()
    }
  } finally {
    if (req.current()) enabling.value = false
  }
}

function healthFor(key: string): ResourceSearchHealthItem | null {
  return sourceHealthMap.value[key] || null
}

function isCoolingDown(key: string): boolean {
  const item = healthFor(key)
  if (!item) return false
  return item.circuit_state === 'open' || Number(item.cooldown_remaining_s || 0) > 0
}

function cooldownLabel(key: string): string {
  const item = healthFor(key)
  const rem = Math.max(1, Number(item?.cooldown_remaining_s || 0))
  return `熔断冷却中 · 剩余 ${rem}s`
}

async function loadSourceHealth(force = false) {
  const req = healthRequest.start()
  probingHealth.value = true
  try {
    const res = await fetchResourceSearchHealth(force, req.signal)
    if (!req.current()) return
    const nextMap: Record<string, ResourceSearchHealthItem> = {}
    for (const item of res?.items || []) {
      if (item?.key) nextMap[item.key] = item
    }
    sourceHealthMap.value = nextMap
    if (force) {
      toast.success(`已完成搜索源探活（可用 ${res.healthy_count}/${res.enabled_count}）`)
    }
  } catch (err: any) {
    if (force && !req.ignore(err)) {
      toast.error(err?.response?.data?.message || '搜索源探活失败')
    }
  } finally {
    if (req.current()) probingHealth.value = false
  }
}

onMounted(() => {
  void loadSourceHealth(false)
})

async function handleTestTgUserSearch() {
  const kw = tgTestKeyword.value.trim()
  if (!kw) return
  const req = testRequest.start()
  tgTesting.value = true
  tgTestResult.value = null
  try {
    const res = await testTgUserSearch({
      keyword: kw,
      limit: 15,
      scope: form.tg_user.server === 'all' ? 'all' : 'monitored',
    }, req.signal)
    if (!req.current()) return
    tgTestResult.value = res
    if (res.ok) {
      toast.success(`TG 测试检索完成：命中 ${res.count} 条（${res.latency_ms}ms）`)
    } else {
      toast.error(res.error || 'TG 频道检索测试失败')
    }
  } catch (err: any) {
    if (!req.ignore(err)) toast.error(err?.response?.data?.message || 'TG 频道检索测试失败')
  } finally {
    if (req.current()) tgTesting.value = false
  }
}

const DRIVE_SCOPE_OPTIONS: Array<{ key: string; label: string }> = [
  { key: '115', label: '115 网盘' },
  { key: 'magnet', label: '离线磁力' },
  { key: 'quark', label: '夸克' },
  { key: 'cloud189', label: '天翼' },
  { key: 'uc', label: 'UC' },
  { key: 'aliyun', label: '阿里' },
  { key: '123pan', label: '123 云盘' },
  { key: 'cloud139', label: '移动云盘' },
  { key: 'baidu', label: '百度' },
  { key: 'xunlei', label: '迅雷' },
  { key: 'guangya', label: '光鸭' },
]

const defaults = {
  tg_web: { enabled: false, server: '', drive_scopes: [] as string[], default_drive_scopes: [] as string[], drive_scopes_source: 'default' },
  mikan: { enabled: false, server: '', drive_scopes: ['115', 'magnet'], default_drive_scopes: ['115', 'magnet'], drive_scopes_source: 'default' },
  net: { enabled: false, server: '', drive_scopes: [] as string[], default_drive_scopes: [] as string[], drive_scopes_source: 'default' as string },
  cloudsaver: {
    enabled: false,
    server: '',
    username: '',
    passwordInput: '',
    configured: false,
    tokenConfigured: false,
    passwordConfigured: false,
    drive_scopes: [] as string[],
    default_drive_scopes: [] as string[],
    drive_scopes_source: 'default' as string,
  },
  pansou: { enabled: false, server: '', drive_scopes: [] as string[], default_drive_scopes: [] as string[], drive_scopes_source: 'default' as string },
  tg_user: {
    enabled: false,
    server: 'monitored',
    configured: false,
    monitoredChatsCount: 0,
    monitorConnected: false,
    drive_scopes: [] as string[],
    default_drive_scopes: [] as string[],
    drive_scopes_source: 'default' as string,
  },
  juying: {
    enabled: false,
    checkin_enabled: true,
    drive_scopes: ['115', 'magnet'] as string[],
    default_drive_scopes: ['115', 'magnet'] as string[],
    drive_scopes_source: 'default' as string,
    server: 'https://www.jying.top',
    username: '',
    tokenInput: '',
    configured: false,
    tokenConfigured: false,
    last_checkin_at: '' as string | null,
    last_checkin_result: '' as string | null,
  },
  re0: {
    enabled: false,
    checkin_enabled: true,
    checkin_is_gambler: false,
    drive_scopes: ['115', 'magnet'] as string[],
    default_drive_scopes: ['115', 'magnet'] as string[],
    drive_scopes_source: 'default' as string,
    server: 'https://re0.me',
    username: '',
    tokenInput: '',
    configured: false,
    tokenConfigured: false,
    last_checkin_at: '' as string | null,
    last_checkin_result: '' as string | null,
  },
}

type SourceKey = keyof typeof defaults
const sourceKeys = Object.keys(defaults) as SourceKey[]
const form = reactive(structuredClone(defaults))
const loaded = reactive(structuredClone(defaults))

registerSettingsDirtyChecker(
  () => sourceKeys.some(key => JSON.stringify(form[key]) !== JSON.stringify(loaded[key])),
  () => Object.assign(form, structuredClone(toRaw(loaded))),
)

function toggleDriveScope(sourceKey: keyof typeof form, driveKey: string) {
  const list = form[sourceKey].drive_scopes
  const idx = list.indexOf(driveKey)
  if (idx >= 0) list.splice(idx, 1)
  else list.push(driveKey)
  form[sourceKey].drive_scopes_source = 'explicit'
}

function clearDriveScopes(sourceKey: keyof typeof form) {
  form[sourceKey].drive_scopes = []
  form[sourceKey].drive_scopes_source = 'explicit'
}

function resetDriveScopesToDefault(sourceKey: keyof typeof form) {
  form[sourceKey].drive_scopes = [...form[sourceKey].default_drive_scopes]
  form[sourceKey].drive_scopes_source = 'default'
  mutation.mutate(
    { key: sourceKey, payload: { reset_drive_scopes: true } },
    {
      onSuccess: () => toast.success('已恢复默认网盘范围'),
      onError: (err: any) => toast.error(err?.response?.data?.message || '恢复默认失败'),
    },
  )
}

function syncFormFromSources(d: typeof rsData.value, saved?: { key: SourceKey; submitted: Record<string, unknown> }) {
  if (!d?.sources) return
  for (const key of sourceKeys) {
    const row = d.sources.find(s => s.key === key)
    if (!row) continue
    const checkin = key === 'juying' || key === 're0'
    const fallbackScopes = checkin ? ['115', 'magnet'] : []
    const next = {
      ...defaults[key],
      enabled: row.enabled,
      server: row.server || (checkin ? defaults[key].server : ''),
      drive_scopes: Array.isArray(row.drive_scopes) ? [...row.drive_scopes] : [...fallbackScopes],
      default_drive_scopes: Array.isArray(row.default_drive_scopes) ? [...row.default_drive_scopes] : fallbackScopes,
      drive_scopes_source: row.drive_scopes_source || 'default',
    }
    if (checkin || key === 'cloudsaver') {
      Object.assign(next, {
        username: row.username || '',
        configured: Boolean(row.configured),
        tokenConfigured: Boolean(row.token_configured),
      })
    }
    if (checkin) {
      Object.assign(next, {
        checkin_enabled: row.enabled && (row.checkin_enabled ?? true),
        last_checkin_at: row.last_checkin_at || null,
        last_checkin_result: row.last_checkin_result || null,
      })
    }
    if (key === 're0') Object.assign(next, { checkin_is_gambler: Boolean(row.checkin_is_gambler) })
    if (key === 'cloudsaver') Object.assign(next, { passwordConfigured: Boolean(row.password_configured) })
    if (key === 'tg_user') {
      Object.assign(next, {
        server: row.server === 'all' ? 'all' : 'monitored',
        configured: Boolean(row.configured),
        monitoredChatsCount: Number(row.tg_monitored_chats_count || 0),
        monitorConnected: Boolean(row.tg_monitor_connected),
      })
    }

    // Compare against the submitted values on save so edits made in flight survive too.
    const draft: Record<string, unknown> = form[key]
    const base: Record<string, unknown> = saved?.key === key ? saved.submitted : loaded[key]
    // Keep credentials with the site the user entered them for, even if the server changed remotely.
    const editingCredentials = ['username', 'tokenInput', 'passwordInput'].some(field => draft[field] !== base[field])
    for (const [field, value] of Object.entries(next)) {
      if (field === 'server' && editingCredentials) continue
      if (JSON.stringify(draft[field]) === JSON.stringify(base[field])) {
        draft[field] = Array.isArray(value) ? [...value] : value
      }
    }
    Object.assign(loaded[key], next)
  }
}

watch([tgTestKeyword, () => form.tg_user.server], () => {
  testRequest.cancel()
  tgTestResult.value = null
}, { flush: 'sync' })

watch(rsData, (d) => syncFormFromSources(d), { immediate: true })

async function handleRefresh() {
  const req = refreshRequest.start()
  healthRequest.cancel()
  testRequest.cancel()
  refreshing.value = true
  try {
    const res = await refetch()
    if (!req.current() || (res.error && req.ignore(res.error))) return
    if (res.error) {
      toast.error((res.error as any)?.response?.data?.message || (res.error as any)?.message || '刷新资源搜索配置失败')
      return
    }
    syncFormFromSources(res.data || rsData.value)
    void loadSourceHealth(false)
    toast.success('已刷新资源搜索配置')
  } catch (err) {
    if (!req.ignore(err)) toast.error('刷新资源搜索配置失败')
  } finally {
    if (req.current()) refreshing.value = false
  }
}

// v2.37.12: 聚影 / RE0 主开关关闭时前端立即联动关闭自动签到
watch(() => form.juying.enabled, (on) => {
  if (!on) form.juying.checkin_enabled = false
})
watch(() => form.re0.enabled, (on) => {
  if (!on) form.re0.checkin_enabled = false
})

function saveSource(key: SourceKey) {
  const row = form[key]
  const payload: Parameters<typeof patchResourceSearchSource>[1] = {
    enabled: row.enabled,
    server: row.server.trim(),
  }
  // An explicit empty list means unrestricted. Omit inherited scopes on unrelated saves.
  if (row.drive_scopes_source === 'explicit') payload.drive_scopes = [...row.drive_scopes]
  else if (loaded[key].drive_scopes_source === 'explicit') payload.reset_drive_scopes = true

  if (key === 'tg_user') {
    payload.server = row.server === 'all' ? 'all' : 'monitored'
  } else if (key === 'juying' || key === 're0') {
    const source = form[key]
    const token = source.tokenInput.trim()
    payload.server ||= defaults[key].server
    payload.username = source.username.trim()
    payload.checkin_enabled = source.checkin_enabled
    if (key === 're0') payload.checkin_is_gambler = form.re0.checkin_is_gambler
    if (token) {
      payload.token = token
      if (!source.tokenConfigured) payload.enabled = true
    }
  } else if (key === 'cloudsaver') {
    payload.username = form.cloudsaver.username.trim()
    const pw = form.cloudsaver.passwordInput.trim()
    if (pw) payload.password = pw
  }
  const submitted = structuredClone(toRaw(form[key]))
  mutation.mutate({ key, payload }, {
    onSuccess: (data) => {
      syncFormFromSources(data, { key, submitted })
      void loadSourceHealth()
      toast.success(
        key === 'net' && form.net.enabled
          ? '已启用网络搜索 (net)：注意该公共源通常有 3–5 秒延迟且结果偏杂，建议仅作临时应急'
          : '已保存',
      )
    },
    onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
  })
}

async function handleJuyingCheckin() {
  checkingInJuying.value = true
  try {
    const res = await checkinJuyingSource()
    if (res.ok) toast.success(res.message || '聚影签到成功')
    else toast.error(res.message || '聚影签到失败')
    await refetch()
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '聚影签到请求失败')
  } finally {
    checkingInJuying.value = false
  }
}

async function handleRe0Checkin() {
  checkingInRe0.value = true
  try {
    const res = await checkinRe0Source(form.re0.checkin_is_gambler)
    if (res.ok) toast.success(res.message || 'RE0 签到成功')
    else toast.error(res.message || 'RE0 签到失败')
    await refetch()
  } catch (err: any) {
    toast.error(err?.response?.data?.message || 'RE0 签到请求失败')
  } finally {
    checkingInRe0.value = false
  }
}
</script>

<template>
  <div class="w-full space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-2.5">
      <div>
        <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">🔎 资源搜索源</h2>
        <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">统一管理盘搜源、聚影 / RE0 与 Telegram 频道搜索接口</p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2.5 py-1 text-xs font-medium text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary)/0.45)] hover:text-[hsl(var(--foreground))] cursor-pointer"
          @click="router.push('/settings?section=plugins&builtin=site_checkin')"
        >
          <CalendarCheck class="h-3.5 w-3.5 text-amber-500" />
          <span>自动签到 →</span>
        </button>
        <Button
          variant="outline"
          size="sm"
          title="强制试探恢复搜索源状态"
          :disabled="probingHealth"
          @click="loadSourceHealth(true)"
        >
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-spin': probingHealth }" />
          探活
        </Button>
        <Button
          variant="outline"
          size="sm"
          title="刷新资源搜索配置"
          :disabled="refreshing || isFetching"
          @click="handleRefresh"
        >
          <RefreshCw class="h-4 w-4" :class="{ 'animate-spin': refreshing || isFetching }" />
        </Button>
      </div>
    </div>

    <div v-if="isLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
      <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
    </div>

    <div v-else class="grid grid-cols-1 items-start gap-5 xl:grid-cols-2">
      <div class="modal-inset flex flex-wrap items-center gap-3 rounded-2xl p-4 text-xs xl:col-span-2">
        <span class="flex-1 min-w-[min(12.5rem,100%)]">已启用 {{ enabledCount }} 个搜索源。直连推荐蜜柑和内置聚合，有代理时可用蜜柑和 Telegram 公开频道。</span>
        <Button size="sm" :disabled="!canWrite || enabling" @click="enableSources(telegram?.proxy_mode !== 'direct')">一键启用内置免配源</Button>
        <Button size="sm" variant="outline" :disabled="!canWrite || enabling" @click="enableSources(telegram?.proxy_mode === 'direct')">
          {{ telegram?.proxy_mode === 'direct' ? '我有透明代理，启用代理组合' : '启用直连组合' }}
        </Button>
      </div>
      <SettingCard v-for="key in builtins" :key="key" :icon="Search"
        :title="key === 'tg_web' ? 'Telegram 公开频道直搜' : '蜜柑计划动漫源'"
        :description="key === 'tg_web' ? '无需登录，按已启用网盘优先搜索相关频道。' : '搜索动漫磁力链接，默认用于 115 网盘离线下载。'">
        <template #actions><ToggleSwitch v-model="form[key].enabled" /></template>
        <div class="space-y-3 text-xs leading-relaxed">
          <template v-if="key === 'tg_web'">
            <div class="rounded-xl p-3" :class="telegram?.proxy_mode === 'direct' ? 'bg-amber-500/10 text-amber-700 dark:text-amber-300' : 'bg-emerald-500/10'">
              {{ telegram?.proxy_summary }} · 已保存 {{ telegram?.effective_channels_count ?? 0 }} 个生效频道
              <p v-if="telegram?.proxy_mode === 'direct'">国内直连通常无法访问 Telegram。路由器已开启代理时可忽略。
                <button type="button" class="underline" @click="router.push('/settings?section=system&sub=network')">去配置出站代理 →</button>
              </p>
            </div>
            <label class="block">自定义频道（最多 30 个）
              <textarea v-model="form.tg_web.server" maxlength="4096" rows="3" class="mt-1 w-full rounded-xl border bg-transparent p-2"
                placeholder="每行一个频道名、@频道名、t.me 链接，或直接粘贴 CloudSaver 频道清单（JSON）" />
            </label>
            <div v-if="!form.tg_web.server.trim()" class="space-y-2 rounded-xl bg-muted/40 p-3">
              <p>留空使用以下 {{ channelNames.length }} 个内置频道</p>
              <ul class="grid gap-1 sm:grid-cols-2">
                <li v-for="name in channelNames" :key="name" class="break-all">
                  {{ telegram?.default_channel_labels?.[name] || '社区频道' }} <span class="text-muted-foreground">@{{ name }}</span>
                </li>
              </ul>
              <button type="button" class="underline" :disabled="channelNames.length > 30" @click="form.tg_web.server = channelNames.join('\n')">载入内置清单以便增删</button>
            </div>
            <button v-else type="button" class="underline" @click="form.tg_web.server = ''">恢复内置默认</button>
          </template>
          <template v-else>
            <label class="block">自定义镜像地址<Input v-model="form.mikan.server" placeholder="留空自动选择镜像" /></label>
            <p v-if="!form.mikan.server.trim()" class="rounded-xl bg-muted/40 p-3">默认优先使用 https://mikanime.tv，连接失败时切换至备用镜像 https://mikanani.me，并优先使用最近连接成功的镜像。</p>
            <button v-else type="button" class="underline" @click="form.mikan.server = ''">恢复默认镜像</button>
          </template>
          <p>适用网盘（不选表示不限）</p>
          <div class="flex flex-wrap gap-1.5">
            <button v-for="opt in DRIVE_SCOPE_OPTIONS" :key="opt.key" type="button"
              class="rounded-full border px-2.5 py-1" :aria-pressed="form[key].drive_scopes.includes(opt.key)"
              :class="{ 'border-primary bg-primary/10 text-primary': form[key].drive_scopes.includes(opt.key) }"
              @click="toggleDriveScope(key, opt.key)">{{ opt.label }}</button>
            <button type="button" class="underline" @click="form[key].drive_scopes = [...form[key].default_drive_scopes]; form[key].drive_scopes_source = 'default'">恢复默认范围</button>
          </div>
          <p v-if="form[key].enabled && healthFor(key)?.enabled">{{ healthFor(key)?.message }}</p>
        </div>
        <template #footer>
          <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource(key)">保存</Button>
        </template>
      </SettingCard>

      <!-- Net -->
      <SettingCard title="网络搜索 (net)" description="公共聚合接口（第三方站点可能波动，推荐优先使用 PanSou / CloudSaver / TG / HDHive）" :icon="Search">
        <template #actions>
          <div class="flex items-center gap-2">
            <span
              v-if="isCoolingDown('net')"
              class="rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              :title="healthFor('net')?.cooldown_reason || healthFor('net')?.message"
            >
              {{ cooldownLabel('net') }}
            </span>
            <ToggleSwitch v-model="form.net.enabled" />
          </div>
        </template>
        <label class="block text-xs">聚合地址（最多 5 个，支持 PanSou）
          <textarea v-model="form.net.server" maxlength="4096" rows="3" class="mt-1 w-full rounded-xl border bg-transparent p-2" placeholder="每行一个地址，按顺序尝试" />
        </label>
        <p v-if="!form.net.server.trim()" class="rounded-xl bg-muted/40 p-3 text-xs">留空使用内置公共聚合站，未找到结果或连接失败时会依次尝试容器配置的备用地址。</p>
        <div
          v-if="form.net.enabled"
          data-testid="net-source-latency-warning"
          class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11.5px] leading-relaxed text-amber-800 dark:text-amber-300"
        >
          <strong>使用提示：</strong>该源接入第三方公共聚合站，单次搜索通常有 <strong>3–5 秒延迟</strong>，且返回结果容易偏杂（常混入无关条目）。仅建议临时应急手搜使用；日常搜片与自动追剧建议优先配置 <strong>PanSou / CloudSaver / TG 频道 / HDHive</strong>，配好自建源后建议关闭本项以免拖慢整体搜索或抓偏资源。
        </div>
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">适用网盘范围（留空表示不限）</span>
            <button
              v-if="form.net.drive_scopes.length"
              type="button"
              class="text-[11px] text-primary hover:underline"
              @click="clearDriveScopes('net')"
            >
              清空（不限）
            </button>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="opt in DRIVE_SCOPE_OPTIONS"
              :key="'net-' + opt.key"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition"
              :class="
                form.net.drive_scopes.includes(opt.key)
                  ? 'border-primary bg-primary/10 font-medium text-primary'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
              "
              @click="toggleDriveScope('net', opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <template #footer>
          <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource('net')">
            <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
          </Button>
        </template>
      </SettingCard>

      <!-- CloudSaver -->
      <SettingCard title="CloudSaver" description="对接自建 CloudSaver 服务">
        <template #actions>
          <div class="flex items-center gap-2">
            <span
              v-if="isCoolingDown('cloudsaver')"
              class="rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              :title="healthFor('cloudsaver')?.cooldown_reason || healthFor('cloudsaver')?.message"
            >
              {{ cooldownLabel('cloudsaver') }}
            </span>
            <ToggleSwitch v-model="form.cloudsaver.enabled" />
          </div>
        </template>
        <div>
          <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">服务器地址</label>
          <Input v-model="form.cloudsaver.server" placeholder="http://localhost:port" />
        </div>
        <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">用户名</label>
            <Input v-model="form.cloudsaver.username" placeholder="用户名" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">密码（留空不修改）</label>
            <Input
              v-model="form.cloudsaver.passwordInput"
              type="password"
              :placeholder="form.cloudsaver.passwordConfigured || form.cloudsaver.tokenConfigured ? '已配置凭据（留空保持不变）' : '输入新密码'"
            />
          </div>
        </div>
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">适用网盘范围（留空表示不限）</span>
            <button
              v-if="form.cloudsaver.drive_scopes.length"
              type="button"
              class="text-[11px] text-primary hover:underline"
              @click="clearDriveScopes('cloudsaver')"
            >
              清空（不限）
            </button>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="opt in DRIVE_SCOPE_OPTIONS"
              :key="'cs-' + opt.key"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition"
              :class="
                form.cloudsaver.drive_scopes.includes(opt.key)
                  ? 'border-primary bg-primary/10 font-medium text-primary'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
              "
              @click="toggleDriveScope('cloudsaver', opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <template #footer>
          <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource('cloudsaver')">
            <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
          </Button>
        </template>
      </SettingCard>

      <!-- Juying (jying.top) -->
      <SettingCard
        title="聚影 (jying.top)"
        description="115 及多网盘影视资源站（填入个人 X-API-Key 即用；也支持开发者 X-App-Id + X-App-Key）"
      >
        <template #actions>
          <div class="flex items-center gap-2">
            <span
              v-if="isCoolingDown('juying')"
              class="rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              :title="healthFor('juying')?.cooldown_reason || healthFor('juying')?.message"
            >
              {{ cooldownLabel('juying') }}
            </span>
            <ToggleSwitch v-model="form.juying.enabled" />
          </div>
        </template>
        <div>
          <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">站点地址</label>
          <Input v-model="form.juying.server" placeholder="https://www.jying.top" />
        </div>
        <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">API Key / X-App-Key（留空不修改）</label>
            <Input
              v-model="form.juying.tokenInput"
              type="password"
              :placeholder="form.juying.tokenConfigured ? '已配置 API Key（留空保持不变）' : '在 jying.top/profile?section=integration 获取 X-API-Key'"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">X-App-Id（可选，开发者聚合模式）</label>
            <Input v-model="form.juying.username" placeholder="个人 API Key 模式留空即可" />
            <p v-if="form.juying.username.trim()" class="mt-1 text-[11px] text-amber-600 dark:text-amber-400">
              已填 X-App-Id：将走开发者模式（X-App-Id + X-App-Key）；如使用个人 X-API-Key 请清空此栏后保存。
            </p>
          </div>
        </div>
        <div class="space-y-1.5 rounded-lg border border-[hsl(var(--border))] px-3 py-2">
          <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="font-medium text-[hsl(var(--foreground))]">仅在以下网盘/能力生效（防无谓消耗频次）</span>
              <span
                v-if="form.juying.drive_scopes.length === 0"
                class="rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-600 dark:text-red-400"
              >
                不限（可能触发风控）
              </span>
              <span
                v-else-if="form.juying.drive_scopes_source === 'default'"
                class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-400"
              >
                默认（115 / 离线磁力）
              </span>
              <span
                v-else
                class="rounded bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium text-primary"
              >
                自定义
              </span>
            </div>
            <div class="flex items-center gap-2">
              <button
                v-if="form.juying.drive_scopes_source === 'explicit'"
                type="button"
                class="text-[11px] text-emerald-600 hover:underline dark:text-emerald-400"
                @click="resetDriveScopesToDefault('juying')"
              >
                恢复默认
              </button>
              <button
                v-if="form.juying.drive_scopes.length"
                type="button"
                class="text-[11px] text-red-600 hover:underline dark:text-red-400"
                @click="clearDriveScopes('juying')"
              >
                清空（不限）
              </button>
            </div>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="opt in DRIVE_SCOPE_OPTIONS"
              :key="'jy-' + opt.key"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition"
              :class="
                form.juying.drive_scopes.includes(opt.key)
                  ? 'border-primary bg-primary/10 font-medium text-primary'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
              "
              @click="toggleDriveScope('juying', opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
          <p
            class="text-[11px]"
            :class="form.juying.drive_scopes.length ? 'text-[hsl(var(--muted-foreground))]' : 'text-red-600 dark:text-red-400'"
          >
            {{
              form.juying.drive_scopes.length
                ? '仅当搜索/追番涉及已勾选网盘（且系统已启用对应账号）时才会请求此站；其他网盘搜索自动跳过。'
                : '警告：当前已清空为「不限（全部网盘）」，夸克/天翼等追番也会请求此站，可能消耗频次或触发风控；建议点右上角「恢复默认」。'
            }}
          </p>
        </div>
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] px-3 py-2 text-xs">
          <div class="space-y-0.5">
            <div class="font-medium text-[hsl(var(--foreground))]">每日自动签到（每天 08:17 自动执行）</div>
            <div v-if="!form.juying.enabled" class="text-[hsl(var(--muted-foreground))]">
              主开关已关闭，每日自动签到已联动停用
            </div>
            <div v-else-if="form.juying.last_checkin_result" class="text-[hsl(var(--muted-foreground))]">
              最近签到：{{ form.juying.last_checkin_result }}
            </div>
          </div>
          <ToggleSwitch v-model="form.juying.checkin_enabled" :disabled="!form.juying.enabled" />
        </div>
        <template #footer>
          <div class="flex flex-wrap items-center gap-2">
            <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource('juying')">
              <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
            </Button>
            <Button
              size="sm"
              variant="outline"
              :disabled="!canRun || checkingInJuying || !form.juying.tokenConfigured"
              @click="handleJuyingCheckin"
            >
              <Loader2 v-if="checkingInJuying" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <CalendarCheck v-else class="mr-1.5 h-3.5 w-3.5" />
              立即签到
            </Button>
          </div>
        </template>
      </SettingCard>

      <!-- RE0 / HDHive (re0.me) -->
      <SettingCard
        title="RE0 / 影巢 (re0.me)"
        description="支持 115 等多个网盘。若无法连接影巢，可尝试启用出站代理。"
      >
        <template #actions>
          <div class="flex items-center gap-2">
            <span
              v-if="isCoolingDown('re0')"
              class="rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              :title="healthFor('re0')?.cooldown_reason || healthFor('re0')?.message"
            >
              {{ cooldownLabel('re0') }}
            </span>
            <ToggleSwitch v-model="form.re0.enabled" />
          </div>
        </template>
        <Re0CredentialFields
          v-model:token="form.re0.tokenInput"
          v-model:next-action="form.re0.username"
          v-model:base-url="form.re0.server"
          :configured="form.re0.tokenConfigured"
        />
        <div class="space-y-1.5 rounded-lg border border-[hsl(var(--border))] px-3 py-2">
          <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="font-medium text-[hsl(var(--foreground))]">仅在以下网盘/能力生效（防掉 Cookie / 限流风险）</span>
              <span
                v-if="form.re0.drive_scopes.length === 0"
                class="rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-600 dark:text-red-400"
              >
                不限（可能触发风控）
              </span>
              <span
                v-else-if="form.re0.drive_scopes_source === 'default'"
                class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-400"
              >
                默认（115 / 离线磁力）
              </span>
              <span
                v-else
                class="rounded bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium text-primary"
              >
                自定义
              </span>
            </div>
            <div class="flex items-center gap-2">
              <button
                v-if="form.re0.drive_scopes_source === 'explicit'"
                type="button"
                class="text-[11px] text-emerald-600 hover:underline dark:text-emerald-400"
                @click="resetDriveScopesToDefault('re0')"
              >
                恢复默认
              </button>
              <button
                v-if="form.re0.drive_scopes.length"
                type="button"
                class="text-[11px] text-red-600 hover:underline dark:text-red-400"
                @click="clearDriveScopes('re0')"
              >
                清空（不限）
              </button>
            </div>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="opt in DRIVE_SCOPE_OPTIONS"
              :key="'re0-' + opt.key"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition"
              :class="
                form.re0.drive_scopes.includes(opt.key)
                  ? 'border-primary bg-primary/10 font-medium text-primary'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
              "
              @click="toggleDriveScope('re0', opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
          <p
            class="text-[11px]"
            :class="form.re0.drive_scopes.length ? 'text-[hsl(var(--muted-foreground))]' : 'text-red-600 dark:text-red-400'"
          >
            {{
              form.re0.drive_scopes.length
                ? '仅当搜索/追番涉及已勾选网盘（且系统已启用对应账号）时才会请求此站；其他网盘搜索自动跳过。'
                : '警告：当前已清空为「不限（全部网盘）」，夸克/天翼等追番也会请求此站，极易触发风控或掉 Cookie；建议点右上角「恢复默认」。'
            }}
          </p>
        </div>
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] px-3 py-2 text-xs">
          <div class="space-y-0.5">
            <div class="font-medium text-[hsl(var(--foreground))]">每日自动签到（每天 08:17 自动执行）</div>
            <div v-if="!form.re0.enabled" class="text-[hsl(var(--muted-foreground))]">
              主开关已关闭，每日自动签到已联动停用
            </div>
            <div v-else-if="form.re0.last_checkin_result" class="text-[hsl(var(--muted-foreground))]">
              最近签到：{{ form.re0.last_checkin_result }}
            </div>
          </div>
          <div class="flex items-center gap-4">
            <label class="flex cursor-pointer items-center gap-1.5 text-[hsl(var(--muted-foreground))]">
              <input v-model="form.re0.checkin_is_gambler" type="checkbox" class="rounded" :disabled="!form.re0.enabled" />
              随机高倍率签到（有风险）
            </label>
            <ToggleSwitch v-model="form.re0.checkin_enabled" :disabled="!form.re0.enabled" />
          </div>
        </div>
        <template #footer>
          <div class="flex flex-wrap items-center gap-2">
            <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource('re0')">
              <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
            </Button>
            <Button
              size="sm"
              variant="outline"
              :disabled="!canRun || checkingInRe0 || !form.re0.tokenConfigured"
              @click="handleRe0Checkin"
            >
              <Loader2 v-if="checkingInRe0" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <CalendarCheck v-else class="mr-1.5 h-3.5 w-3.5" />
              立即签到
            </Button>
          </div>
        </template>
      </SettingCard>

      <!-- Pansou -->
      <SettingCard title="盘搜 (pansou)" description="对接 pansou 搜索服务">
        <template #actions>
          <div class="flex items-center gap-2">
            <span
              v-if="isCoolingDown('pansou')"
              class="rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              :title="healthFor('pansou')?.cooldown_reason || healthFor('pansou')?.message"
            >
              {{ cooldownLabel('pansou') }}
            </span>
            <ToggleSwitch v-model="form.pansou.enabled" />
          </div>
        </template>
        <div>
          <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">服务器地址</label>
          <Input v-model="form.pansou.server" placeholder="http://..." />
        </div>
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">适用网盘范围（留空表示不限）</span>
            <button
              v-if="form.pansou.drive_scopes.length"
              type="button"
              class="text-[11px] text-primary hover:underline"
              @click="clearDriveScopes('pansou')"
            >
              清空（不限）
            </button>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="opt in DRIVE_SCOPE_OPTIONS"
              :key="'ps-' + opt.key"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition"
              :class="
                form.pansou.drive_scopes.includes(opt.key)
                  ? 'border-primary bg-primary/10 font-medium text-primary'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
              "
              @click="toggleDriveScope('pansou', opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <template #footer>
          <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource('pansou')">
            <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
          </Button>
        </template>
      </SettingCard>

      <!-- v2.48.0 / v2.50.0 (UX-08): Telegram 个人账号频道搜索源 -->
      <SettingCard
        title="Telegram 个人号频道搜索"
        description="复用已绑定的 Telegram 个人账号按关键词实时检索群组/频道中的网盘分享与磁力链接，新建追剧与自动搜源通用（自动排除一对一私聊）"
      >
        <template #actions>
          <div class="flex items-center gap-2">
            <span
              v-if="isCoolingDown('tg_user')"
              class="rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              :title="healthFor('tg_user')?.cooldown_reason || healthFor('tg_user')?.message"
            >
              {{ cooldownLabel('tg_user') }}
            </span>
            <ToggleSwitch
              v-model="form.tg_user.enabled"
              :disabled="!form.tg_user.configured && !form.tg_user.enabled"
              :title="!form.tg_user.configured ? '请先绑定 Telegram 个人账号后再启用' : ''"
            />
          </div>
        </template>
        <div
          class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
          :class="form.tg_user.configured ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' : 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300'"
        >
          <span>
            <template v-if="form.tg_user.configured">
              已检测到绑定的 Telegram 个人账号会话（已选 {{ form.tg_user.monitoredChatsCount }} 个监控频道 · {{ form.tg_user.monitorConnected ? '监听在线，自动复用同一连接防踢号' : '按需短连接（单连接防风控）' }}）
            </template>
            <template v-else>
              尚未绑定 Telegram 个人账号，请先完成登录后再开启
            </template>
          </span>
          <button
            type="button"
            class="font-semibold underline underline-offset-2 hover:opacity-80 cursor-pointer"
            @click="router.push('/settings?section=notifications&channel=telegram&tab=monitor#tg-user-monitor')"
          >
            前往 TG 绑定 →
          </button>
        </div>
        <div
          v-if="form.tg_user.configured && form.tg_user.server !== 'all' && form.tg_user.monitoredChatsCount === 0"
          class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
        >
          <span>隐私护栏提醒：当前选择了「仅已选监控频道」，但尚未勾选任何监控频道（为保护私聊隐私不会自动回退全局搜索）。请勾选频道或显式切至「全部已加入群组/频道」。</span>
          <button
            type="button"
            class="shrink-0 font-semibold underline underline-offset-2 hover:opacity-80 cursor-pointer"
            @click="router.push('/settings?section=notifications&channel=telegram&tab=monitor#tg-user-monitor')"
          >
            去勾选频道 →
          </button>
        </div>
        <div>
          <label class="mb-1.5 block text-xs text-[hsl(var(--muted-foreground))]">检索范围</label>
          <div class="inline-flex rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 p-1 text-xs">
            <button
              type="button"
              class="rounded-md px-3 py-1 font-medium transition cursor-pointer"
              :class="form.tg_user.server !== 'all' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
              @click="form.tg_user.server = 'monitored'"
            >
              仅已选监控频道（推荐）
            </button>
            <button
              type="button"
              class="rounded-md px-3 py-1 font-medium transition cursor-pointer"
              :class="form.tg_user.server === 'all' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
              @click="form.tg_user.server = 'all'"
            >
              全部已加入群组/频道（排除私聊）
            </button>
          </div>
        </div>
        <!-- UX-08: 即时测试检索 -->
        <div v-if="form.tg_user.configured" class="space-y-2 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <Input
              v-model="tgTestKeyword"
              placeholder="输入片名关键词测试 TG 频道检索，如：沙丘"
              class="h-8 flex-1 text-xs"
              @keyup.enter="handleTestTgUserSearch"
            />
            <Button
              size="sm"
              variant="outline"
              class="h-8 shrink-0 text-xs"
              :disabled="!canRun || tgTesting || !tgTestKeyword.trim()"
              @click="handleTestTgUserSearch"
            >
              <Loader2 v-if="tgTesting" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              立即测试检索
            </Button>
          </div>
          <div v-if="tgTestResult" class="space-y-1.5 rounded-md bg-[hsl(var(--background)/0.7)] px-2.5 py-2 text-[11px]">
            <div class="flex flex-wrap items-center gap-2 font-medium" :class="tgTestResult.ok ? 'text-emerald-700 dark:text-emerald-300' : 'text-rose-600 dark:text-rose-300'">
              <span>{{ tgTestResult.ok ? `命中 ${tgTestResult.count} 条` : (tgTestResult.error || '测试失败') }}</span>
              <span class="text-[hsl(var(--muted-foreground))]">
                检索频道 {{ tgTestResult.searched_chats }}{{ tgTestResult.truncated_chats ? `（另有 ${tgTestResult.truncated_chats} 个超出上限未扫）` : '' }} · {{ tgTestResult.reused_session ? '复用在线连接' : '按需短连接' }} · {{ tgTestResult.latency_ms }}ms
              </span>
            </div>
            <div v-for="(it, idx) in (tgTestResult.items || []).slice(0, 5)" :key="idx" class="truncate text-[hsl(var(--foreground))]/85">
              <span v-if="it.channel" class="mr-1 rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px]">{{ it.channel }}</span>
              <span>{{ it.taskname || it.shareurl }}</span>
            </div>
          </div>
        </div>
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-xs">
            <span class="text-[hsl(var(--muted-foreground))]">适用网盘范围（留空表示不限）</span>
            <button
              v-if="form.tg_user.drive_scopes.length"
              type="button"
              class="text-[11px] text-primary hover:underline cursor-pointer"
              @click="clearDriveScopes('tg_user')"
            >
              清空（不限）
            </button>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="opt in DRIVE_SCOPE_OPTIONS"
              :key="'tg-' + opt.key"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition cursor-pointer"
              :class="
                form.tg_user.drive_scopes.includes(opt.key)
                  ? 'border-primary bg-primary/10 font-medium text-primary'
                  : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
              "
              @click="toggleDriveScope('tg_user', opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <template #footer>
          <Button size="sm" :disabled="!canWrite || mutation.isPending.value" @click="saveSource('tg_user')">
            <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
          </Button>
        </template>
      </SettingCard>
    </div>
  </div>
</template>
