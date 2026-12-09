<script setup lang="ts">
import { reactive, ref, computed } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Plus, Pencil, Trash2, TestTube2, Loader2, RefreshCw, BookOpen, ChevronDown } from 'lucide-vue-next'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useMagicRegexRulesQuery } from '@/hooks/queries/settings'
import { useUpsertMagicRegexRuleMutation, useDeleteMagicRegexRuleMutation } from '@/hooks/mutations/settings'
import type { MagicRegexRuleSetting } from '@/types/magicRegex'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { confirm: confirmDialog } = useConfirmDialog()

const { data: regexData, isLoading, isFetching, refetch } = useMagicRegexRulesQuery()
const upsertMutation = useUpsertMagicRegexRuleMutation()
const deleteMutation = useDeleteMagicRegexRuleMutation()
const refreshing = ref(false)

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const res = await refetch()
    if (res.error) toast.error((res.error as any)?.message || '刷新失败')
    else toast.success('已刷新重命名规则')
  } finally {
    refreshing.value = false
  }
}

const rules = computed(() => regexData.value?.rules || [])
const builtinRules = computed(() => rules.value.filter((r) => r.built_in))
const customRules = computed(() => rules.value.filter((r) => !r.built_in))
const overriddenBuiltinCount = computed(() => builtinRules.value.filter((r) => r.overridden).length)
const showBuiltinRules = ref(false)

const ruleDialog = reactive({
  visible: false,
  isEdit: false,
  form: { key: '$', label: '' as string, enabled: true, pattern: '', replace: '' },
})
const testPanel = reactive({ input: '', result: '' })

function openCreateRule() {
  ruleDialog.visible = true
  ruleDialog.isEdit = false
  ruleDialog.form = { key: '$', label: '', enabled: true, pattern: '', replace: '' }
  testPanel.input = ''
  testPanel.result = ''
}
function openEditRule(rule: MagicRegexRuleSetting) {
  ruleDialog.visible = true
  ruleDialog.isEdit = true
  ruleDialog.form = { key: rule.key, label: rule.label || '', enabled: rule.enabled, pattern: rule.pattern, replace: rule.replace }
  testPanel.input = ''
  testPanel.result = ''
}
function submitRule() {
  const key = ruleDialog.form.key.trim()
  if (!key.startsWith('$') || key.includes(' ') || key.length > 64) {
    toast.error('key 必须以 $ 开头，不含空格，最长 64 字符')
    return
  }
  if (!ruleDialog.isEdit && !ruleDialog.form.pattern.trim()) {
    toast.error('新增规则 pattern 不能为空')
    return
  }
  upsertMutation.mutate(
    { key, payload: { label: ruleDialog.form.label.trim() || null, enabled: ruleDialog.form.enabled, pattern: ruleDialog.form.pattern.trim() || null, replace: ruleDialog.form.replace } },
    {
      onSuccess: () => { ruleDialog.visible = false; toast.success('规则已保存') },
      onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
    },
  )
}
async function removeRule(rule: MagicRegexRuleSetting) {
  const ok = await confirmDialog({
    title: rule.built_in ? `恢复内置规则「${rule.key}」为默认？` : `确认删除自定义规则「${rule.key}」？`,
    description: rule.built_in
      ? '将撤销你对该内置规则的修改并还原系统默认正则。'
      : '删除后引用此规则的追剧任务将不再匹配该正则。',
    confirmText: rule.built_in ? '恢复默认' : '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  deleteMutation.mutate(rule.key, {
    onSuccess: () => toast.success(rule.built_in ? '已恢复默认规则' : '已删除规则'),
    onError: (err: any) => toast.error(err?.response?.data?.message || '操作失败'),
  })
}
function testRegex() {
  if (!testPanel.input.trim()) { testPanel.result = ''; return }
  try {
    const re = new RegExp(ruleDialog.form.pattern)
    testPanel.result = testPanel.input.replace(re, ruleDialog.form.replace)
  } catch (e: any) {
    testPanel.result = `[正则错误] ${e.message}`
  }
}
</script>

<template>
  <div class="w-full space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">自定义正则筛选 / 替换规则</h2>
        <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
          规则 key 需以 <code class="rounded bg-[hsl(var(--muted))] px-1">$</code> 开头，主要用于追剧任务的特殊文件过滤或无 TMDB 捕获改名；常规电影 / 剧集 / 多版本改名请直接使用「<strong>2. 输出命名风格</strong>」。
          <a
            href="/docs#regex"
            target="_blank"
            rel="noopener noreferrer"
            title="查看正则使用说明（新页面打开）"
            class="inline-flex items-center gap-0.5 text-[hsl(var(--primary))] hover:underline"
          >
            <BookOpen class="h-3 w-3" />
            正则与变量说明
          </a>
        </p>
      </div>
      <div class="flex flex-wrap gap-2">
        <Button variant="outline" size="sm" title="刷新规则列表" :disabled="refreshing || isFetching" @click="handleRefresh">
          <RefreshCw class="h-4 w-4" :class="{ 'animate-spin': refreshing || isFetching }" />
        </Button>
        <Button v-if="canWrite" size="sm" @click="openCreateRule"><Plus class="mr-1 h-4 w-4" /> 新增规则</Button>
      </div>
    </div>

    <div v-if="isLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
      <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
    </div>

    <template v-else>
      <!-- Custom (primary card) -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">自定义规则</h4>
          <span class="text-xs text-[hsl(var(--muted-foreground))]">共 {{ customRules.length }} 条</span>
        </div>
        <div v-if="customRules.length" class="overflow-x-auto overscroll-x-contain rounded-lg border border-[hsl(var(--border))]">
          <table class="mp-table w-full min-w-[640px] text-sm">
            <thead class="bg-[hsl(var(--muted))]/60">
              <tr>
                <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">Key</th>
                <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">名称</th>
                <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">启用</th>
                <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">Pattern</th>
                <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">Replace</th>
                <th class="px-3 py-2 text-right font-medium text-[hsl(var(--muted-foreground))]">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="rule in customRules" :key="rule.key" class="border-t border-[hsl(var(--border))] hover:bg-[hsl(var(--muted))]/30">
                <td class="px-3 py-2 font-mono text-xs">{{ rule.key }}</td>
                <td class="px-3 py-2">{{ rule.label || '-' }}</td>
                <td class="px-3 py-2">
                  <Badge :variant="rule.enabled ? 'default' : 'secondary'" class="text-[10px]">{{ rule.enabled ? '启用' : '禁用' }}</Badge>
                </td>
                <td class="max-w-[200px] truncate px-3 py-2 font-mono text-xs" :title="rule.pattern">{{ rule.pattern }}</td>
                <td class="max-w-[200px] truncate px-3 py-2 font-mono text-xs" :title="rule.replace">{{ rule.replace }}</td>
                <td class="px-3 py-2 text-right">
                  <div v-if="canWrite" class="flex justify-end gap-1">
                    <Button variant="ghost" size="sm" class="h-7 w-7 p-0" @click="openEditRule(rule)"><Pencil class="h-3.5 w-3.5" /></Button>
                    <Button variant="ghost" size="sm" class="h-7 w-7 p-0 text-red-500 hover:text-red-600" @click="removeRule(rule)"><Trash2 class="h-3.5 w-3.5" /></Button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="py-6 text-center text-sm text-[hsl(var(--muted-foreground))]">暂无自定义规则</div>
      </div>

      <!-- Built-in (collapsed by default) -->
      <div v-if="builtinRules.length" class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-sm">
        <button
          type="button"
          class="flex w-full flex-wrap items-center justify-between gap-2 px-4 py-3 text-left text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
          @click="showBuiltinRules = !showBuiltinRules"
        >
          <span class="inline-flex flex-wrap items-center gap-2">
            <span>查看历史兼容内置规则（含 <code class="rounded bg-[hsl(var(--muted))] px-1">$BLACK_WORD</code>，{{ builtinRules.length }} 条）</span>
            <Badge v-if="overriddenBuiltinCount > 0" variant="outline" class="text-[10px]">
              已覆盖 {{ overriddenBuiltinCount }} 条
            </Badge>
          </span>
          <ChevronDown class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform" :class="showBuiltinRules ? 'rotate-180' : ''" />
        </button>
        <div v-if="showBuiltinRules" class="border-t border-[hsl(var(--border))] p-4">
          <div class="overflow-x-auto overscroll-x-contain rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[640px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">Key</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">名称</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">状态</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">Pattern</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">Replace</th>
                  <th class="px-3 py-2 text-right font-medium text-[hsl(var(--muted-foreground))]">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="rule in builtinRules" :key="rule.key" class="border-t border-[hsl(var(--border))] hover:bg-[hsl(var(--muted))]/30">
                  <td class="px-3 py-2 font-mono text-xs">{{ rule.key }}</td>
                  <td class="px-3 py-2">{{ rule.label || '-' }}</td>
                  <td class="px-3 py-2">
                    <Badge v-if="rule.overridden" variant="outline" class="text-[10px]">已覆盖</Badge>
                    <Badge v-else variant="secondary" class="text-[10px]">默认</Badge>
                  </td>
                  <td class="max-w-[200px] truncate px-3 py-2 font-mono text-xs" :title="rule.pattern">{{ rule.pattern }}</td>
                  <td class="max-w-[200px] truncate px-3 py-2 font-mono text-xs" :title="rule.replace">{{ rule.replace }}</td>
                  <td class="px-3 py-2 text-right">
                    <div v-if="canWrite" class="flex justify-end gap-1">
                      <Button variant="ghost" size="sm" class="h-7 w-7 p-0" title="编辑覆盖" @click="openEditRule(rule)"><Pencil class="h-3.5 w-3.5" /></Button>
                      <Button variant="ghost" size="sm" class="h-7 w-7 p-0" title="一键恢复默认" :disabled="!rule.overridden" @click="removeRule(rule)"><RefreshCw class="h-3.5 w-3.5" /></Button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </template>

    <!-- Rule Dialog -->
    <Teleport to="body">
      <div
        v-if="ruleDialog.visible"
        role="dialog"
        aria-modal="true"
        class="fixed inset-0 z-[88] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
        @click.self="ruleDialog.visible = false"
      >
        <div class="modal-surface max-h-[88dvh] w-full max-w-lg overflow-y-auto rounded-[24px] p-5 sm:rounded-[28px] sm:p-6">
          <h3 class="mb-4 text-base font-semibold text-[hsl(var(--foreground))]">{{ ruleDialog.isEdit ? '编辑规则' : '新增规则' }}</h3>
          <div class="space-y-3">
            <div>
              <label class="mb-1 block text-sm font-medium text-[hsl(var(--foreground))]">Key</label>
              <Input v-model="ruleDialog.form.key" :disabled="ruleDialog.isEdit" placeholder="$MY_RULE" />
            </div>
            <div>
              <label class="mb-1 block text-sm font-medium text-[hsl(var(--foreground))]">名称（可选）</label>
              <Input v-model="ruleDialog.form.label" placeholder="规则描述" />
            </div>
            <div class="flex items-center justify-between rounded-xl bg-[hsl(var(--muted))]/40 px-3 py-2">
              <span class="text-sm font-medium text-[hsl(var(--foreground))]">启用</span>
              <ToggleSwitch v-model="ruleDialog.form.enabled" />
            </div>
            <div>
              <label class="mb-1 block text-sm font-medium text-[hsl(var(--foreground))]">Pattern (正则)</label>
              <Input v-model="ruleDialog.form.pattern" placeholder="正则表达式" />
            </div>
            <div>
              <label class="mb-1 block text-sm font-medium text-[hsl(var(--foreground))]">Replace (替换)</label>
              <Input v-model="ruleDialog.form.replace" placeholder="替换模板" />
            </div>
            <div class="mt-3 border-t border-[hsl(var(--border))] pt-3">
              <label class="mb-1 block text-sm font-medium text-[hsl(var(--muted-foreground))]">测试</label>
              <div class="flex gap-2">
                <Input v-model="testPanel.input" placeholder="输入文件名..." class="flex-1" />
                <Button variant="outline" size="sm" @click="testRegex"><TestTube2 class="h-4 w-4" /></Button>
              </div>
              <div v-if="testPanel.result" class="mt-2 rounded-xl bg-[hsl(var(--muted))] p-2 font-mono text-sm text-[hsl(var(--foreground))]">{{ testPanel.result }}</div>
            </div>
          </div>
          <div class="mt-5 flex justify-end gap-2">
            <Button variant="outline" class="rounded-full" @click="ruleDialog.visible = false">取消</Button>
            <Button class="rounded-full" :disabled="!canWrite || upsertMutation.isPending.value" @click="submitRule">
              <Loader2 v-if="upsertMutation.isPending.value" class="mr-2 h-4 w-4 animate-spin" />
              保存
            </Button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
