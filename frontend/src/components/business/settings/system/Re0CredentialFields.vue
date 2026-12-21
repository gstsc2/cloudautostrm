<script setup lang="ts">
import { ref } from 'vue'
import { ClipboardPaste } from 'lucide-vue-next'
import { CollapsibleContent, CollapsibleRoot, CollapsibleTrigger } from 'radix-vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { isRe0Curl, parseRe0Curl } from '@/lib/re0CurlParser'

defineProps<{ configured?: boolean }>()
const token = defineModel<string>('token', { required: true })
const nextAction = defineModel<string>('nextAction', { required: true })
const baseUrl = defineModel<string>('baseUrl', { required: true })
const open = ref(false)
const { toast } = useToast()

function handlePaste(event: ClipboardEvent, helper = false) {
  const text = event.clipboardData?.getData('text/plain') ?? ''
  if (!helper && !isRe0Curl(text)) return
  event.preventDefault()

  const fields = parseRe0Curl(text)
  const credential = fields.apiKey || fields.cookie
  if (!credential && !fields.nextAction) {
    toast.error('未识别到登录信息或签到动作标识，请粘贴一条完整的签到请求')
    return
  }

  const filled: string[] = []
  if (credential) {
    token.value = credential
    filled.push(fields.apiKey ? 'API Key' : 'Cookie')
  }
  if (fields.nextAction) {
    nextAction.value = fields.nextAction
    filled.push('签到动作标识')
  }
  if (credential && fields.baseUrl && fields.baseUrl !== baseUrl.value) {
    baseUrl.value = fields.baseUrl
    filled.push('站点地址')
  }
  open.value = false
  const summary = filled.join(filled.length === 2 ? ' 与' : '、')
  toast.success(`已自动提取${credential ? ' ' : ''}${summary}`)
}
</script>

<template>
  <div class="space-y-3 text-xs leading-relaxed">
    <label class="block space-y-1.5">
      <span class="font-medium">推荐方式 1：官方开放 API Key（填入即用，免抓包）</span>
      <Input
        v-model="token"
        type="password"
        autocomplete="off"
        aria-label="API Key 或浏览器 Cookie"
        :placeholder="configured ? '已配置登录信息，留空保持不变' : '填入 API Key，也可粘贴 Cookie 或完整 cURL'"
        @paste="handlePaste($event)"
      />
    </label>

    <CollapsibleRoot
      v-model:open="open"
      class="space-y-1.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span class="font-medium">备选方式 2：浏览器 Cookie</span>
        <CollapsibleTrigger as-child>
          <Button type="button" variant="outline" size="sm">
            <ClipboardPaste class="mr-1.5 h-3.5 w-3.5" />
            {{ open ? '收起' : '粘贴 cURL 一键提取' }}
          </Button>
        </CollapsibleTrigger>
      </div>
      <p class="text-[hsl(var(--muted-foreground))]">
        可直接在上方粘贴 Cookie 或 cURL。签到动作标识留空时，系统会自动尝试识别。
      </p>
      <CollapsibleContent class="space-y-2 pt-1">
        <p>登录影巢后按 F12，打开「网络」，点击「每日签到」。右键点击对应请求，选择「复制」→「复制为 cURL」。</p>
        <Input
          type="password"
          autocomplete="off"
          aria-label="从浏览器 cURL 一键识别填入"
          placeholder="在这里粘贴完整的 cURL，自动填入上方登录信息"
          @paste="handlePaste($event, true)"
        />
        <p class="text-[hsl(var(--muted-foreground))]">请求中含有登录信息，请勿分享给他人。保存前请核对站点地址。</p>
      </CollapsibleContent>
    </CollapsibleRoot>

    <div class="grid gap-3 sm:grid-cols-2">
      <label class="flex flex-col justify-end gap-1 text-[hsl(var(--muted-foreground))]">
        站点地址
        <Input v-model="baseUrl" placeholder="https://re0.me" />
      </label>
      <label class="flex flex-col justify-end gap-1 text-[hsl(var(--muted-foreground))]">
        签到动作标识（选填，留空时自动尝试识别）
        <Input v-model="nextAction" placeholder="使用 API Key 时无需填写" />
      </label>
    </div>
  </div>
</template>
