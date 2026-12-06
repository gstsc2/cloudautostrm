<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Save, Loader2, RefreshCw, Search, CalendarCheck, KeyRound } from 'lucide-vue-next'
import HdhiveAccountSection from '@/components/business/settings/system/HdhiveAccountSection.vue'
import { useToast } from '@/composables/useToast'
import { useResourceSearchSourcesQuery } from '@/hooks/queries/settings'
import { usePatchResourceSearchSourceMutation } from '@/hooks/mutations/settings'
import { checkinJuyingSource, checkinRe0Source, testTgUserSearch, type TgUserSearchTestResult } from '@/api/resourceSearch'
import { fetchResourceSearchHealth, type ResourceSearchHealthItem } from '@/api/opsCenter'
import type { ResourceSearchSourceKey } from '@/types/resourceSearch'

const route = useRoute()
const router = useRouter()
const { toast } = useToast()

const activeSubTab = ref<'sources' | 'hdhive'>(String(route.query.sub || '') === 'hdhive' ? 'hdhive' : 'sources')
watch(
  () => route.query.sub,
  (val) => {
    if (String(val || '') === 'hdhive') activeSubTab.value = 'hdhive'
    else if (String(val || '') === 'sources') activeSubTab.value = 'sources'
  },
)

function selectSubTab(next: 'sources' | 'hdhive') {
  activeSubTab.value = next
  void router.replace({
    path: route.path,
    query: { ...route.query, section: 'resource_search', sub: next === 'hdhive' ? 'hdhive' : undefined },
  })
}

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
  if (probingHealth.value) return
  probingHealth.value = true
  try {
    const res = await fetchResourceSearchHealth(force)
    const nextMap: Record<string, ResourceSearchHealthItem> = {}
    for (const item of res?.items || []) {
      if (item?.key) nextMap[item.key] = item
    }
    sourceHealthMap.value = nextMap
    if (force) {
      toast.success(`已完成搜索源探活（可用 ${res.healthy_count}/${res.enabled_count}）`)
    }
  } catch (err: any) {
    if (force) {
      toast.error(err?.response?.data?.message || '搜索源探活失败')
    }
  } finally {
    probingHealth.value = false
  }
}

onMounted(() => {
  void loadSourceHealth(false)
})

async function handleTestTgUserSearch() {
  const kw = tgTestKeyword.value.trim()
  if (!kw || tgTesting.value) return
  tgTesting.value = true
  tgTestResult.value = null
  try {
    const res = await testTgUserSearch({
      keyword: kw,
      limit: 15,
      scope: form.tg_user.server === 'all' ? 'all' : 'monitored',
    })
    tgTestResult.value = res
    if (res.ok) {
      toast.success(`TG 测试检索完成：命中 ${res.count} 条（${res.latency_ms}ms）`)
    } else {
      toast.error(res.error || 'TG 频道检索测试失败')
    }
  } catch (err: any) {
    toast.error(err?.response?.data?.message || 'TG 频道检索测试失败')
  } finally {
    tgTesting.value = false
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
]

const form = reactive({
  net: { enabled: true, drive_scopes: [] as string[], default_drive_scopes: [] as string[], drive_scopes_source: 'default' as string },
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
})

function toggleDriveScope(sourceKey: 'net' | 'cloudsaver' | 'pansou' | 'juying' | 're0' | 'tg_user', driveKey: string) {
  const list = form[sourceKey].drive_scopes
  const idx = list.indexOf(driveKey)
  if (idx >= 0) list.splice(idx, 1)
  else list.push(driveKey)
  form[sourceKey].drive_scopes_source = 'explicit'
}

function clearDriveScopes(sourceKey: 'net' | 'cloudsaver' | 'pansou' | 'juying' | 're0' | 'tg_user') {
  form[sourceKey].drive_scopes = []
  form[sourceKey].drive_scopes_source = 'explicit'
}

function resetDriveScopesToDefault(sourceKey: 'net' | 'cloudsaver' | 'pansou' | 'juying' | 're0' | 'tg_user') {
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

function syncFormFromSources(d: typeof rsData.value) {
  if (!d?.sources) return
  const net = d.sources.find((s) => s.key === 'net')
  if (net) {
    form.net.enabled = net.enabled
    form.net.drive_scopes = Array.isArray(net.drive_scopes) ? [...net.drive_scopes] : []
    form.net.default_drive_scopes = Array.isArray(net.default_drive_scopes) ? [...net.default_drive_scopes] : []
    form.net.drive_scopes_source = net.drive_scopes_source || 'default'
  }
  const cs = d.sources.find((s) => s.key === 'cloudsaver')
  if (cs) {
    form.cloudsaver.enabled = cs.enabled
    form.cloudsaver.server = cs.server || ''
    form.cloudsaver.username = cs.username || ''
    form.cloudsaver.configured = Boolean(cs.configured)
    form.cloudsaver.tokenConfigured = Boolean(cs.token_configured)
    form.cloudsaver.passwordConfigured = Boolean(cs.password_configured)
    form.cloudsaver.drive_scopes = Array.isArray(cs.drive_scopes) ? [...cs.drive_scopes] : []
    form.cloudsaver.default_drive_scopes = Array.isArray(cs.default_drive_scopes) ? [...cs.default_drive_scopes] : []
    form.cloudsaver.drive_scopes_source = cs.drive_scopes_source || 'default'
  }
  const ps = d.sources.find((s) => s.key === 'pansou')
  if (ps) {
    form.pansou.enabled = ps.enabled
    form.pansou.server = ps.server || ''
    form.pansou.drive_scopes = Array.isArray(ps.drive_scopes) ? [...ps.drive_scopes] : []
    form.pansou.default_drive_scopes = Array.isArray(ps.default_drive_scopes) ? [...ps.default_drive_scopes] : []
    form.pansou.drive_scopes_source = ps.drive_scopes_source || 'default'
  }
  const jy = d.sources.find((s) => s.key === 'juying')
  if (jy) {
    form.juying.enabled = jy.enabled
    form.juying.checkin_enabled = jy.enabled ? (jy.checkin_enabled ?? true) : false
    form.juying.drive_scopes = Array.isArray(jy.drive_scopes) ? [...jy.drive_scopes] : ['115', 'magnet']
    form.juying.default_drive_scopes = Array.isArray(jy.default_drive_scopes) ? [...jy.default_drive_scopes] : ['115', 'magnet']
    form.juying.drive_scopes_source = jy.drive_scopes_source || 'default'
    form.juying.server = jy.server || 'https://www.jying.top'
    form.juying.username = jy.username || ''
    form.juying.configured = Boolean(jy.configured)
    form.juying.tokenConfigured = Boolean(jy.token_configured)
    form.juying.last_checkin_at = jy.last_checkin_at || null
    form.juying.last_checkin_result = jy.last_checkin_result || null
  }
  const r0 = d.sources.find((s) => s.key === 're0')
  if (r0) {
    form.re0.enabled = r0.enabled
    form.re0.checkin_enabled = r0.enabled ? (r0.checkin_enabled ?? true) : false
    form.re0.checkin_is_gambler = Boolean(r0.checkin_is_gambler)
    form.re0.drive_scopes = Array.isArray(r0.drive_scopes) ? [...r0.drive_scopes] : ['115', 'magnet']
    form.re0.default_drive_scopes = Array.isArray(r0.default_drive_scopes) ? [...r0.default_drive_scopes] : ['115', 'magnet']
    form.re0.drive_scopes_source = r0.drive_scopes_source || 'default'
    form.re0.server = r0.server || 'https://re0.me'
    form.re0.username = r0.username || ''
    form.re0.configured = Boolean(r0.configured)
    form.re0.tokenConfigured = Boolean(r0.token_configured)
    form.re0.last_checkin_at = r0.last_checkin_at || null
    form.re0.last_checkin_result = r0.last_checkin_result || null
  }
  const tg = d.sources.find((s) => s.key === 'tg_user')
  if (tg) {
    form.tg_user.enabled = tg.enabled
    form.tg_user.server = tg.server === 'all' ? 'all' : 'monitored'
    form.tg_user.configured = Boolean(tg.configured)
    form.tg_user.monitoredChatsCount = Number(tg.tg_monitored_chats_count || 0)
    form.tg_user.monitorConnected = Boolean(tg.tg_monitor_connected)
    form.tg_user.drive_scopes = Array.isArray(tg.drive_scopes) ? [...tg.drive_scopes] : []
    form.tg_user.default_drive_scopes = Array.isArray(tg.default_drive_scopes) ? [...tg.default_drive_scopes] : []
    form.tg_user.drive_scopes_source = tg.drive_scopes_source || 'default'
  }
}

watch(rsData, (d) => syncFormFromSources(d), { immediate: true })

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const res = await refetch()
    if (res.error) {
      toast.error((res.error as any)?.response?.data?.message || (res.error as any)?.message || '刷新资源搜索配置失败')
      return
    }
    syncFormFromSources(res.data || rsData.value)
    void loadSourceHealth(false)
    toast.success('已刷新资源搜索配置')
  } finally {
    refreshing.value = false
  }
}

// v2.37.12: 聚影 / RE0 主开关关闭时前端立即联动关闭自动签到
watch(() => form.juying.enabled, (on) => {
  if (!on) form.juying.checkin_enabled = false
})
watch(() => form.re0.enabled, (on) => {
  if (!on) form.re0.checkin_enabled = false
})

function saveSource(key: ResourceSearchSourceKey) {
  let payload: any = {}
  if (key === 'net') payload = { enabled: form.net.enabled, drive_scopes: [...form.net.drive_scopes] }
  else if (key === 'pansou') {
    payload = { enabled: form.pansou.enabled, server: form.pansou.server.trim(), drive_scopes: [...form.pansou.drive_scopes] }
  } else if (key === 'tg_user') {
    payload = { enabled: form.tg_user.enabled, server: form.tg_user.server === 'all' ? 'all' : 'monitored', drive_scopes: [...form.tg_user.drive_scopes] }
  } else if (key === 'juying') {
    const tk = form.juying.tokenInput.trim()
    const autoEnable = Boolean(tk && !form.juying.tokenConfigured)
    payload = {
      enabled: autoEnable ? true : form.juying.enabled,
      checkin_enabled: form.juying.checkin_enabled,
      drive_scopes: [...form.juying.drive_scopes],
      server: form.juying.server.trim() || 'https://www.jying.top',
      username: form.juying.username.trim(),
    }
    if (tk) payload.token = tk
  } else if (key === 're0') {
    const tk = form.re0.tokenInput.trim()
    const autoEnable = Boolean(tk && !form.re0.tokenConfigured)
    payload = {
      enabled: autoEnable ? true : form.re0.enabled,
      checkin_enabled: form.re0.checkin_enabled,
      checkin_is_gambler: form.re0.checkin_is_gambler,
      drive_scopes: [...form.re0.drive_scopes],
      server: form.re0.server.trim() || 'https://re0.me',
      username: form.re0.username.trim(),
    }
    if (tk) payload.token = tk
  } else {
    payload = {
      enabled: form.cloudsaver.enabled,
      server: form.cloudsaver.server.trim(),
      username: form.cloudsaver.username.trim(),
      drive_scopes: [...form.cloudsaver.drive_scopes],
    }
    const pw = form.cloudsaver.passwordInput.trim()
    if (pw) payload.password = pw
  }
  mutation.mutate({ key, payload }, {
    onSuccess: (data) => {
      if (data) syncFormFromSources(data)
      form.cloudsaver.passwordInput = ''
      form.juying.tokenInput = ''
      form.re0.tokenInput = ''
      toast.success('已保存')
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
        <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">🔎 资源搜索与 HDHive</h2>
        <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">统一管理盘搜源、聚影 / RE0 搜索站点与 HDHive 多账号签到</p>
      </div>
      <div class="flex items-center gap-2">
        <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
            :class="activeSubTab === 'sources' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="selectSubTab('sources')"
          >
            <Search class="h-3 w-3" />
            搜索源配置
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
            :class="activeSubTab === 'hdhive' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="selectSubTab('hdhive')"
          >
            <KeyRound class="h-3 w-3" />
            HDHive 账号
          </button>
        </div>
        <Button
          v-if="activeSubTab === 'sources'"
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
          v-if="activeSubTab === 'sources'"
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

    <HdhiveAccountSection v-if="activeSubTab === 'hdhive'" />

    <div v-else-if="isLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
      <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
    </div>

    <div v-else class="grid grid-cols-1 items-start gap-5 xl:grid-cols-2">
      <!-- Net -->
      <SettingCard title="网络搜索 (net)" description="内置聚合网络资源搜索" :icon="Search">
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
          <Button size="sm" :disabled="mutation.isPending.value" @click="saveSource('net')">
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
          <Button size="sm" :disabled="mutation.isPending.value" @click="saveSource('cloudsaver')">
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
            <Button size="sm" :disabled="mutation.isPending.value" @click="saveSource('juying')">
              <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
            </Button>
            <Button
              size="sm"
              variant="outline"
              :disabled="checkingInJuying || !form.juying.tokenConfigured"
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
        description="115 及多网盘影视资源站（支持浏览器 Cookie 或兼容 OpenAPI Key；因站点限制大陆 IP 与 Cloudflare，建议启用出站代理）"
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
        <div>
          <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">站点地址</label>
          <Input v-model="form.re0.server" placeholder="https://re0.me" />
        </div>
        <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">浏览器 Cookie 或 OpenAPI Key（留空不修改）</label>
            <Input
              v-model="form.re0.tokenInput"
              type="password"
              :placeholder="form.re0.tokenConfigured ? '已配置凭据（留空保持不变）' : '粘贴登录后的 Cookie（含 cf_clearance）或 API Key'"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">Next-Action ID（Cookie 网页签到必填，OpenAPI 留空）</label>
            <Input v-model="form.re0.username" placeholder="F12 点一次「每日签到」复制请求头 next-action" />
          </div>
        </div>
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
              赌狗签到
            </label>
            <ToggleSwitch v-model="form.re0.checkin_enabled" :disabled="!form.re0.enabled" />
          </div>
        </div>
        <template #footer>
          <div class="flex flex-wrap items-center gap-2">
            <Button size="sm" :disabled="mutation.isPending.value" @click="saveSource('re0')">
              <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
            </Button>
            <Button
              size="sm"
              variant="outline"
              :disabled="checkingInRe0 || !form.re0.tokenConfigured"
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
          <Button size="sm" :disabled="mutation.isPending.value" @click="saveSource('pansou')">
            <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
          </Button>
        </template>
      </SettingCard>

      <!-- v2.48.0 / v2.50.0 (UX-08): Telegram 个人账号频道搜索源 -->
      <SettingCard
        title="Telegram 频道（已绑定个人号 · tg_user）"
        description="复用已绑定的 TG 个人账号（MTProto）按关键词实时检索群组/频道中的网盘分享与磁力链接，新建追剧与自动搜源通用（自动排除 1对1 私聊）"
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
              已检测到绑定的 Telegram 个人账号会话（已选 {{ form.tg_user.monitoredChatsCount }} 个监控频道 · {{ form.tg_user.monitorConnected ? '监听在线，自动复用同一连接防踢号' : '按需单飞短连接' }}）
            </template>
            <template v-else>
              尚未绑定 Telegram 个人账号，请先完成登录后再开启
            </template>
          </span>
          <button
            type="button"
            class="font-semibold underline underline-offset-2 hover:opacity-80 cursor-pointer"
            @click="router.push('/settings?section=notifications&channel=telegram#tg-user-monitor')"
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
            @click="router.push('/settings?section=notifications&channel=telegram#tg-user-monitor')"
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
              :disabled="tgTesting || !tgTestKeyword.trim()"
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
                检索频道 {{ tgTestResult.searched_chats }}{{ tgTestResult.truncated_chats ? `（另有 ${tgTestResult.truncated_chats} 个超出上限未扫）` : '' }} · {{ tgTestResult.reused_session ? '复用在线连接' : '单飞短连' }} · {{ tgTestResult.latency_ms }}ms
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
          <Button size="sm" :disabled="mutation.isPending.value" @click="saveSource('tg_user')">
            <Save class="mr-1.5 h-3.5 w-3.5" /> 保存
          </Button>
        </template>
      </SettingCard>
    </div>
  </div>
</template>
