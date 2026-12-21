<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, ref, watch, onBeforeUnmount } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { X, RefreshCw, QrCode, ShieldCheck, Smartphone } from 'lucide-vue-next'
import {
  fetchDriveAccountAuthSession,
  pollDriveAccountQrcodeAuth,
  sendDriveAccountSms,
  startDriveAccountAuth,
  startDriveAccountQrcodeAuth,
  startDriveAccountSmsAuth,
  submitDriveAccountCaptcha,
  submitDriveAccountSms,
} from '@/api/extensions'
import { useToast } from '@/composables/useToast'
import {
  CLOUD115_CLIENT_OPTIONS,
  isVerificationRequiredStatus,
  supportsQrcodeAuth,
  supportsQrcodeClientType,
  supportsSmsLoginAuth,
  supportsTvQrcodeAuth,
  qrcodeGuideText,
  parseAuthChallenge,
  extractErrorMessage,
  normalizeDriveType,
} from '@/lib/driveAuth'
import { resolveQrcodeImageSrc } from '@/lib/qrcodeSvg'
import type { DriveAccountAuthChallenge, DriveAccountAuthMethod } from '@/types/extensions'

interface Props {
  open: boolean
  accountId: number
  accountName?: string
  driveType?: string
  /** 由 409 挑战触发时传入 */
  initialChallenge?: DriveAccountAuthChallenge | null
  /** 直接发起（TV）扫码 */
  startQrcode?: boolean
  /** 直接发起手机号短信验证码登录 */
  startSms?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  accountName: '',
  driveType: '',
  initialChallenge: null,
  startQrcode: false,
  startSms: false,
})

const emit = defineEmits<{
  close: []
  success: []
}>()

const { toast } = useToast()

const loading = ref(false)
const method = ref<DriveAccountAuthMethod>('captcha')
const sessionId = ref('')
const payload = ref<Record<string, any>>({})

const captchaCode = ref('')
const smsPhone = ref('')
const smsSessionPhone = ref('')
const smsCode = ref('')
const smsSending = ref(false)
const smsCooldown = ref(0)
const captchaSubmitting = ref(false)
const smsSubmitting = ref(false)
const qrcodePolling = ref(false)
const clientType = ref('web')
const remainingSeconds = ref<number | null>(null)
const pollRetryDelay = ref(0)

let pollTimer: number | null = null
let pollGeneration = 0
let countdownTimer: number | null = null
let smsCooldownTimer: number | null = null

const countdownText = computed(() => {
  if (remainingSeconds.value === null) return ''
  const secs = Math.max(0, remainingSeconds.value)
  const mins = Math.floor(secs / 60)
  const rem = secs % 60
  return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`
})

const driveType = computed(() =>
  normalizeDriveType(props.driveType || payload.value.drive_type || ''),
)
const canStartQrcode = computed(() => supportsQrcodeAuth(driveType.value))
const isQrcodeExpired = computed(() =>
  !sessionId.value ||
  (remainingSeconds.value !== null && remainingSeconds.value <= 0) ||
  ['EXPIRED', 'CANCELED'].includes(String(payload.value.status || '').toUpperCase()) ||
  /已过期|已失效|(?:二维码|会话|扫码登录)(?:已)?(?:过期|失效|无效|不存在)|无效的?会话|invalid session|session (?:is )?(?:expired|invalid)/i.test(payload.value.message || ''),
)
const canStartSms = computed(() => supportsSmsLoginAuth(driveType.value))
const isSmsPhoneEditable = computed(() => Boolean(payload.value.editable_phone))
const smsBannerText = computed(() => {
  if (String(payload.value.hint || '').trim()) return String(payload.value.hint)
  if (String(payload.value.stage || '').toLowerCase() === 'open_token') {
    return '获取天翼 302 令牌需要短信二次校验，验证码将发送至账号绑定的安全手机号（不会影响现有扫码 Cookie）。'
  }
  return '该账号登录需要短信验证，请点击发送验证码后填写收到的短信验证码。'
})

function stopSmsCooldown() {
  if (smsCooldownTimer !== null) {
    window.clearInterval(smsCooldownTimer)
    smsCooldownTimer = null
  }
}

function startSmsCooldown(seconds = 60) {
  stopSmsCooldown()
  smsCooldown.value = Math.max(1, Math.floor(seconds || 60))
  smsCooldownTimer = window.setInterval(() => {
    if (smsCooldown.value <= 1) {
      smsCooldown.value = 0
      stopSmsCooldown()
    } else {
      smsCooldown.value -= 1
    }
  }, 1000)
}
const isTvQrcodeDrive = computed(() => supportsTvQrcodeAuth(driveType.value))
const showClientTypeSelect = computed(() => supportsQrcodeClientType(driveType.value))
const qrcodeButtonText = computed(() => (isTvQrcodeDrive.value ? 'TV 扫码登录' : '扫码登录'))
const qrcodeAlertTitle = computed(() => qrcodeGuideText(driveType.value))
const qrcodeSuccessMessage = computed(() =>
  driveType.value === 'quark'
    ? '已获取夸克网页 Cookie，可直接开始整理与 302/STRM'
    : driveType.value === 'uc'
      ? '已获取 UC 网页 Cookie，可直接开始整理与 302/STRM'
      : isTvQrcodeDrive.value
        ? 'TV 凭据已保存（整理/302 仍需补充网页 Cookie）'
        : '扫码成功，账号已登录',
)
const qrcodeImageSrc = computed(() =>
  resolveQrcodeImageSrc(String(payload.value.qrcode_image || payload.value.qrcode_url || '').trim()),
)

function stopCountdown() {
  remainingSeconds.value = null
  if (countdownTimer) {
    window.clearInterval(countdownTimer)
    countdownTimer = null
  }
}

function startCountdownFromPayload(p: Record<string, any>) {
  const nowSec = Math.floor(Date.now() / 1000)
  let secs: number | null = null
  if (typeof p.expires_at === 'number' && p.expires_at > nowSec) {
    secs = p.expires_at - nowSec
  } else if (typeof p.expires_in === 'number' && p.expires_in > 0) {
    secs = Math.floor(p.expires_in)
  } else {
    secs = 300
  }
  remainingSeconds.value = secs
  countdownTimer = window.setInterval(() => {
    if (remainingSeconds.value === null) return
    if (remainingSeconds.value <= 1) {
      stopCountdown()
      remainingSeconds.value = 0
      stopPoll()
      payload.value = {
        ...payload.value,
        status: 'EXPIRED',
        message: '二维码已过期，请点击刷新二维码重试',
      }
      return
    }
    remainingSeconds.value -= 1
  }, 1000)
}

function clearPollTimer() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer)
    pollTimer = null
  }
}

function stopPoll() {
  pollGeneration += 1
  qrcodePolling.value = false
  clearPollTimer()
  pollRetryDelay.value = 0
}

function scheduleNextPoll(delayMs: number, gen: number) {
  clearPollTimer()
  if (gen !== pollGeneration || isQrcodeExpired.value) {
    return
  }
  pollTimer = window.setTimeout(() => {
    pollTimer = null
    void pollQrcodeOnce(gen)
  }, delayMs)
}

function startAutoPoll() {
  stopPoll()
  stopCountdown()
  if (isQrcodeExpired.value || isVerificationRequiredStatus(payload.value.status)) return false
  startCountdownFromPayload(payload.value)
  // D-32: 串行轮询（上一次返回后再排下一次，同源并发恒为 1）
  scheduleNextPoll(2000, pollGeneration)
  return true
}

async function triggerManualPoll() {
  if (isQrcodeExpired.value) {
    if (!canStartQrcode.value) return startFlow()
    if (await startQrcodeFlow()) toast.success('已获取新二维码，请使用 App 扫码')
    return
  }
  clearPollTimer()
  await pollQrcodeOnce(pollGeneration)
}

function resetState() {
  stopPoll()
  stopCountdown()
  method.value = 'captcha'
  sessionId.value = ''
  payload.value = {}
  captchaCode.value = ''
  smsPhone.value = ''
  smsSessionPhone.value = ''
  smsCode.value = ''
  smsCooldown.value = 0
  stopSmsCooldown()
  loading.value = false
}

function handleClose() {
  stopPoll()
  stopCountdown()
  stopSmsCooldown()
  emit('close')
}

function handleSuccess() {
  stopPoll()
  stopCountdown()
  stopSmsCooldown()
  emit('success')
}

async function startFlow() {
  stopPoll()
  stopCountdown()
  loading.value = true
  try {
    sessionId.value = ''
    payload.value = {}
    try {
      const result = await startDriveAccountAuth(props.accountId)
      if (String(result?.runtime_status || '').trim().toLowerCase() === 'active') {
        toast.success('账号已登录，无需二次认证')
        handleSuccess()
        return
      }
      payload.value = {
        ...payload.value,
        drive_type: driveType.value || String(result?.drive_type || ''),
        status: String(result?.runtime_status || ''),
        message: String(result?.last_error || '当前账号未完成登录'),
      }
      if (canStartQrcode.value) {
        method.value = 'qrcode'
        toast.info('当前账号可继续使用扫码登录')
        return
      }
      throw new Error(String(result?.last_error || '当前账号未完成登录'))
    } catch (e) {
      const challenge = parseAuthChallenge(e)
      if (!challenge) {
        toast.error(extractErrorMessage(e, '发起认证失败'))
        return
      }
      applyChallenge(challenge)
    }
  } finally {
    loading.value = false
  }
}

async function startQrcodeFlow() {
  stopPoll()
  stopCountdown()
  if (method.value === 'qrcode') sessionId.value = ''
  const gen = pollGeneration
  loading.value = true
  try {
    const resp = await startDriveAccountQrcodeAuth(
      props.accountId,
      showClientTypeSelect.value ? { client_type: clientType.value } : undefined,
    )
    if (gen !== pollGeneration) return false
    method.value = 'qrcode'
    sessionId.value = String(resp.session_id || '')
    payload.value = { ...(resp.payload || {}), drive_type: String(resp.drive_type || driveType.value || '') }
  } catch (e) {
    if (gen === pollGeneration) toast.error(extractErrorMessage(e, '发起扫码失败'))
    return false
  } finally {
    if (gen === pollGeneration) loading.value = false
  }
  return startAutoPoll()
}

async function startSmsFlow() {
  stopPoll()
  stopCountdown()
  loading.value = true
  try {
    const resp = await startDriveAccountSmsAuth(
      props.accountId,
      smsPhone.value.trim() ? { phone: smsPhone.value.trim() } : undefined,
    )
    method.value = 'sms'
    sessionId.value = String(resp.session_id || '')
    payload.value = { ...(resp.payload || {}), drive_type: String(resp.drive_type || driveType.value || '') }
    smsPhone.value = String(payload.value.raw_phone || smsPhone.value || '')
    smsSessionPhone.value = smsPhone.value.trim()
    smsCode.value = ''
  } catch (e) {
    toast.error(extractErrorMessage(e, '发起短信登录失败'))
  } finally {
    loading.value = false
  }
}

function applyChallenge(challenge: DriveAccountAuthChallenge) {
  method.value = challenge.method
  sessionId.value = challenge.session_id
  payload.value = { ...(challenge.payload || {}), drive_type: challenge.drive_type }
  captchaCode.value = ''
  smsCode.value = ''
  if (payload.value.raw_phone) smsPhone.value = String(payload.value.raw_phone)
  if (method.value === 'sms') smsSessionPhone.value = smsPhone.value.trim()
  if (method.value === 'sms' && payload.value.sms_sent) {
    startSmsCooldown(Number(payload.value.cooldown_seconds || 60))
  }
  if (method.value === 'qrcode') startAutoPoll()
}

async function submitCaptcha() {
  if (!sessionId.value) return
  captchaSubmitting.value = true
  try {
    await submitDriveAccountCaptcha(sessionId.value, captchaCode.value.trim())
    toast.success('验证码已验证，账号已登录')
    handleSuccess()
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      applyChallenge(challenge)
      if (challenge.method === 'sms' && challenge.payload?.sms_sent) {
        toast.success('图形验证码通过，短信验证码已发送')
      }
      return
    }
    toast.error(extractErrorMessage(e, '验证码校验失败'))
  } finally {
    captchaSubmitting.value = false
  }
}

async function handleSendSms() {
  if (smsCooldown.value > 0) return
  const phone = smsPhone.value.trim()
  if (isSmsPhoneEditable.value && !phone) {
    toast.error('请先输入绑定手机号')
    return
  }
  smsSending.value = true
  try {
    const needNewSession = !sessionId.value || (isSmsPhoneEditable.value && phone !== smsSessionPhone.value)
    if (needNewSession) {
      const startRes = await startDriveAccountSmsAuth(
        props.accountId,
        isSmsPhoneEditable.value ? { phone } : undefined,
      )
      method.value = 'sms'
      sessionId.value = String(startRes.session_id || '')
      payload.value = { ...(startRes.payload || {}), drive_type: String(startRes.drive_type || driveType.value || '') }
      smsSessionPhone.value = phone
      smsCode.value = ''
    }
    if (!sessionId.value) {
      toast.error('未能建立短信会话，请稍后重试')
      return
    }
    const res = await sendDriveAccountSms(
      sessionId.value,
      isSmsPhoneEditable.value ? { phone } : undefined,
    )
    if (res?.mobile) {
      payload.value = { ...payload.value, mobile: res.mobile }
    }
    startSmsCooldown(Number(res?.cooldown_seconds || payload.value.cooldown_seconds || 60))
    toast.success(String(res?.message || '短信验证码已发送，请查收'))
  } catch (e: any) {
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      applyChallenge(challenge)
      toast.info('请先输入图形验证码，校验后将自动发送短信')
      return
    }
    const status = Number(e?.response?.status || 0)
    if (status === 410 || status === 404) {
      sessionId.value = ''
      smsSessionPhone.value = ''
      smsCooldown.value = 0
      stopSmsCooldown()
      toast.error('短信会话已过期，请再次点击「获取验证码」')
      return
    }
    toast.error(extractErrorMessage(e, '发送短信失败'))
  } finally {
    smsSending.value = false
  }
}

async function submitSms() {
  if (!sessionId.value) {
    toast.error('请先点击「获取验证码」')
    return
  }
  smsSubmitting.value = true
  try {
    await submitDriveAccountSms(sessionId.value, smsCode.value.trim())
    toast.success('短信已验证，账号已登录')
    handleSuccess()
  } catch (e: any) {
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      applyChallenge(challenge)
      return
    }
    const status = Number(e?.response?.status || 0)
    if (status === 410 || status === 404) {
      sessionId.value = ''
      smsSessionPhone.value = ''
      smsCode.value = ''
      smsCooldown.value = 0
      stopSmsCooldown()
      toast.error('短信会话已过期，请重新点击「获取验证码」')
      return
    }
    toast.error(extractErrorMessage(e, '短信校验失败'))
  } finally {
    smsSubmitting.value = false
  }
}

async function pollQrcodeOnce(gen = pollGeneration) {
  if (gen !== pollGeneration || qrcodePolling.value || isQrcodeExpired.value) return
  const activeSessionId = sessionId.value
  qrcodePolling.value = true
  let nextDelay: number | null = 2000
  try {
    const res = await pollDriveAccountQrcodeAuth(activeSessionId, { wait: 0 })
    if (gen !== pollGeneration || sessionId.value !== activeSessionId) {
      nextDelay = null
      return
    }
    pollRetryDelay.value = 0
    if (res?.confirmed === true) {
      nextDelay = null
      toast.success(qrcodeSuccessMessage.value)
      handleSuccess()
      return
    }
    payload.value = {
      ...payload.value,
      ...(res?.payload || {}),
      status: String(res?.status || res?.payload?.status || payload.value.status || 'WAITING'),
      message: String(res?.message || res?.payload?.message || payload.value.message || '等待扫码'),
      drive_type: String(res?.drive_type || payload.value.drive_type || ''),
    }
    if (isQrcodeExpired.value || isVerificationRequiredStatus(payload.value.status)) {
      stopPoll()
      stopCountdown()
      nextDelay = null
      return
    }
  } catch (e: any) {
    if (gen !== pollGeneration || sessionId.value !== activeSessionId) {
      nextDelay = null
      return
    }
    const httpStatus = Number(e?.response?.status || 0)
    const errCode = String(e?.response?.data?.code || '')
    if (httpStatus === 410) {
      stopPoll()
      stopCountdown()
      remainingSeconds.value = 0
      payload.value = {
        ...payload.value,
        status: 'EXPIRED',
        message: extractErrorMessage(e, '二维码已过期，请重新生成'),
      }
      nextDelay = null
      return
    }
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      pollRetryDelay.value = 0
      payload.value = { ...payload.value, ...(challenge.payload || {}), drive_type: challenge.drive_type }
      if (isQrcodeExpired.value) {
        stopPoll()
        stopCountdown()
        nextDelay = null
      }
      return
    }
    if (httpStatus === 401 || httpStatus === 403 || httpStatus === 404 || errCode === 'DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH') {
      stopPoll()
      stopCountdown()
      sessionId.value = ''
      payload.value = {
        ...payload.value,
        message: extractErrorMessage(e, '扫码会话已失效，请重新生成二维码'),
      }
      nextDelay = null
      return
    }
    // D-32: 瞬态网络/超时/5xx 退避重试，不长期终止且不弹英文 Network Error
    pollRetryDelay.value = Math.min((pollRetryDelay.value || 1000) * 2, 8000)
    payload.value = {
      ...payload.value,
      message: '网络不稳，正在重试…',
    }
    nextDelay = pollRetryDelay.value
  } finally {
    if (gen === pollGeneration) {
      qrcodePolling.value = false
      if (nextDelay !== null) scheduleNextPoll(nextDelay, gen)
    }
  }
}

function bootstrap() {
  resetState()
  if (props.initialChallenge) {
    method.value = props.initialChallenge.method
    sessionId.value = props.initialChallenge.session_id
    payload.value = {
      ...(props.initialChallenge.payload || {}),
      drive_type: props.initialChallenge.drive_type || props.driveType || '',
    }
    if (sessionId.value && !props.initialChallenge.payload) {
      loading.value = true
      fetchDriveAccountAuthSession(sessionId.value)
        .then((data) => {
          payload.value = { ...(data?.payload || {}), drive_type: data?.drive_type || props.driveType || '' }
          if (method.value === 'qrcode') startAutoPoll()
        })
        .catch((e) => toast.error(extractErrorMessage(e, '会话获取失败')))
        .finally(() => {
          loading.value = false
        })
      return
    }
    if (method.value === 'qrcode') startAutoPoll()
    return
  }
  if (props.startSms && canStartSms.value) {
    method.value = 'sms'
    startSmsFlow()
    return
  }
  if (props.startQrcode && canStartQrcode.value) {
    method.value = 'qrcode'
    startQrcodeFlow()
    return
  }
  startFlow()
}

watch(
  () => props.open,
  (visible) => {
    if (visible) bootstrap()
    else {
      stopPoll()
      stopCountdown()
      stopSmsCooldown()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  stopPoll()
  stopCountdown()
  stopSmsCooldown()
})
</script>

<template>
  <BaseModal
      :open="Boolean(open)"
      hide-header
      width="max-w-lg"
      z-class="z-[85]"
      @close="handleClose"
    >
          <!-- Header -->
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div class="flex items-center gap-2">
              <ShieldCheck class="h-5 w-5 text-[hsl(var(--primary))]" />
              <div>
                <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">账号二次认证</h3>
                <p v-if="accountName" class="text-xs text-[hsl(var(--muted-foreground))]">{{ accountName }}</p>
              </div>
            </div>
            <button
              class="rounded-md p-1 transition-colors hover:bg-[hsl(var(--muted))]"
              @click="handleClose"
            >
              <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
            </button>
          </div>

          <!-- Body -->
          <div class="flex-1 overflow-y-auto px-5 py-5" :class="{ 'opacity-60 pointer-events-none': loading }">
            <!-- Captcha -->
            <template v-if="method === 'captcha'">
              <div class="mb-4 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted))] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]">
                该账号登录需要输入图形验证码。
              </div>
              <div class="flex flex-col items-center gap-4">
                <img
                  v-if="payload.image_base64"
                  class="h-[120px] w-[240px] rounded-md border border-[hsl(var(--border))] object-contain"
                  :src="`data:image/png;base64,${payload.image_base64}`"
                  alt="captcha"
                />
                <div v-else class="flex h-[120px] w-[240px] items-center justify-center rounded-md border border-dashed border-[hsl(var(--border))] text-xs text-[hsl(var(--muted-foreground))]">
                  未获取到验证码图片，可点击“重新检测”。
                </div>
                <Input v-model="captchaCode" placeholder="输入验证码" class="w-full" />
                <Button class="w-full" :disabled="captchaSubmitting || !captchaCode.trim()" @click="submitCaptcha">
                  {{ captchaSubmitting ? '提交中...' : '提交验证码' }}
                </Button>
              </div>
            </template>

            <!-- SMS -->
            <template v-else-if="method === 'sms'">
              <div class="mb-4 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted))] px-3 py-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                {{ smsBannerText }}
              </div>
              <div class="space-y-3">
                <div v-if="isSmsPhoneEditable" class="space-y-1.5">
                  <label class="text-xs font-medium text-[hsl(var(--muted-foreground))]">绑定手机号</label>
                  <Input
                    v-model="smsPhone"
                    type="tel"
                    inputmode="numeric"
                    maxlength="16"
                    placeholder="请输入 11 位手机号"
                    class="w-full"
                  />
                </div>
                <div v-else class="flex items-center justify-between rounded-md border border-[hsl(var(--border))] px-3 py-2 text-sm">
                  <span class="text-[hsl(var(--muted-foreground))]">手机号</span>
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ payload.mobile || '-' }}</span>
                </div>
                <div v-if="payload.show_name" class="flex items-center justify-between rounded-md border border-[hsl(var(--border))] px-3 py-2 text-sm">
                  <span class="text-[hsl(var(--muted-foreground))]">账号</span>
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ payload.show_name }}</span>
                </div>
                <div class="flex gap-2">
                  <Input
                    v-model="smsCode"
                    inputmode="numeric"
                    maxlength="10"
                    placeholder="输入短信验证码"
                    class="flex-1"
                    @keyup.enter="smsCode.trim() && !smsSubmitting && submitSms()"
                  />
                  <Button
                    variant="outline"
                    class="shrink-0 min-w-[116px]"
                    :disabled="smsSending || smsCooldown > 0 || (isSmsPhoneEditable && !smsPhone.trim())"
                    @click="handleSendSms"
                  >
                    {{ smsSending ? '发送中...' : smsCooldown > 0 ? `${smsCooldown}s 后重发` : '获取验证码' }}
                  </Button>
                </div>
                <Button class="w-full" :disabled="smsSubmitting || !smsCode.trim()" @click="submitSms">
                  {{ smsSubmitting ? '校验登录中...' : '提交验证码并登录' }}
                </Button>
              </div>
            </template>

            <!-- QRCode -->
            <template v-else>
              <div class="mb-4 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted))] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]">
                {{ qrcodeAlertTitle }}
              </div>
              <div v-if="showClientTypeSelect" class="mb-3 flex items-center justify-between gap-2 text-xs">
                <span class="text-[hsl(var(--muted-foreground))]">115 登录端型</span>
                <select
                  v-model="clientType"
                  class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                  @change="startQrcodeFlow"
                >
                  <option v-for="opt in CLOUD115_CLIENT_OPTIONS" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
              </div>
              <div class="flex flex-col items-center gap-4">
                <img
                  v-if="qrcodeImageSrc"
                  class="h-[200px] w-[200px] rounded-md border border-[hsl(var(--border))] bg-white p-1.5 object-contain"
                  :src="qrcodeImageSrc"
                  alt="qrcode"
                />
                <div v-else class="flex h-[200px] w-[200px] items-center justify-center rounded-md border border-dashed border-[hsl(var(--border))] text-center text-xs text-[hsl(var(--muted-foreground))]">
                  未获取到二维码，可点击下方按钮重新发起。
                </div>
                <div class="w-full space-y-2 text-sm">
                  <div class="flex items-center justify-between">
                    <span class="text-[hsl(var(--muted-foreground))]">状态</span>
                    <span class="font-medium text-[hsl(var(--foreground))]">{{ payload.message || payload.status || '等待扫码' }}</span>
                  </div>
                  <div v-if="countdownText" class="flex items-center justify-between text-xs">
                    <span class="text-[hsl(var(--muted-foreground))]">有效期</span>
                    <span
                      class="font-mono font-medium"
                      :class="(remainingSeconds ?? 0) <= 30 ? 'text-amber-500' : 'text-[hsl(var(--muted-foreground))]'"
                    >
                      {{ (remainingSeconds ?? 0) > 0 ? `剩余 ${countdownText}` : '已过期，请重新扫码' }}
                    </span>
                  </div>
                </div>
                <div class="flex w-full gap-2">
                  <Button variant="outline" class="flex-1" :disabled="loading || qrcodePolling" @click="triggerManualPoll">
                    <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': qrcodePolling }" />
                    {{ isQrcodeExpired ? '刷新二维码' : '刷新状态' }}
                  </Button>
                  <Button v-if="canStartQrcode" class="flex-1" @click="startQrcodeFlow">
                    <QrCode class="mr-1 h-4 w-4" />
                    {{ qrcodeButtonText }}
                  </Button>
                </div>
                <div v-if="isTvQrcodeDrive" class="w-full rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                  当前仅保存 TV 凭据，账号实际运行仍以 Cookie 为准。
                </div>
              </div>
            </template>
          </div>

          <!-- Footer -->
          <div class="flex items-center justify-between border-t border-[hsl(var(--border))] px-5 py-4">
            <Button variant="ghost" size="sm" @click="startFlow">
              <RefreshCw class="mr-1 h-4 w-4" />
              重新检测
            </Button>
            <div class="flex items-center gap-2">
              <Button
                v-if="method !== 'sms' && canStartSms"
                variant="outline"
                size="sm"
                @click="startSmsFlow"
              >
                <Smartphone class="mr-1 h-4 w-4" />
                短信登录
              </Button>
              <Button
                v-if="method !== 'qrcode' && canStartQrcode"
                variant="outline"
                size="sm"
                @click="startQrcodeFlow"
              >
                <QrCode class="mr-1 h-4 w-4" />
                {{ qrcodeButtonText }}
              </Button>
              <Button variant="outline" size="sm" @click="handleClose">关闭</Button>
            </div>
          </div>
        </BaseModal>
</template>

<style scoped>
.auth-fade-enter-active,
.auth-fade-leave-active {
  transition: opacity 0.2s ease;
}
.auth-fade-enter-from,
.auth-fade-leave-to {
  opacity: 0;
}
</style>
