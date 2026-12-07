<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { BellRing, Loader2, Send } from 'lucide-vue-next'
import {
  fetchPushSubscriptions,
  fetchVapidPublicKey,
  sendTestWebPush,
  subscribeWebPush,
  unsubscribeWebPush,
} from '@/api/v218Ops'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { NOTIFY_WRITE } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

const { toast } = useToast()
const auth = useAuthStore()
const canWriteNotify = computed(() => hasPermission(NOTIFY_WRITE, auth.permissions))
const supported = ref(false)
const subscribed = ref(false)
const enabledCount = ref(0)
const busy = ref(false)
const testing = ref(false)

function urlBase64ToUint8Array(base64String: string): Uint8Array {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4)
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/')
  const rawData = window.atob(base64)
  const outputArray = new Uint8Array(rawData.length)
  for (let i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i)
  }
  return outputArray
}

async function refreshState() {
  supported.value =
    typeof window !== 'undefined' &&
    'serviceWorker' in navigator &&
    'PushManager' in window &&
    'Notification' in window
  try {
    const subs = await fetchPushSubscriptions()
    enabledCount.value = subs.enabled_count
  } catch {
    // ignore
  }
  if (!supported.value) return
  try {
    const reg = await navigator.serviceWorker.ready
    const sub = await reg.pushManager.getSubscription()
    subscribed.value = Boolean(sub)
  } catch {
    subscribed.value = false
  }
}

async function handleToggle() {
  if (!canWriteNotify.value) return
  if (!supported.value) {
    toast.error('当前浏览器或非 HTTPS 环境不支持 Web Push')
    return
  }
  busy.value = true
  try {
    const reg = await navigator.serviceWorker.ready
    if (subscribed.value) {
      const existing = await reg.pushManager.getSubscription()
      if (existing) {
        await unsubscribeWebPush(existing.endpoint)
        await existing.unsubscribe()
      }
      subscribed.value = false
      toast.success('已关闭当前浏览器的 Web Push 推送')
      await refreshState()
      return
    }
    const permission = await Notification.requestPermission()
    if (permission !== 'granted') {
      toast.error('未获得浏览器通知权限，请在地址栏允许通知后重试')
      return
    }
    const { public_key } = await fetchVapidPublicKey()
    const sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(public_key) as BufferSource,
    })
    const json = sub.toJSON()
    if (!json.endpoint || !json.keys?.p256dh || !json.keys?.auth) {
      throw new Error('浏览器返回的订阅凭据不完整')
    }
    await subscribeWebPush({
      endpoint: json.endpoint,
      keys: { p256dh: json.keys.p256dh, auth: json.keys.auth },
      ua: navigator.userAgent,
    })
    subscribed.value = true
    toast.success('浏览器推送已开启，可点击「测试推送」验证')
    await refreshState()
  } catch (err: any) {
    toast.error('切换浏览器推送失败', { description: err?.message || String(err) })
  } finally {
    busy.value = false
  }
}

async function handleTest() {
  if (!canWriteNotify.value) return
  testing.value = true
  try {
    const res = await sendTestWebPush()
    if (res.sent > 0) {
      toast.success(`已发送测试推送（成功 ${res.sent}/${res.total}）`)
    } else if (res.total === 0) {
      toast.error(res.message || '当前没有已订阅的浏览器（Web Push）：请在支持通知的浏览器打开本站并点『开启通知』')
    } else {
      toast.error(`推送发送失败（失败 ${res.failed}，过期自动禁用 ${res.disabled}）`)
    }
    await refreshState()
  } catch {
    toast.error('发送测试推送失败')
  } finally {
    testing.value = false
  }
}

onMounted(() => void refreshState())
</script>

<template>
  <SettingCard
    title="浏览器桌面推送通知"
    description="基于 PWA Service Worker + VAPID 协议，无需第三方 IM 即可在桌面/移动端浏览器接收系统通知，自动遵循夜间静默与聚合策略"
    :icon="BellRing"
  >
    <div class="flex flex-wrap items-center justify-between gap-3 text-xs">
      <div class="space-y-1">
        <div class="font-medium text-foreground">
          当前浏览器状态：
          <span :class="subscribed ? 'text-emerald-500' : 'text-muted-foreground'">
            {{ !supported ? '当前环境不支持（需 HTTPS / localhost + 现代浏览器）' : subscribed ? '已订阅开启' : '未开启' }}
          </span>
        </div>
        <div class="text-[11px] text-muted-foreground">
          服务端当前活跃订阅设备数：{{ enabledCount }}
        </div>
      </div>

      <div class="flex items-center gap-2">
        <Button size="sm" :disabled="!canWriteNotify || !supported || busy" @click="handleToggle">
          <Loader2 v-if="busy" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          {{ subscribed ? '关闭浏览器推送' : '开启浏览器推送' }}
        </Button>
        <Button size="sm" variant="outline" :disabled="!canWriteNotify || testing || enabledCount === 0" @click="handleTest">
          <Send class="mr-1.5 h-3.5 w-3.5" />
          测试推送
        </Button>
      </div>
    </div>
  </SettingCard>
</template>
