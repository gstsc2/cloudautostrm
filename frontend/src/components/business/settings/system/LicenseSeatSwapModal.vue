<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CheckCircle2, Monitor, MonitorSmartphone } from 'lucide-vue-next'
import {
  fetchLicenseDevices, swapLicenseDevice,
  type LicenseAndRulesStatus, type LicenseBoundDevice, type LicenseDevices,
} from '@/api/license'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { formatLicenseKey, licenseTime, validLicenseKey } from './licensePresentation'

const props = defineProps<{
  open: boolean
  licenseKey: string
  serverUrl?: string
  deviceId?: string
  deviceLabel?: string
  localBound?: boolean
  conflictCount: number
  activating: boolean
}>()
const emit = defineEmits<{
  'update:open': [open: boolean]
  'update:licenseKey': [key: string]
  released: []
  swapped: [status: LicenseAndRulesStatus]
  activate: []
}>()

const seats = ref<LicenseDevices | null>(null)
const selected = ref<LicenseBoundDevice | null>(null)
const pendingSwapTx = ref<{ targetDeviceId: string; txId: string } | null>(null)
const loading = ref(false)
const releasing = ref(false)
const released = ref(false)
const error = ref('')
const busy = computed(() => releasing.value || props.activating)
const hasLocalSeat = computed(() => (props.localBound ?? true) && Boolean(seats.value?.devices.some(isCurrent)))
let controller: AbortController | undefined
let reqSeq = 0

function generateSwapTxId(): string {
  const randomUuid = typeof globalThis.crypto?.randomUUID === 'function' ? globalThis.crypto.randomUUID() : ''
  if (randomUuid) return `swap-${randomUuid}`
  return `swap-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`
}

function getOrCreateSwapTxId(targetDeviceId: string): string {
  if (pendingSwapTx.value?.targetDeviceId === targetDeviceId) {
    return pendingSwapTx.value.txId
  }
  const txId = generateSwapTxId()
  pendingSwapTx.value = { targetDeviceId, txId }
  return txId
}

function isCurrent(device: LicenseBoundDevice) {
  return device.is_current || device.device_id === props.deviceId
}

function maskedId(device: LicenseBoundDevice) {
  const id = device.device_id
  if (device.device_id_masked && device.device_id_masked !== id) return device.device_id_masked
  return id.length > 10 ? `${id.slice(0, 4)}…${id.slice(-4)}` : '••••' + (id.length > 4 ? id.slice(-3) : '')
}

function cancelRead() {
  reqSeq++
  controller?.abort()
  controller = undefined
  loading.value = false
}

async function loadDevices() {
  if (!validLicenseKey(props.licenseKey)) {
    error.value = '请填写完整的 20 位授权码。'
    return
  }
  cancelRead()
  const seq = reqSeq
  controller = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const data = await fetchLicenseDevices({
      license_key: props.licenseKey, server_url: props.serverUrl,
    }, controller.signal)
    if (seq === reqSeq) seats.value = data
  } catch {
    if (seq === reqSeq) error.value = '暂时无法读取已绑设备，请核对授权码和网络连接后重试。'
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

watch([() => props.open, () => props.conflictCount], ([open]) => {
  cancelRead()
  seats.value = null
  selected.value = null
  pendingSwapTx.value = null
  released.value = false
  error.value = ''
  if (open && validLicenseKey(props.licenseKey)) void loadDevices()
}, { immediate: true })
onBeforeUnmount(cancelRead)

function isSwapConflict(err: unknown): boolean {
  const response = (err as { response?: { status?: number; data?: { code?: string; detail?: { code?: string } | string } } })?.response
  if (response?.status !== 409) return false
  const detail = typeof response.data?.detail === 'string' ? response.data.detail : response.data?.detail?.code
  return [response.data?.code, detail].some(v => typeof v === 'string' && v.includes('SWAP_CONFLICT'))
}

async function releaseSelected() {
  const target = selected.value
  const list = seats.value
  if (!list || !target?.device_id || isCurrent(target) || busy.value || list.remaining_swaps_24h === 0) return
  const seq = reqSeq
  const swapTxId = getOrCreateSwapTxId(target.device_id)
  selected.value = null
  releasing.value = true
  error.value = ''
  try {
    const result = await swapLicenseDevice({
      license_key: props.licenseKey,
      server_url: props.serverUrl,
      target_device_id: target.device_id,
      swap_tx_id: swapTxId,
      device_label: props.deviceLabel?.trim() || undefined,
    })
    if (seq !== reqSeq) return
    pendingSwapTx.value = null
    seats.value = {
      ...list,
      devices: list.devices.filter(device => device.device_id !== target.device_id),
      seats_used: result.seats_used,
      remaining_swaps_24h: result.remaining_swaps_24h ?? list.remaining_swaps_24h,
    }
    released.value = true
    emit('swapped', result)
    emit('released')
  } catch (err) {
    if (seq !== reqSeq) return
    if (isSwapConflict(err)) {
      pendingSwapTx.value = null
      error.value = '该设备席位已被其他操作变更，请重新查看已绑设备。'
    } else {
      // 保留同一 swap_tx_id：网络中断或丢回执后重试同一设备不会重复扣减换机次数。
      error.value = '暂时无法确认换机结果，请重试当前设备（系统会自动复用同一次换机凭据，不会重复扣次）或刷新已绑设备。'
    }
  } finally {
    releasing.value = false
  }
}
</script>

<template>
  <BaseModal
    :open="open"
    :icon="MonitorSmartphone"
    title="管理已绑设备 / 换机"
    z-class="z-[80]"
    content-class="self-center"
    :close-on-esc="!selected && !busy"
    :close-on-backdrop="!selected && !busy"
    :show-close="!busy"
    @close="emit('update:open', false)"
  >
    <div class="space-y-3 text-sm text-[hsl(var(--foreground))]">
      <p v-if="loading" role="status">正在读取已绑设备…</p>
      <label v-else-if="!seats" class="block space-y-2">
        <span>输入 20 位授权码，查看这份授权绑定的设备。</span>
        <Input
          :model-value="licenseKey"
          autocomplete="off"
          spellcheck="false"
          placeholder="CAS-PRO-XXXXX-XXXXX-XXXXX-XXXXX"
          class="font-mono text-xs"
          @update:model-value="emit('update:licenseKey', formatLicenseKey($event))"
          @keydown.enter.prevent="loadDevices"
        />
      </label>
      <template v-else>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-medium">已绑定 {{ seats.seats_used }} / {{ seats.max_seats }} 台</span>
          <span v-if="seats.remaining_swaps_24h != null" class="text-xs">今日还可换机 {{ seats.remaining_swaps_24h }} 次</span>
        </div>
        <p v-if="released" role="status" class="flex items-center gap-2 text-xs">
          <CheckCircle2 class="size-4 text-[#94671f] dark:text-[#E5B869]" />
          已完成换机并激活本机。旧设备的媒体库与设置会保留。
        </p>
        <p v-else-if="conflictCount && seats.seats_used >= seats.max_seats" class="text-xs">
          席位已满。请选择要替换的旧设备，确认后将一步完成旧机解绑并激活本机。
        </p>
        <p v-if="!seats.devices.length" class="text-xs">这份授权还没有绑定设备。</p>
        <article
          v-for="device in seats.devices.slice(0, Math.max(1, seats.max_seats || 1))"
          :key="device.device_id"
          class="space-y-2.5 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.65)] p-3.5"
        >
          <div class="flex flex-wrap items-center gap-2">
            <Monitor class="size-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
            <span class="min-w-0 flex-1 break-all font-medium">{{ device.device_label || '未命名设备' }}</span>
            <span v-if="isCurrent(device) && (localBound ?? true)" class="rounded-full bg-[#E5B869]/15 px-2 py-1 text-xs text-[#795018] dark:text-[#E5B869]">本机</span>
            <Button
              v-else
              size="sm"
              variant="outline"
              :aria-label="`替换 ${device.device_label || '未命名设备'}（${maskedId(device)}）并激活本机`"
              :disabled="busy || !device.device_id || seats.remaining_swaps_24h === 0"
              @click="selected = device"
            >
              {{ releasing ? '换机中…' : '替换并激活本机' }}
            </Button>
          </div>
          <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-[hsl(var(--muted-foreground))]">
            <span class="font-mono">{{ maskedId(device) }}</span>
            <span>绑定于 {{ licenseTime(device.bound_at) }}</span>
            <span>最近心跳 {{ licenseTime(device.last_heartbeat_at) }}</span>
          </div>
        </article>
        <p v-if="hasLocalSeat" class="text-xs text-[hsl(var(--muted-foreground))]">如需释放本机席位，请回到授权页选择「解绑本机」。</p>
      </template>
      <p v-if="error" role="alert" class="text-xs text-[hsl(var(--destructive))]">{{ error }}</p>
    </div>
    <template #footer>
      <Button variant="outline" size="sm" :disabled="busy" @click="emit('update:open', false)">关闭</Button>
      <Button v-if="!loading && (!seats || error)" size="sm" :disabled="busy" @click="loadDevices">查看已绑设备</Button>
      <Button v-else-if="seats && !hasLocalSeat && seats.seats_used < seats.max_seats" size="sm" :disabled="busy" @click="emit('activate')">
        {{ activating ? '激活中…' : '继续激活本机' }}
      </Button>
    </template>
  </BaseModal>

  <AlertDialog :open="!!selected" @update:open="!$event && (selected = null)">
    <AlertDialogContent v-if="selected" class="z-[95]">
      <AlertDialogHeader>
        <AlertDialogTitle>确认替换旧设备并激活本机？</AlertDialogTitle>
        <AlertDialogDescription class="break-words">
          将一步解绑「{{ selected.device_label || '未命名设备' }}」（{{ maskedId(selected) }}）并立即激活本机。旧设备在下次联网续租时回落基础版，单号播放和媒体库不受影响。
          <span v-if="seats?.remaining_swaps_24h != null">今日还可换机 {{ seats.remaining_swaps_24h }} 次，本次将使用 1 次。</span>
          <span v-else>每份授权在 24 小时内最多可换机 3 次。</span>
        </AlertDialogDescription>
      </AlertDialogHeader>
      <AlertDialogFooter>
        <AlertDialogCancel>取消</AlertDialogCancel>
        <Button type="button" :disabled="busy" @click="releaseSelected">确认换机并激活</Button>
      </AlertDialogFooter>
    </AlertDialogContent>
  </AlertDialog>
</template>
