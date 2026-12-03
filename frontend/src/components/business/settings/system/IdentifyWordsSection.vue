<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import {
  Plus, Save, Trash2, ArrowUp, ArrowDown, Sparkles, ScanSearch, Info, Loader2, RefreshCw,
} from 'lucide-vue-next'
import { fetchGlobalIdentifyWords, updateGlobalIdentifyWords } from '@/api/monitorOrganize'
import type { GlobalIdentifyWordRule, GlobalIdentifyWordRuleType } from '@/types/monitorOrganize'
import { useToast } from '@/composables/useToast'

const router = useRouter()
const { toast } = useToast()

const loading = ref(false)
const saving = ref(false)
const rules = ref<GlobalIdentifyWordRule[]>([])

const RULE_TYPE_OPTIONS: { value: GlobalIdentifyWordRuleType; label: string; hint: string }[] = [
  { value: 'ignore', label: '屏蔽词', hint: '删除文件名/父目录中的广告或推广字样（支持正则）' },
  { value: 'replace', label: '文本替换', hint: '把简称/别称替换为 TMDB 标准片名' },
  { value: 'regex_replace', label: '正则替换', hint: '用正则表达式清洗复杂前缀或后缀' },
  { value: 'tmdb_bind', label: '直绑 TMDB', hint: '命中关键词直接锁定 TMDB ID 与季号，跳过搜索与 AI' },
  { value: 'ep_offset', label: '集号偏移', hint: '命中关键词后自动给集号加上正/负偏移量' },
]

function makeId() {
  return `iw_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`
}

async function loadRules() {
  loading.value = true
  try {
    const res = await fetchGlobalIdentifyWords()
    rules.value = (res.rules || []).map((item) => ({
      id: item.id || makeId(),
      enabled: item.enabled !== false,
      rule_type: item.rule_type || 'replace',
      pattern: item.pattern || '',
      replacement: item.replacement || '',
      tmdb_id: item.tmdb_id ?? null,
      media_type: item.media_type || 'auto',
      season: item.season ?? null,
      episode_offset: Number(item.episode_offset || 0),
      note: item.note || '',
    }))
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '加载全局自定义识别词失败')
  } finally {
    loading.value = false
  }
}

function addRule(preset?: Partial<GlobalIdentifyWordRule>) {
  rules.value.push({
    id: makeId(),
    enabled: true,
    rule_type: preset?.rule_type || 'replace',
    pattern: preset?.pattern || '',
    replacement: preset?.replacement || '',
    tmdb_id: preset?.tmdb_id ?? null,
    media_type: preset?.media_type || 'tv',
    season: preset?.season ?? null,
    episode_offset: preset?.episode_offset ?? 0,
    note: preset?.note || '',
  })
}

function addPreset(type: 'ad_brackets' | 'variety_bind' | 'alias_replace' | 'ep_offset') {
  if (type === 'ad_brackets') {
    addRule({
      rule_type: 'regex_replace',
      pattern: '【[^】]{1,40}】',
      replacement: '',
      note: '屏蔽【无水印】【加群】等中文方括号推广前缀',
    })
  } else if (type === 'variety_bind') {
    addRule({
      rule_type: 'tmdb_bind',
      pattern: '奔跑吧茶马古道篇',
      tmdb_id: null,
      media_type: 'tv',
      season: 1,
      note: '示例：填入该综艺真实 TMDB ID 后命中即锁定，跳过搜索与 AI',
    })
  } else if (type === 'alias_replace') {
    addRule({
      rule_type: 'replace',
      pattern: '花少6',
      replacement: '花儿与少年 S06',
      note: '示例：将综艺简称替换为标准片名 + 季号',
    })
  } else if (type === 'ep_offset') {
    addRule({
      rule_type: 'ep_offset',
      pattern: '某长篇番剧',
      episode_offset: -12,
      note: '示例：命中后将绝对集号统一减去 12',
    })
  }
}

function removeRule(idx: number) {
  rules.value.splice(idx, 1)
}

function moveRule(idx: number, delta: -1 | 1) {
  const target = idx + delta
  if (target < 0 || target >= rules.value.length) return
  const arr = [...rules.value]
  const [item] = arr.splice(idx, 1)
  arr.splice(target, 0, item)
  rules.value = arr
}

async function handleSave() {
  for (let i = 0; i < rules.value.length; i++) {
    const r = rules.value[i]
    if (!String(r.pattern || '').trim()) {
      toast.error(`第 ${i + 1} 条规则缺少「匹配词/正则」`)
      return
    }
    if (r.rule_type === 'tmdb_bind' && (!r.tmdb_id || Number(r.tmdb_id) <= 0)) {
      toast.error(`第 ${i + 1} 条「直绑 TMDB」规则必须填写大于 0 的 TMDB ID`)
      return
    }
    if (r.rule_type === 'ep_offset' && Number(r.episode_offset || 0) === 0) {
      toast.error(`第 ${i + 1} 条「集号偏移」规则请填写非 0 整数偏移量`)
      return
    }
  }
  saving.value = true
  try {
    const payload: GlobalIdentifyWordRule[] = rules.value.map((r) => ({
      id: r.id || makeId(),
      enabled: Boolean(r.enabled),
      rule_type: r.rule_type,
      pattern: String(r.pattern || '').trim(),
      replacement: r.rule_type === 'replace' || r.rule_type === 'regex_replace' ? String(r.replacement || '') : '',
      tmdb_id: r.rule_type === 'tmdb_bind' && r.tmdb_id ? Number(r.tmdb_id) : null,
      media_type: r.rule_type === 'tmdb_bind' ? (r.media_type || 'tv') : 'auto',
      season: r.rule_type === 'tmdb_bind' && r.season != null && String(r.season) !== '' ? Number(r.season) : null,
      episode_offset: r.rule_type === 'ep_offset' ? Number(r.episode_offset || 0) : 0,
      note: String(r.note || '').trim(),
    }))
    const res = await updateGlobalIdentifyWords(payload)
    rules.value = (res.rules || []).map((item) => ({
      ...item,
      media_type: item.media_type || 'auto',
      episode_offset: Number(item.episode_offset || 0),
    }))
    toast.success(`已保存 ${rules.value.length} 条全局自定义识别词（即时对监控整理、识别测试与媒体库修复生效）`)
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '保存失败，请检查正则语法或字段值')
  } finally {
    saving.value = false
  }
}

onMounted(() => void loadRules())
</script>

<template>
  <div class="space-y-4">
    <!-- 识别流水线说明卡 -->
    <div class="glass-panel p-4 space-y-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">全局自定义识别词（综艺与不规范文件名增强）</h3>
          <Badge variant="outline" class="text-[10px]">共 {{ rules.length }} 条</Badge>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            class="h-8 gap-1 text-xs"
            @click="router.push('/tasks/monitor-organize?tab=identify')"
          >
            <ScanSearch class="h-3.5 w-3.5" />
            去识别测试验证
          </Button>
          <Button variant="outline" size="sm" class="h-8 gap-1 text-xs" :disabled="loading" @click="loadRules">
            <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
            刷新
          </Button>
          <Button size="sm" class="h-8 gap-1 text-xs" :disabled="saving" @click="handleSave">
            <Loader2 v-if="saving" class="h-3.5 w-3.5 animate-spin" />
            <Save v-else class="h-3.5 w-3.5" />
            保存规则
          </Button>
        </div>
      </div>

      <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] p-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1.5">
        <div class="flex items-start gap-1.5">
          <Info class="mt-0.5 h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
          <div>
            <strong class="text-[hsl(var(--foreground))]">完整 5 层识别顺序（前一层命中就不消耗后面的 AI Token）：</strong>
            <span class="ml-1">
              ① 目录/文件名含 <code class="rounded bg-[hsl(var(--muted))] px-1">{tmdb-12345}</code> 强锁定 →
              ② <strong>本页全局自定义识别词</strong>（同时作用于父目录与文件名，按从上到下顺序执行） →
              ③ 规则解析 + TMDB 搜索 + 90 天缓存（自动支持父目录 <code class="rounded bg-[hsl(var(--muted))] px-1">(2026)/Season 1</code> 继承与 <code class="rounded bg-[hsl(var(--muted))] px-1">26—老猫.iso</code> 行首短集号） →
              ④ 同目录多数投票上下文继承（无片名加更/纯享自动归入同目录综艺） →
              ⑤ AI 兜底（自动附带同目录兄弟文件名做参考）。
            </span>
          </div>
        </div>
      </div>

      <!-- 快捷模板按钮 -->
      <div class="flex flex-wrap items-center gap-2 pt-1">
        <span class="text-xs text-[hsl(var(--muted-foreground))]">快捷添加：</span>
        <Button variant="outline" size="sm" class="h-7 text-xs" @click="addRule({ rule_type: 'ignore' })">
          <Plus class="mr-1 h-3 w-3" /> 屏蔽词
        </Button>
        <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('alias_replace')">
          <Plus class="mr-1 h-3 w-3" /> 简称替换示例
        </Button>
        <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('ad_brackets')">
          <Plus class="mr-1 h-3 w-3" /> 去【广告】正则
        </Button>
        <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('variety_bind')">
          <Plus class="mr-1 h-3 w-3" /> 综艺直绑 TMDB
        </Button>
        <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('ep_offset')">
          <Plus class="mr-1 h-3 w-3" /> 集号偏移
        </Button>
      </div>
    </div>

    <!-- 规则列表 -->
    <div v-if="loading && !rules.length" class="glass-panel flex items-center justify-center py-12 text-xs text-[hsl(var(--muted-foreground))]">
      <Loader2 class="mr-2 h-4 w-4 animate-spin" />
      加载自定义识别词中...
    </div>

    <div
      v-else-if="!rules.length"
      class="glass-panel flex flex-col items-center justify-center gap-2 py-12 text-center"
    >
      <p class="text-sm font-medium text-[hsl(var(--foreground))]">还没有配置全局自定义识别词</p>
      <p class="max-w-md text-xs text-[hsl(var(--muted-foreground))]">
        遇到综艺别名、奇怪前缀、固定错配到旧剧集或需要绝对集号偏移时，点击上方快捷按钮添加规则即可全局生效。
      </p>
      <Button size="sm" class="mt-2 h-8 gap-1 text-xs" @click="addRule({ rule_type: 'tmdb_bind' })">
        <Plus class="h-3.5 w-3.5" />
        新增第一条规则
      </Button>
    </div>

    <div v-else class="space-y-2.5">
      <div
        v-for="(rule, idx) in rules"
        :key="rule.id"
        class="glass-panel p-3.5 space-y-2.5 transition-opacity"
        :class="rule.enabled ? '' : 'opacity-60'"
      >
        <div class="flex flex-wrap items-center gap-2">
          <label class="inline-flex items-center gap-1.5 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
            <input v-model="rule.enabled" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))]" />
            <span>#{{ idx + 1 }}</span>
          </label>

          <select
            v-model="rule.rule_type"
            class="h-8 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
          >
            <option v-for="opt in RULE_TYPE_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>

          <Input
            v-model="rule.pattern"
            class="h-8 min-w-[180px] flex-1 text-xs font-mono"
            :placeholder="rule.rule_type === 'regex_replace' ? '正则表达式，如 【[^】]+】' : '匹配关键词/正则（作用于父目录与文件名）'"
          />

          <div class="flex items-center gap-1">
            <button
              type="button"
              class="icon-action h-7 w-7"
              title="上移"
              :disabled="idx === 0"
              @click="moveRule(idx, -1)"
            >
              <ArrowUp class="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              class="icon-action h-7 w-7"
              title="下移"
              :disabled="idx === rules.length - 1"
              @click="moveRule(idx, 1)"
            >
              <ArrowDown class="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              class="icon-action h-7 w-7 text-red-500 hover:bg-red-500/10"
              title="删除规则"
              @click="removeRule(idx)"
            >
              <Trash2 class="h-3.5 w-3.5" />
            </button>
          </div>
        </div>

        <!-- 按类型渲染对应目标字段 -->
        <div class="grid grid-cols-1 gap-2 sm:grid-cols-12">
          <template v-if="rule.rule_type === 'replace' || rule.rule_type === 'regex_replace'">
            <div class="sm:col-span-6">
              <Input
                v-model="rule.replacement"
                class="h-8 text-xs font-mono"
                placeholder="替换为（留空表示删除命中片段）"
              />
            </div>
            <div class="sm:col-span-6">
              <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（可选）" />
            </div>
          </template>

          <template v-else-if="rule.rule_type === 'tmdb_bind'">
            <div class="sm:col-span-3">
              <Input
                :model-value="rule.tmdb_id ?? ''"
                type="number"
                min="1"
                class="h-8 text-xs font-mono"
                placeholder="TMDB ID（必填）"
                @update:model-value="rule.tmdb_id = $event ? Number($event) : null"
              />
            </div>
            <div class="sm:col-span-2">
              <select
                v-model="rule.media_type"
                class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
              >
                <option value="tv">剧集 / 综艺 (tv)</option>
                <option value="movie">电影 (movie)</option>
                <option value="auto">自动 (auto)</option>
              </select>
            </div>
            <div class="sm:col-span-2">
              <Input
                :model-value="rule.season ?? ''"
                type="number"
                min="0"
                class="h-8 text-xs font-mono"
                placeholder="锁定季号（可选）"
                @update:model-value="rule.season = $event !== '' && $event != null ? Number($event) : null"
              />
            </div>
            <div class="sm:col-span-5">
              <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（如：综艺别名直绑）" />
            </div>
          </template>

          <template v-else-if="rule.rule_type === 'ep_offset'">
            <div class="sm:col-span-4">
              <Input
                :model-value="rule.episode_offset || ''"
                type="number"
                class="h-8 text-xs font-mono"
                placeholder="集号偏移量（如 -12 或 +24）"
                @update:model-value="rule.episode_offset = $event !== '' && $event != null ? Number($event) : 0"
              />
            </div>
            <div class="sm:col-span-8">
              <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（可选）" />
            </div>
          </template>

          <template v-else>
            <div class="sm:col-span-12">
              <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（如：去除推广字样）" />
            </div>
          </template>
        </div>
      </div>

      <div class="flex items-center justify-between pt-1">
        <Button variant="outline" size="sm" class="h-8 gap-1 text-xs" @click="addRule()">
          <Plus class="h-3.5 w-3.5" />
          新增一条规则
        </Button>
        <Button size="sm" class="h-8 gap-1 text-xs" :disabled="saving" @click="handleSave">
          <Loader2 v-if="saving" class="h-3.5 w-3.5 animate-spin" />
          <Save v-else class="h-3.5 w-3.5" />
          保存全部更改
        </Button>
      </div>
    </div>
  </div>
</template>
