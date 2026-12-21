<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, reactive, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Upload, X } from 'lucide-vue-next'
import { batchImportDriveAccounts } from '@/api/extensions'
import type { DriveAccountBatchImportItem } from '@/types/extensions'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'imported'): void
}>()

const { toast } = useToast()
const submitting = ref(false)
const failures = ref<Array<{ line: number; name: string; reason: string }>>([])
const form = reactive({
  drive_type: '115' as '115' | '123pan',
  mode_123: 'openapi' as 'openapi' | 'web',
  name_prefix: '115-池',
  account_group: '',
  dl2_weight: 100,
  dl2_max_qps: '' as string | number,
  dl2_daily_redirect_limit: '' as string | number,
  proxy_url: '',
  raw_lines: '',
  skip_existing: true,
  probe_after_import: true,
})

const parsedPreview = computed(() => {
  const lines = form.raw_lines
    .split(/\r?\n/)
    .map((raw, index) => ({ line: raw.trim(), number: index + 1 }))
    .filter(({ line }) => line && !line.startsWith('#'))
  const items: DriveAccountBatchImportItem[] = []
  const invalidLines: number[] = []
  const rawWeightStr = String(form.dl2_weight ?? '').trim()
  const parsedWeight = rawWeightStr === '' ? 100 : Number(rawWeightStr)
  const baseCfg: Record<string, any> = {
    dl2_weight: Number.isFinite(parsedWeight) ? Math.max(0, Math.min(100, Math.round(parsedWeight))) : 100,
  }
  if (form.account_group.trim()) baseCfg.account_group = form.account_group.trim().slice(0, 48)
  if (String(form.dl2_max_qps ?? '').trim() && Number(form.dl2_max_qps) > 0) {
    baseCfg.dl2_max_qps = Number(form.dl2_max_qps)
  }
  if (String(form.dl2_daily_redirect_limit ?? '').trim() && Number(form.dl2_daily_redirect_limit) > 0) {
    baseCfg.dl2_daily_redirect_limit = Math.round(Number(form.dl2_daily_redirect_limit))
  }
  if (form.proxy_url.trim()) baseCfg.proxy_url = form.proxy_url.trim()

  lines.forEach(({ line, number }, idx) => {
    const seq = String(idx + 1).padStart(2, '0')
    const defaultName = `${form.name_prefix.trim() || form.drive_type}-${seq}`
    if (form.drive_type === '115') {
      if (line.includes('|')) {
        const [n, ...rest] = line.split('|')
        const ck = rest.join('|').trim()
        if (!ck) {
          invalidLines.push(number)
          return
        }
        items.push({
          name: n.trim() || defaultName,
          drive_type: '115',
          cookie: ck,
          config: { ...baseCfg, cookie: ck },
          enabled: true,
          priority: 100 + idx,
        })
      } else {
        items.push({
          name: defaultName,
          drive_type: '115',
          cookie: line,
          config: { ...baseCfg, cookie: line },
          enabled: true,
          priority: 100 + idx,
        })
      }
    } else {
      const parts = line.split('|').map((s) => s.trim())
      if (form.mode_123 === 'openapi') {
        // 支持 名称|clientId|clientSecret 或 clientId|clientSecret
        let name = defaultName
        let cid = ''
        let csec = ''
        if (parts.length >= 3) {
          name = parts[0] || defaultName
          cid = parts[1]
          csec = parts[2]
        } else if (parts.length === 2) {
          cid = parts[0]
          csec = parts[1]
        }
        if (!cid || !csec) {
          invalidLines.push(number)
          return
        }
        items.push({
          name,
          drive_type: '123pan',
          config: { ...baseCfg, open_client_id: cid, open_client_secret: csec },
          enabled: true,
          priority: 100 + idx,
        })
      } else {
        // 名称|手机号|密码 或 手机号|密码
        let name = defaultName
        let phone = ''
        let pwd = ''
        if (parts.length >= 3) {
          name = parts[0] || defaultName
          phone = parts[1]
          pwd = parts[2]
        } else if (parts.length === 2) {
          phone = parts[0]
          pwd = parts[1]
        }
        if (!phone || !pwd) {
          invalidLines.push(number)
          return
        }
        items.push({
          name,
          drive_type: '123pan',
          config: { ...baseCfg, username: phone, password: pwd },
          enabled: true,
          priority: 100 + idx,
        })
      }
    }
  })
  return { items, invalidLines, lines }
})

watch(
  () => form.drive_type,
  (dt) => {
    if (dt === '115' && form.name_prefix === '123-池') form.name_prefix = '115-池'
    if (dt === '123pan' && form.name_prefix === '115-池') form.name_prefix = '123-池'
  },
)

function closeModal() {
  if (submitting.value) return
  failures.value = []
  form.raw_lines = ''
  emit('close')
}

async function handleSubmit() {
  if (submitting.value) return
  const { items, invalidLines, lines } = parsedPreview.value
  if (!items.length) {
    toast.error('请至少粘贴 1 条有效账号记录')
    return
  }
  if (invalidLines.length) {
    toast.error(`第 ${invalidLines.slice(0, 5).join(', ')} 行格式不完整，请检查分隔符 |`)
    return
  }
  if (form.proxy_url.trim() && !/^(https?|socks5h?|socks4a?):\/\//i.test(form.proxy_url.trim())) {
    toast.error('独立出口代理格式无效，仅支持 http://、https://、socks5:// 或 socks5h://')
    return
  }
  submitting.value = true
  failures.value = []
  try {
    const res = await batchImportDriveAccounts({
      items,
      skip_existing: form.skip_existing,
      probe_after_import: form.probe_after_import,
    })
    const summary = `新增 ${res.created_count} 个，跳过 ${res.skipped.length} 个，失败 ${res.errors.length} 个`
    if (res.errors.length) {
      // The server numbers submitted accounts from 1, excluding comments and blank lines.
      failures.value = res.errors.map(({ index, name, reason }) => ({
        line: lines[index - 1]?.number ?? index,
        name,
        reason,
      }))
      const failed = new Set(res.errors.map(error => error.index))
      const retryLines: string[] = []
      lines.forEach(({ line }, index) => {
        if (!failed.has(index + 1)) return
        // Keep generated names stable when successful or skipped lines are removed.
        const hasNameField = form.drive_type === '115' ? line.includes('|') : line.split('|').length >= 3
        if (retryLines.length !== index && (!hasNameField || line.startsWith('|'))) {
          line = items[index].name + (hasNameField ? line : '|' + line)
        }
        retryLines.push(line)
      })
      if (retryLines.length === failed.size) form.raw_lines = retryLines.join('\n')
      if (res.created_count > 0) {
        emit('imported')
        toast.info(`部分账号导入成功：${summary}。请在弹窗中查看原因。`)
      } else {
        toast.error(`批量导入失败：${summary}。请在弹窗中查看原因。`)
      }
      return
    }
    toast.success(`批量导入完成：${summary}`)
    form.raw_lines = ''
    emit('imported')
    emit('close')
  } catch (e) {
    toast.error(extractErrorMessage(e, '批量导入失败'))
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <BaseModal
      :open="Boolean(open)"
      hide-header
      width="max-w-2xl"
      @close="closeModal"
    >
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex items-center gap-2.5">
            <span class="flex h-9 w-9 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
              <Upload class="h-4.5 w-4.5" />
            </span>
            <div>
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">批量导入 115 / 123 网盘账号</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">适合一次录入数十个多号池账号，支持统一分组、日配额与独立代理</p>
            </div>
          </div>
          <button
            type="button"
            class="inline-flex h-8 w-8 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
            :disabled="submitting"
            @click="closeModal"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <fieldset :disabled="submitting" class="min-w-0 flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-4 text-xs">
          <div class="grid gap-3 sm:grid-cols-3">
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">网盘类型</span>
              <select
                v-model="form.drive_type"
                class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs"
              >
                <option value="115">115 网盘（Cookie）</option>
                <option value="123pan">123 云盘（OpenAPI / 账密）</option>
              </select>
            </label>
            <label v-if="form.drive_type === '123pan'" class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">123 凭据格式</span>
              <select
                v-model="form.mode_123"
                class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs"
              >
                <option value="openapi">OpenAPI（clientId|clientSecret）</option>
                <option value="web">Web 账密（手机号|密码）</option>
              </select>
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">默认命名前缀</span>
              <Input v-model="form.name_prefix" placeholder="115-池" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">统一分组标签（可选）</span>
              <Input v-model="form.account_group" placeholder="如：主力电影池" maxlength="48" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">统一权重 (0–100)</span>
              <Input v-model.number="form.dl2_weight" type="number" min="0" max="100" class="h-9 text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="font-medium text-[hsl(var(--foreground))]">单号日取链上限（0/空不限）</span>
              <Input v-model="form.dl2_daily_redirect_limit" type="number" min="0" placeholder="如 200" class="h-9 text-xs" />
            </label>
          </div>

          <label class="block space-y-1">
            <span class="font-medium text-[hsl(var(--foreground))]">统一独立出口代理（可选，留空直连）</span>
            <Input v-model="form.proxy_url" placeholder="socks5h://user:pass@ip:port 或 http://ip:port" class="h-9 font-mono text-xs" />
          </label>

          <label class="block space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <span class="font-medium text-[hsl(var(--foreground))]">批量凭据清单（每行 1 个账号，# 开头自动忽略）</span>
              <span class="text-[11px] text-[hsl(var(--primary))] font-medium">已识别 {{ parsedPreview.items.length }} 个</span>
            </div>
            <textarea
              v-model="form.raw_lines"
              rows="7"
              class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-3 font-mono text-[11px] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
              :placeholder="
                form.drive_type === '115'
                  ? '支持两种格式：\n账号A|UID=xxx; CID=xxx; SEID=xxx; KID=xxx\nUID=yyy; CID=yyy; SEID=yyy; KID=yyy'
                  : form.mode_123 === 'openapi'
                    ? '支持两种格式：\n123主力1|client_id_xxx|client_secret_xxx\nclient_id_yyy|client_secret_yyy'
                    : '支持两种格式：\n123主力1|13800138000|password123\n13800138001|password456'
              "
            />
          </label>

          <div v-if="failures.length" role="alert" class="space-y-1 rounded-xl border border-red-500/30 bg-red-500/5 p-3 text-red-700 dark:text-red-300">
            <p class="font-medium">以下账号导入失败，请修改后重试。</p>
            <ul class="max-h-40 space-y-1 overflow-y-auto break-words">
              <li v-for="failure in failures" :key="failure.line">
                原第 {{ failure.line }} 行{{ failure.name ? '（' + failure.name + '）' : '' }}：{{ failure.reason }}
              </li>
            </ul>
          </div>

          <div class="flex flex-wrap items-center gap-4">
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <input v-model="form.skip_existing" type="checkbox" class="rounded" />
              同名账号自动跳过
            </label>
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <input v-model="form.probe_after_import" type="checkbox" class="rounded" />
              导入后后台异步探测状态与容量
            </label>
          </div>
        </fieldset>

        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button size="sm" variant="outline" :disabled="submitting" @click="closeModal">取消</Button>
          <Button size="sm" :disabled="submitting || !parsedPreview.items.length" @click="handleSubmit">
            <Upload class="mr-1.5 h-3.5 w-3.5" />
            {{ submitting ? '导入中...' : `批量导入 (${parsedPreview.items.length})` }}
          </Button>
        </div>
      </BaseModal>
</template>
