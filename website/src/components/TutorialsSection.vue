<script setup lang="ts">
import { ref } from 'vue'
import { BookOpen, CheckCircle2, ChevronDown, AlertTriangle, Sparkles, Clock, Terminal } from 'lucide-vue-next'
import {
  ONBOARDING_STEPS,
  SINGLE_DRIVE_QUICKSTART,
  SCENARIO_PLAYBOOKS,
  REGEX_MAGIC_RULES,
  PITFALLS_FAQ,
  TROUBLESHOOTING_ROWS,
} from '../data/siteData'

const activeScenarioId = ref(SCENARIO_PLAYBOOKS[0].id)
const openFaqId = ref<string>('p1')

function toggleFaq(id: string) {
  openFaqId.value = openFaqId.value === id ? '' : id
}
</script>

<template>
  <section id="tutorials" class="t-border theme-band-soft relative scroll-mt-20 border-t py-24 backdrop-blur-[2px] lg:py-32">
    <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <div class="mx-auto max-w-3xl text-center">
        <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
          <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" />
          GETTING STARTED · 新手从零上手教程
        </div>
        <h2 class="apple-display t-ink text-3xl sm:text-5xl">
          15 分钟从安装到看片<br />
          <span class="apple-gradient-text">五个常见用法照着点就行</span>
        </h2>
        <p class="t-muted mt-4 text-base">
          把刚装好容器怎么点、网盘路径怎么填、五种常用玩法和 10 个容易踩的坑一次说透。
        </p>
      </div>

      <div class="mt-14">
        <div class="t-ink mb-6 flex items-center gap-2 text-sm font-bold">
          <BookOpen class="t-accent-text h-4 w-4" />
          一、刚装好先做这五步
        </div>
        <div class="grid gap-4 md:grid-cols-2 lg:grid-cols-5">
          <div
            v-for="step in ONBOARDING_STEPS"
            :key="step.num"
            class="glass-card glass-card-hover flex flex-col justify-between rounded-2xl p-5"
          >
            <div>
              <div class="flex items-center justify-between">
                <span class="t-muted font-mono text-2xl font-bold opacity-30">{{ step.num }}</span>
                <span class="t-badge-accent rounded-full border px-2.5 py-0.5 text-[10px] font-semibold">
                  {{ step.time }}
                </span>
              </div>
              <h3 class="t-ink mt-3 text-base font-bold">{{ step.title }}</h3>
              <p class="t-muted mt-2 text-xs leading-relaxed">{{ step.desc }}</p>
            </div>
            <ul class="t-border t-body mt-4 space-y-1.5 border-t pt-3 text-[11px]">
              <li v-for="c in step.checklist" :key="c" class="flex items-start gap-1.5">
                <CheckCircle2 class="t-accent-text mt-0.5 h-3 w-3 shrink-0" />
                <span>{{ c }}</span>
              </li>
            </ul>
          </div>
        </div>

        <!-- Single-Drive Minimal Quickstart Card -->
        <div class="glass-card mt-6 rounded-3xl border border-emerald-500/25 p-5 sm:p-6">
          <div class="flex flex-col justify-between gap-2 sm:flex-row sm:items-center">
            <div>
              <span class="t-badge-accent inline-flex rounded-full border px-2.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider">
                {{ SINGLE_DRIVE_QUICKSTART.badge }}
              </span>
              <h3 class="t-ink mt-2 text-base font-bold sm:text-lg">{{ SINGLE_DRIVE_QUICKSTART.title }}</h3>
            </div>
          </div>
          <p class="t-muted mt-2 text-xs leading-relaxed sm:text-[13px]">
            {{ SINGLE_DRIVE_QUICKSTART.summary }}
          </p>
          <div class="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div
              v-for="item in SINGLE_DRIVE_QUICKSTART.steps"
              :key="item.step"
              class="t-subbox t-border rounded-2xl border p-3.5"
            >
              <div class="flex items-center gap-2">
                <span class="cinema-gold-btn flex h-5 w-5 shrink-0 items-center justify-center rounded-full font-mono text-[11px] font-bold">
                  {{ item.step }}
                </span>
                <span class="t-ink text-xs font-bold">{{ item.title }}</span>
              </div>
              <p class="t-muted mt-2 text-[11px] leading-relaxed">{{ item.detail }}</p>
            </div>
          </div>
          <div class="t-subbox-alt t-border t-body mt-4 rounded-xl border px-3.5 py-2.5 text-[11px] leading-relaxed">
            <strong class="t-ink">💡 单盘可先跳过：</strong>{{ SINGLE_DRIVE_QUICKSTART.skipNote }}
          </div>
        </div>
      </div>

      <div class="mt-16">
        <div class="t-ink mb-6 flex items-center gap-2 text-sm font-bold">
          <Sparkles class="h-4 w-4 text-amber-600 dark:text-[#e6bf73]" />
          二、五个常见玩法（照着做就会）
        </div>

        <div class="grid gap-6 lg:grid-cols-12">
          <div class="space-y-2 lg:col-span-4">
            <button
              v-for="sc in SCENARIO_PLAYBOOKS"
              :key="sc.id"
              type="button"
              class="w-full rounded-2xl border p-4 text-left transition"
              :class="
                activeScenarioId === sc.id
                  ? 't-badge-accent shadow-md'
                  : 't-subbox-alt t-border hover:border-emerald-600/35'
              "
              @click="activeScenarioId = sc.id"
            >
              <div class="t-accent-text text-[11px] font-semibold">{{ sc.badge }}</div>
              <div class="t-ink mt-1 text-sm font-bold">{{ sc.title }}</div>
            </button>
          </div>

          <div class="lg:col-span-8">
            <template v-for="sc in SCENARIO_PLAYBOOKS" :key="sc.id">
              <div v-if="activeScenarioId === sc.id" class="glass-card h-full rounded-3xl p-6 sm:p-8">
                <div class="t-badge-accent inline-flex rounded-full border px-3 py-1 text-xs font-semibold">
                  {{ sc.badge }}
                </div>
                <h3 class="t-ink mt-3 text-xl font-bold sm:text-2xl">{{ sc.title }}</h3>
                <p class="t-muted mt-2 text-sm">{{ sc.subtitle }}</p>

                <div class="mt-6 space-y-3">
                  <div
                    v-for="(s, idx) in sc.steps"
                    :key="s"
                    class="t-subbox t-border flex items-start gap-3 rounded-2xl border p-4"
                  >
                    <span class="cinema-gold-btn flex h-6 w-6 shrink-0 items-center justify-center rounded-full font-mono text-xs font-bold">
                      {{ idx + 1 }}
                    </span>
                    <p class="t-body text-sm leading-relaxed">{{ s }}</p>
                  </div>
                </div>

                <div class="mt-6 rounded-2xl border border-amber-500/30 bg-amber-500/10 p-4 text-xs leading-relaxed text-amber-800 dark:text-[#f3d999]">
                  💡 <strong>实战技巧：</strong>{{ sc.tip }}
                </div>
              </div>
            </template>
          </div>
        </div>
      </div>

      <div class="mt-16 grid gap-6 lg:grid-cols-2">
        <div class="glass-card rounded-3xl p-6">
          <div class="t-ink flex items-center gap-2 text-sm font-bold">
            <Terminal class="t-accent-text h-4 w-4" />
            三、内置魔法规则速查（免写正则直接用）
          </div>
          <p class="t-muted mt-1.5 text-xs">
            在转存任务的 pattern 输入以下关键字且 replace 留空，即可一键套用官方智能重命名（未配正则但关联了 TMDB 时会自动走 Guessit 兜底）。
          </p>
          <div class="mt-4 space-y-2.5">
            <div
              v-for="rule in REGEX_MAGIC_RULES"
              :key="rule.key"
              class="t-subbox t-border rounded-xl border p-3"
            >
              <div class="flex items-center gap-2">
                <code class="t-badge-accent rounded border px-2 py-0.5 font-mono text-xs font-bold">{{ rule.key }}</code>
                <span class="t-ink text-xs font-bold">{{ rule.name }}</span>
              </div>
              <p class="t-muted mt-1 text-xs">{{ rule.desc }}</p>
            </div>
          </div>
        </div>

        <div class="glass-card rounded-3xl p-6">
          <div class="t-ink flex items-center gap-2 text-sm font-bold">
            <Clock class="t-accent-text h-4 w-4" />
            四、常用 Crontab 调度与反风控建议
          </div>
          <p class="t-muted mt-1.5 text-xs">
            资源不会每秒更新，严禁设置过密频率以免触发网盘风控。系统内置调度默认带错峰与随机抖动（jitter）：
          </p>
          <div class="t-border mt-4 overflow-hidden rounded-2xl border">
            <table class="w-full text-left text-xs">
              <thead class="t-subbox t-ink">
                <tr>
                  <th class="px-4 py-2.5 font-semibold">表达式</th>
                  <th class="px-4 py-2.5 font-semibold">含义与推荐用途</th>
                </tr>
              </thead>
              <tbody class="t-subbox-alt t-border t-body divide-y">
                <tr>
                  <td class="t-accent-text px-4 py-2.5 font-mono font-semibold">0 */2 * * *</td>
                  <td class="px-4 py-2.5">每 2 小时执行一次（追剧全局补集推荐）</td>
                </tr>
                <tr>
                  <td class="t-accent-text px-4 py-2.5 font-mono font-semibold">8,38 * * * *</td>
                  <td class="px-4 py-2.5">每小时第 8 / 38 分错峰执行（工作流推荐）</td>
                </tr>
                <tr>
                  <td class="t-accent-text px-4 py-2.5 font-mono font-semibold">0 8 * * *</td>
                  <td class="px-4 py-2.5">每天早上 08:00（每日网盘与资源站签到）</td>
                </tr>
                <tr>
                  <td class="t-accent-text px-4 py-2.5 font-mono font-semibold">50 4 * * *</td>
                  <td class="px-4 py-2.5">每天凌晨 04:50（系统自动快照备份默认时间）</td>
                </tr>
                <tr>
                  <td class="t-accent-text px-4 py-2.5 font-mono font-semibold">0 */6 * * *</td>
                  <td class="px-4 py-2.5">每 6 小时执行一次（TMDB 元数据缓存刷新）</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="t-subbox t-border t-body mt-4 rounded-xl border p-3 text-xs">
            提示：站内还自带 <strong class="t-ink">24h 调度日历（/scheduler）</strong>，当同一分钟内挤满 ≥3 个任务时会自动亮起黄色冲突告警，方便新手一键错峰。
          </div>
        </div>
      </div>

      <div class="mt-16">
        <div class="t-ink mb-6 flex items-center gap-2 text-sm font-bold">
          <AlertTriangle class="h-4 w-4 text-amber-600 dark:text-[#e6bf73]" />
          五、新用户必看避坑指南与常见问题（FAQ）
        </div>
        <div class="grid gap-3 md:grid-cols-2">
          <div
            v-for="item in PITFALLS_FAQ"
            :key="item.id"
            class="glass-card overflow-hidden rounded-2xl transition"
          >
            <button
              type="button"
              class="flex w-full items-center justify-between gap-3 p-4 text-left"
              @click="toggleFaq(item.id)"
            >
              <div class="flex items-center gap-2.5">
                <span class="t-badge-accent shrink-0 rounded-full border px-2.5 py-0.5 text-[10px] font-semibold">
                  {{ item.tag }}
                </span>
                <span class="t-ink text-sm font-semibold">{{ item.title }}</span>
              </div>
              <ChevronDown
                class="t-muted h-4 w-4 shrink-0 transition-transform duration-300"
                :class="openFaqId === item.id ? 't-accent-text rotate-180' : ''"
              />
            </button>
            <div
              v-if="openFaqId === item.id"
              class="t-border t-subbox t-body border-t px-4 py-3.5 text-xs leading-relaxed"
            >
              {{ item.content }}
            </div>
          </div>
        </div>
      </div>

      <div class="glass-card mt-16 rounded-3xl p-6">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="t-ink text-sm font-bold">六、故障速查与三步验证命令</div>
          <span class="rounded-full bg-[#0f1419] px-3 py-1 font-mono text-[11px] text-[#f3d999]">curl -s -o /dev/null -w "%{http_code}\n" -r 0-1023 http://&lt;IP&gt;:5115/dl2/189/&lt;path&gt;</span>
        </div>
        <div class="t-border mt-4 overflow-x-auto rounded-2xl border">
          <table class="w-full min-w-[600px] text-left text-xs">
            <thead class="t-subbox t-ink">
              <tr>
                <th class="px-4 py-2.5 font-semibold">常见现象</th>
                <th class="px-4 py-2.5 font-semibold">典型原因</th>
                <th class="px-4 py-2.5 font-semibold">快速排查动作</th>
              </tr>
            </thead>
            <tbody class="t-subbox-alt t-border t-body divide-y">
              <tr v-for="row in TROUBLESHOOTING_ROWS" :key="row.symptom">
                <td class="t-ink px-4 py-2.5 font-semibold">{{ row.symptom }}</td>
                <td class="t-muted px-4 py-2.5">{{ row.cause }}</td>
                <td class="t-accent-text px-4 py-2.5 font-medium">{{ row.action }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </section>
</template>
