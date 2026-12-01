<script setup lang="ts">
import { computed, onMounted, reactive } from 'vue'
import { ArrowDown, ArrowUp, FolderTree, Loader2, Plus, RefreshCw, Save, Trash2 } from 'lucide-vue-next'

import { fetchCategoryRules, saveCategoryRules } from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { joinList, splitList } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type { CategoryMediaType, CategoryRuleItem, CategoryRuleMatch } from '@/types/monitorOrganize'

type EditableRule = {
  name: string
  target: string
  genreIds: string
  languages: string
  countries: string
}

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const rules = reactive({
  loading: false,
  saving: false,
  movie: [] as EditableRule[],
  tv: [] as EditableRule[],
})

function ruleToEditable(rule: CategoryRuleItem): EditableRule {
  const match = rule.match || {}
  return {
    name: rule.name || '',
    target: rule.target || '',
    genreIds: joinList(match.genre_ids),
    languages: joinList(match.original_language),
    countries: joinList(match.origin_country),
  }
}

function editableToRule(row: EditableRule): CategoryRuleItem {
  const match: CategoryRuleMatch = {}
  const genreIds = splitList(row.genreIds)
    .map((item) => Number(item))
    .filter((item) => Number.isFinite(item))
  if (genreIds.length) match.genre_ids = genreIds
  const languages = splitList(row.languages)
  if (languages.length) match.original_language = languages
  const countries = splitList(row.countries)
  if (countries.length) match.origin_country = countries
  return { name: row.name.trim(), target: row.target.trim(), match }
}

async function loadRules() {
  rules.loading = true
  try {
    const data = await fetchCategoryRules()
    rules.movie = (data.movie || []).map(ruleToEditable)
    rules.tv = (data.tv || []).map(ruleToEditable)
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载分类规则失败'))
  } finally {
    rules.loading = false
  }
}

function ruleList(mediaType: CategoryMediaType) {
  return mediaType === 'movie' ? rules.movie : rules.tv
}

function addRule(mediaType: CategoryMediaType) {
  ruleList(mediaType).push({ name: '', target: '', genreIds: '', languages: '', countries: '' })
}

function removeRule(mediaType: CategoryMediaType, index: number) {
  ruleList(mediaType).splice(index, 1)
}

function moveRule(mediaType: CategoryMediaType, index: number, delta: number) {
  const list = ruleList(mediaType)
  const next = index + delta
  if (next < 0 || next >= list.length) return
  const [item] = list.splice(index, 1)
  list.splice(next, 0, item)
}

async function saveRules() {
  for (const [mediaType, list] of [
    ['movie', rules.movie],
    ['tv', rules.tv],
  ] as const) {
    const label = mediaType === 'movie' ? '电影' : '剧集'
    if (!list.length) {
      toast.error(`${label}规则至少要留一条兜底规则`)
      return
    }
    const invalid = list.findIndex((item) => !item.name.trim())
    if (invalid >= 0) {
      toast.error(`${label}第 ${invalid + 1} 条规则缺少名称`)
      return
    }
    const last = list[list.length - 1]
    if (splitList(last.genreIds).length || splitList(last.languages).length || splitList(last.countries).length) {
      toast.info(`${label}最后一条建议做成兜底规则（三个条件都留空），否则未命中的作品会无分类可用`)
    }
  }

  rules.saving = true
  try {
    const data = await saveCategoryRules({
      movie: rules.movie.map(editableToRule),
      tv: rules.tv.map(editableToRule),
    })
    rules.movie = (data.movie || []).map(ruleToEditable)
    rules.tv = (data.tv || []).map(ruleToEditable)
    toast.success('分类规则已保存')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存分类规则失败'))
  } finally {
    rules.saving = false
  }
}

onMounted(() => {
  void loadRules()
})
</script>

<template>
  <div class="space-y-4">
    <div class="space-y-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-3 text-xs text-[hsl(var(--muted-foreground))]">
      <div>规则按顺序匹配，第一条命中即生效；条件之间是「与」关系，同一条件的多个值是「或」关系（逗号分隔）。</div>
      <div>三个条件都留空即兜底规则，必然命中——每种类型最后一条必须是兜底规则，否则未命中的作品无分类可用。</div>
      <div>「目标路径」是相对整理任务的目标根目录的多段路径，例如：电影/外语电影、电视剧/韩剧。</div>
    </div>

    <div v-if="rules.loading" class="space-y-2">
      <Skeleton class="h-24 w-full" />
      <Skeleton class="h-24 w-full" />
    </div>

    <template v-else>
      <section
        v-for="group in [
          { key: 'movie' as const, title: '电影分类规则（movie）', namePlaceholder: '动画电影', targetPlaceholder: '电影/动画电影', genrePlaceholder: '16,99', langPlaceholder: 'zh,cn', countryPlaceholder: 'CN,HK,TW' },
          { key: 'tv' as const, title: '剧集分类规则（tv）', namePlaceholder: '韩剧', targetPlaceholder: '电视剧/韩剧', genrePlaceholder: '16,10762', langPlaceholder: 'ko', countryPlaceholder: 'KR' },
        ]"
        :key="group.key"
        class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]"
      >
        <header class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border))] px-4 py-2.5">
          <div class="flex items-center gap-2 text-sm font-semibold">
            <FolderTree class="h-4 w-4 text-[hsl(var(--primary))]" />
            {{ group.title }}
          </div>
          <Button variant="outline" size="sm" :disabled="!canWrite" @click="addRule(group.key)">
            <Plus class="mr-1 h-3.5 w-3.5" />
            新增规则
          </Button>
        </header>

        <div class="overflow-x-auto">
          <table class="mp-table-lg w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="w-12 px-3 py-2 font-medium">#</th>
                <th class="px-3 py-2 font-medium">名称</th>
                <th class="px-3 py-2 font-medium">目标路径</th>
                <th class="px-3 py-2 font-medium">genre_ids</th>
                <th class="px-3 py-2 font-medium">original_language</th>
                <th class="px-3 py-2 font-medium">origin_country</th>
                <th class="w-56 px-3 py-2 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!ruleList(group.key).length">
                <td colspan="7" class="px-3 py-8 text-center text-[hsl(var(--muted-foreground))]">
                  还没有规则，点「新增规则」加一条兜底规则（三个条件留空）
                </td>
              </tr>
              <tr
                v-for="(row, index) in ruleList(group.key)"
                :key="`${group.key}-${index}`"
                class="border-t border-[hsl(var(--border))]"
              >
                <td class="px-3 py-1.5 text-[hsl(var(--muted-foreground))]">{{ index + 1 }}</td>
                <td class="px-3 py-1.5">
                  <input v-model="row.name" class="field-input h-8 text-xs" :disabled="!canWrite" :placeholder="group.namePlaceholder" />
                </td>
                <td class="px-3 py-1.5">
                  <input v-model="row.target" class="field-input h-8 text-xs" :disabled="!canWrite" :placeholder="group.targetPlaceholder" />
                </td>
                <td class="px-3 py-1.5">
                  <input v-model="row.genreIds" class="field-input h-8 text-xs" :disabled="!canWrite" :placeholder="group.genrePlaceholder" />
                </td>
                <td class="px-3 py-1.5">
                  <input v-model="row.languages" class="field-input h-8 text-xs" :disabled="!canWrite" :placeholder="group.langPlaceholder" />
                </td>
                <td class="px-3 py-1.5">
                  <input v-model="row.countries" class="field-input h-8 text-xs" :disabled="!canWrite" :placeholder="group.countryPlaceholder" />
                </td>
                <td class="px-3 py-1.5">
                  <div class="flex items-center justify-end gap-1">
                    <Button
                      variant="ghost"
                      size="sm"
                      :disabled="!canWrite || index === 0"
                      @click="moveRule(group.key, index, -1)"
                    >
                      <ArrowUp class="h-3.5 w-3.5" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      :disabled="!canWrite || index === ruleList(group.key).length - 1"
                      @click="moveRule(group.key, index, 1)"
                    >
                      <ArrowDown class="h-3.5 w-3.5" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      class="text-[hsl(var(--destructive))]"
                      :disabled="!canWrite"
                      @click="removeRule(group.key, index)"
                    >
                      <Trash2 class="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <div class="flex flex-wrap items-center justify-end gap-2">
        <Button variant="outline" size="sm" :disabled="rules.loading" @click="loadRules">
          <RefreshCw class="mr-1 h-4 w-4" :class="rules.loading ? 'animate-spin' : ''" />
          重新加载
        </Button>
        <Button size="sm" :disabled="!canWrite || rules.saving" @click="saveRules">
          <Loader2 v-if="rules.saving" class="mr-1 h-4 w-4 animate-spin" />
          <Save v-else class="mr-1 h-4 w-4" />
          保存全部规则（整体覆盖）
        </Button>
      </div>
    </template>
  </div>
</template>
