<script setup lang="ts">
import { ref, computed } from 'vue'
import {
  Bot,
  Send,
  Puzzle,
  CheckCircle2,
  ShieldCheck,
  ShieldAlert,
  Terminal,
  Copy,
  Check,
  Sparkles,
  Play,
  Wand2,
} from 'lucide-vue-next'
import { useSiteExperience } from '../composables/useSiteExperience'

const { playTick, playSwitch } = useSiteExperience()

type TabId = 'ai' | 'parser' | 'telegram' | 'plugin'
const activeTab = ref<TabId>('ai')
const copied = ref(false)

// ---- Tab 1: Interactive Vibe AI Console ----
const promptPresets = [
  {
    id: 'health',
    label: '巡检 302 与重整预览',
    prompt: '最近播放日志有报错吗？顺便对 /媒体库/电影 跑个重整预览。',
    tools: ['query_operation_logs(hours=24)', 'run_system_selfcheck()', 'library_repair_preview(dry_run=true)'],
    risk: 'read' as const,
    reply:
      '24h 播放与任务异常为 0 条，天翼真 302（26ms）与夸克 8 MiB 窗口探针均健康；库内重整预览发现 3 部电影缺年份括号（如 沙丘2 → 沙丘2 (2024)），无冲突。',
  },
  {
    id: 'cas',
    label: '夸克搬去天翼 + 秒传试算',
    prompt: '把夸克里 4K 原盘搬到天翼账号 #1，先试算一下能否零流量秒传？',
    tools: ['cas_rapid_dry_run(account_id=1)', 'library_migrate_preview(dst_drive="cloud189")'],
    risk: 'write' as const,
    reply:
      '已只读试算（file_created=false）：14 集中 9 集命中 cas_hash_cache（protocol 级秒传免上传），其余 5 集将走天翼 10 MiB 分片流直传并自动切 /dl2/189/。是否下发执行？',
  },
  {
    id: 'cleanup',
    label: '清理异常密文（高危演练）',
    prompt: '帮我扫出密钥失效的坏密文，并把无效记录安全清理掉。',
    tools: ['credentials_encryption_audit()', 'cleanup_undecryptable(dry_run=false)'],
    risk: 'danger' as const,
    reply:
      '发现 1 条已停用旧通知渠道存在异常密文（已标红）。由于涉及写删库操作，已自动锁定等待管理员点选下方「批准执行（前置先生成备份）」。',
  },
]

const selectedPromptId = ref(promptPresets[0].id)
const customPrompt = ref('')
const dangerApproved = ref(false)

const activeScenario = computed(
  () => promptPresets.find((p) => p.id === selectedPromptId.value) ?? promptPresets[0],
)

function selectPrompt(id: string) {
  selectedPromptId.value = id
  customPrompt.value = ''
  dangerApproved.value = false
  playTick(620)
}

function runCustomVibePrompt() {
  if (!customPrompt.value.trim()) return
  const q = customPrompt.value.toLowerCase()
  if (q.includes('删') || q.includes('清') || q.includes('clean')) {
    selectedPromptId.value = 'cleanup'
  } else if (q.includes('搬') || q.includes('秒传') || q.includes('cas') || q.includes('115')) {
    selectedPromptId.value = 'cas'
  } else {
    selectedPromptId.value = 'health'
  }
  dangerApproved.value = false
  playSwitch(true)
}

// ---- Tab 2: Live Filename -> STRM & NFO Vibe Parser ----
const parserSamples = [
  {
    id: 'anime',
    label: '日番生肉命名',
    raw: '[喵萌奶茶屋] 葬送的芙莉莲 - 28 [2160p][HEVC][简繁内封].mkv',
    cleaned: '葬送的芙莉莲 · S01E28 · 2160p HEVC',
    targetPath: '/媒体库/电视剧/日番/葬送的芙莉莲 (2023)/Season 01/葬送的芙莉莲.S01E28.mkv',
    strmUrl: 'http://<NAS_IP>:5115/dl2/189/电视剧/日番/葬送的芙莉莲 (2023)/Season 01/葬送的芙莉莲.S01E28.mkv',
    nfoTitle: '<episodedetails><title>第 28 集</title><season>1</season><episode>28</episode><uniqueid type="tmdb">209867</uniqueid></episodedetails>',
  },
  {
    id: 'variety',
    label: '综艺加更防撞',
    raw: '后会友期.20260815.第3期.沉浸版.下.1080p.mp4',
    cleaned: '后会友期 · 第3期 · 沉浸版 · 下 (per_file)',
    targetPath: '/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E03.第3期.沉浸版.下.mp4',
    strmUrl: 'http://<NAS_IP>:5115/dl2/quark/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E03.第3期.沉浸版.下.mp4',
    nfoTitle: '<episodedetails><title>第 3 期（沉浸版 下）</title><season>1</season><episode>3</episode></episodedetails>',
  },
  {
    id: 'movie',
    label: '4K HDR 原盘电影',
    raw: 'Dune.Part.Two.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.mkv',
    cleaned: '沙丘2 (2024) · TMDB #693134 · 2160p DV',
    targetPath: '/媒体库/电影/外语电影/沙丘2 (2024)/沙丘2 (2024).2160p.mkv',
    strmUrl: 'http://<NAS_IP>:5115/dl2/115/电影/外语电影/沙丘2 (2024)/沙丘2 (2024).2160p.mkv',
    nfoTitle: '<movie><title>沙丘2</title><year>2024</year><tmdbid>693134</tmdbid></movie>',
  },
]

const parserIdx = ref(0)
const activeParser = computed(() => parserSamples[parserIdx.value])

// ---- Tab 4: Plugin Sandbox Check ----
const pluginTestMode = ref<'safe' | 'blocked'>('safe')

const safePluginSnippet = `from app.extensions.base import BaseCasPlugin

class MyCustomNotifyPlugin(BaseCasPlugin):
    name = "自定义入库通知"
    version = "1.0.0"

    def task_after(self, context: dict) -> dict:
        # ✓ 仅允许安全上下文处理与合规 HTTP 外联
        return {"ok": True, "processed": len(context.get("items", []))}`

const dangerPluginSnippet = `import subprocess  # ✗ 触发第一层 AST 静态拦截

class BadPlugin(BaseCasPlugin):
    def task_after(self, context: dict) -> dict:
        subprocess.run(["rm", "-rf", "/tmp/x"])  # ✗ 拒绝加载
        return {"ok": True}`

const displayedPluginCode = computed(() =>
  pluginTestMode.value === 'safe' ? safePluginSnippet : dangerPluginSnippet,
)

async function copyCode(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 1800)
  } catch {
    // ignore clipboard errors
  }
}
</script>

<template>
  <section id="ai-agent" class="t-border theme-band-soft relative scroll-mt-20 overflow-hidden border-y py-24 lg:py-32">
    <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <div class="grid gap-12 lg:grid-cols-12 lg:items-center">
        <!-- Left Copy -->
        <div class="lg:col-span-5">
          <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
            <Sparkles class="t-accent-text h-3.5 w-3.5" />
            VIBE CODING · AI 智能体 · TG 抓链 · 插件沙盒
          </div>
          <h2 class="apple-display t-ink text-3xl sm:text-4xl lg:text-5xl">
            像 Vibe Coding 一样<br />
            <span class="apple-gradient-text">用自然语言与沙盒驱动片库</span>
          </h2>
          <p class="t-muted mt-4 text-sm leading-relaxed sm:text-base">
            懒得翻十几页菜单时，直接对话 AI 助手让它调 32 项真实工具；右边还能现场试玩「乱文件名秒拆 <code class="t-accent-text font-mono font-semibold">.strm</code> + NFO」以及自定义 Python 插件 AST 安全检查。
          </p>

          <div class="mt-7 space-y-3">
            <div class="liquid-glass-panel flex items-start gap-3 rounded-2xl p-4">
              <CheckCircle2 class="t-accent-text mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <div class="t-ink text-sm font-bold">AI 智能体 · 32 项业务工具 + 三档审批</div>
                <p class="t-muted mt-0.5 text-xs">支持 DeepSeek / OpenAI / 百炼 / Ollama。只读与预览自动直出，删除高危操作必须人工点批。</p>
              </div>
            </div>
            <div class="liquid-glass-panel flex items-start gap-3 rounded-2xl p-4">
              <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-teal-500" />
              <div>
                <div class="t-ink text-sm font-bold">Telegram Bot &amp; MTProto 个人号监控</div>
                <p class="t-muted mt-0.5 text-xs">Web 面板直接验证码/2FA 登录个人号，Fernet 加密保存会话，私密频道发链秒离线 + 清广告。</p>
              </div>
            </div>
            <div class="liquid-glass-panel flex items-start gap-3 rounded-2xl p-4">
              <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
              <div>
                <div class="t-ink text-sm font-bold">自定义插件 5 层防瘫痪护栏</div>
                <p class="t-muted mt-0.5 text-xs">AST 静态拦截危险调用、30s 线程池隔离、30 次/分限流、外联域名校验、5 次连续异常自动熔断。</p>
              </div>
            </div>
          </div>
        </div>

        <!-- Right Interactive Vibe Studio -->
        <div class="lg:col-span-7">
          <div class="liquid-glass-panel overflow-hidden rounded-3xl">
            <!-- Studio Tab Header -->
            <div class="t-subbox t-border flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3">
              <div class="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'ai' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'ai'; playTick(600)"
                >
                  <Bot class="h-3.5 w-3.5" />
                  Vibe AI 控制台
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'parser' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'parser'; playTick(640)"
                >
                  <Wand2 class="h-3.5 w-3.5" />
                  片名解析沙盒
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'telegram' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'telegram'; playTick(680)"
                >
                  <Send class="h-3.5 w-3.5" />
                  TG 与 115 去广告
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'plugin' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'plugin'; playTick(720)"
                >
                  <Puzzle class="h-3.5 w-3.5" />
                  Python 插件沙盒
                </button>
              </div>
              <span class="t-accent-text hidden items-center gap-1.5 font-mono text-[10px] font-semibold sm:inline-flex">
                <span class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
                INTERACTIVE SANDBOX
              </span>
            </div>

            <div class="min-h-[400px] p-5 sm:p-6">
              <!-- TAB 1: Interactive Vibe AI Console -->
              <div v-if="activeTab === 'ai'" class="space-y-4 text-xs">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="t-muted mr-1 font-mono text-[10px]">点选指令试运行:</span>
                  <button
                    v-for="p in promptPresets"
                    :key="p.id"
                    type="button"
                    class="rounded-full border px-2.5 py-1 text-[11px] font-medium transition"
                    :class="
                      selectedPromptId === p.id
                        ? 't-badge-accent font-semibold'
                        : 't-subbox-alt t-border t-body hover:border-emerald-500/40'
                    "
                    @click="selectPrompt(p.id)"
                  >
                    {{ p.label }}
                  </button>
                </div>

                <!-- Simulated Prompt Input -->
                <form class="t-subbox t-border flex items-center gap-2 rounded-2xl border px-3 py-2" @submit.prevent="runCustomVibePrompt">
                  <Terminal class="t-accent-text h-3.5 w-3.5 shrink-0" />
                  <input
                    v-model="customPrompt"
                    type="text"
                    placeholder="试输入一句指令，比如：把夸克电影搬去天翼秒传 / 清理坏密文..."
                    class="t-ink w-full bg-transparent text-xs placeholder:opacity-60 focus:outline-none"
                  />
                  <button
                    type="submit"
                    class="cinema-gold-btn inline-flex shrink-0 items-center gap-1 rounded-full px-3 py-1 text-[11px] font-semibold"
                  >
                    <Play class="h-3 w-3" />
                    执行
                  </button>
                </form>

                <div class="flex justify-end">
                  <div class="cinema-gold-btn max-w-[88%] rounded-2xl rounded-tr-sm px-4 py-2.5 font-medium">
                    {{ customPrompt.trim() ? customPrompt : activeScenario.prompt }}
                  </div>
                </div>

                <div class="flex items-start gap-3">
                  <div class="cinema-gold-btn flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[10px] font-bold">
                    AI
                  </div>
                  <div class="min-w-0 flex-1 space-y-2.5">
                    <div class="flex flex-wrap gap-1.5">
                      <span
                        v-for="tool in activeScenario.tools"
                        :key="tool"
                        class="t-badge-accent rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold"
                      >
                        ✓ {{ tool }}
                      </span>
                    </div>

                    <div class="vibe-terminal rounded-2xl p-4 font-mono text-[11px] leading-relaxed text-[#dfd9cd]">
                      <span class="text-emerald-400">agent@cloudautostrm:~$</span> {{ activeScenario.reply }}
                    </div>

                    <!-- Interactive Approval Card when Danger Prompt selected -->
                    <div
                      v-if="activeScenario.risk === 'danger'"
                      class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-rose-500/35 bg-rose-500/10 px-4 py-2.5 text-xs"
                    >
                      <span class="font-semibold text-rose-700 dark:text-rose-300">
                        {{ dangerApproved ? '✓ 已由管理员人工审批并留痕审计日志（模拟完成）' : '⚠️ 高危操作已暂停：需人工点选确认后执行' }}
                      </span>
                      <button
                        type="button"
                        class="rounded-full px-3 py-1 text-[11px] font-semibold text-white transition"
                        :class="dangerApproved ? 'bg-emerald-600' : 'bg-rose-600 hover:bg-rose-500'"
                        @click="dangerApproved = true; playSwitch(true)"
                      >
                        {{ dangerApproved ? '已批准' : '批准执行' }}
                      </button>
                    </div>
                  </div>
                </div>
              </div>

              <!-- TAB 2: Live Filename -> STRM & NFO Vibe Parser -->
              <div v-else-if="activeTab === 'parser'" class="space-y-4 text-xs">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="t-muted mr-1 text-[11px]">切换真实片源命名样本:</span>
                  <button
                    v-for="(s, idx) in parserSamples"
                    :key="s.id"
                    type="button"
                    class="rounded-full border px-3 py-1 text-[11px] font-medium transition"
                    :class="
                      parserIdx === idx
                        ? 'cinema-gold-btn border-transparent font-semibold'
                        : 't-subbox-alt t-border t-body hover:border-emerald-500/40'
                    "
                    @click="parserIdx = idx; playTick(640)"
                  >
                    {{ s.label }}
                  </button>
                </div>

                <div class="t-subbox t-border rounded-2xl border p-3.5">
                  <div class="t-muted text-[10px] font-semibold uppercase tracking-wider">RAW INPUT · 原始杂乱文件名</div>
                  <div class="t-ink mt-1 break-all font-mono text-xs font-bold">{{ activeParser.raw }}</div>
                </div>

                <div class="vibe-terminal space-y-2.5 rounded-2xl p-4 font-mono text-[11px] leading-relaxed">
                  <div>
                    <span class="text-[#a19e97]">[1] 规则/TMDB 三阶识别 → </span>
                    <span class="font-semibold text-emerald-400">{{ activeParser.cleaned }}</span>
                  </div>
                  <div class="break-all">
                    <span class="text-[#a19e97]">[2] 网盘归档目标路径 → </span>
                    <span class="text-[#f3d999]">{{ activeParser.targetPath }}</span>
                  </div>
                  <div class="break-all">
                    <span class="text-[#a19e97]">[3] 生成 .strm (1行) → </span>
                    <span class="text-sky-300">{{ activeParser.strmUrl }}</span>
                  </div>
                  <div class="break-all border-t border-white/10 pt-2">
                    <span class="text-[#a19e97]">[4] 本地兼容 NFO 侧载 → </span>
                    <span class="text-stone-300">{{ activeParser.nfoTitle }}</span>
                  </div>
                </div>
              </div>

              <!-- TAB 3: Telegram & 115 Magnet Ad Filter -->
              <div v-else-if="activeTab === 'telegram'" class="space-y-4 text-xs">
                <div class="grid gap-3 sm:grid-cols-2">
                  <div class="t-subbox t-border rounded-2xl border p-4">
                    <div class="font-bold text-amber-700 dark:text-[#f3d999]">Bot Webhook + 私聊直丢</div>
                    <p class="t-body mt-1.5 leading-relaxed">
                      管理员直接向 Bot 发送磁力链接或 8 大网盘分享链接，秒级创建转存或 115 离线任务；支持白名单群组与频道 <code class="t-accent-text font-semibold">channel_post</code>。
                    </p>
                  </div>
                  <div class="t-subbox t-border rounded-2xl border p-4">
                    <div class="t-accent-text font-bold">MTProto 个人号（telethon）</div>
                    <p class="t-body mt-1.5 leading-relaxed">
                      无需机器人进群！在 <code class="font-semibold text-amber-700 dark:text-[#f3d999]">/telegram</code> 页面通过手机号验证码/2FA 登录，会话经 Fernet 加密落库，勾选公开或私密频道即可实时监听。
                    </p>
                  </div>
                </div>

                <div class="t-subbox t-border rounded-2xl border p-4">
                  <div class="t-ink mb-2 flex items-center justify-between text-[11px] font-bold">
                    <span>磁力订阅源 + 115 离线广告过滤链路</span>
                    <span class="t-badge-accent rounded border px-2 py-0.5 font-mono text-[10px] font-semibold">v2.36.0+</span>
                  </div>
                  <div class="t-body flex flex-wrap items-center gap-2 text-[11px] font-medium">
                    <span class="t-subbox-alt t-border rounded-lg border px-2.5 py-1">Torznab / Magnet RSS / 聚影 / RE0</span>
                    <span>→</span>
                    <span class="t-subbox-alt t-border rounded-lg border px-2.5 py-1">info_hash 去重提交 115 离线</span>
                    <span>→</span>
                    <span class="t-subbox-alt t-border rounded-lg border px-2.5 py-1">自动清广告视频/推广 txt</span>
                    <span>→</span>
                    <span class="t-badge-accent rounded-lg border px-2.5 py-1 font-semibold">监控整理 + STRM</span>
                  </div>
                </div>
              </div>

              <!-- TAB 4: Python Plugin AST Sandbox -->
              <div v-else class="space-y-3 text-xs">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex gap-1.5">
                    <button
                      type="button"
                      class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-[11px] font-semibold transition"
                      :class="
                        pluginTestMode === 'safe'
                          ? 't-badge-accent'
                          : 't-subbox-alt t-border t-body'
                      "
                      @click="pluginTestMode = 'safe'; playTick(650)"
                    >
                      <ShieldCheck class="h-3.5 w-3.5" />
                      合规插件 · 干跑 PASS
                    </button>
                    <button
                      type="button"
                      class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-[11px] font-semibold transition"
                      :class="
                        pluginTestMode === 'blocked'
                          ? 'border-rose-500/40 bg-rose-500/14 text-rose-700 dark:text-rose-300'
                          : 't-subbox-alt t-border t-body'
                      "
                      @click="pluginTestMode = 'blocked'; playTick(420)"
                    >
                      <ShieldAlert class="h-3.5 w-3.5" />
                      高危代码 · AST 拦截演示
                    </button>
                  </div>

                  <button
                    type="button"
                    class="t-subbox-alt t-ink t-border inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] font-semibold transition hover:border-emerald-600/40"
                    @click="copyCode(displayedPluginCode)"
                  >
                    <Check v-if="copied" class="t-accent-text h-3 w-3" />
                    <Copy v-else class="h-3 w-3" />
                    {{ copied ? '已复制' : '复制' }}
                  </button>
                </div>

                <pre class="vibe-terminal overflow-x-auto rounded-2xl p-4 font-mono text-[11px] leading-relaxed text-[#f3d999]"><code>{{ displayedPluginCode }}</code></pre>

                <div
                  class="rounded-2xl border px-4 py-2.5 font-mono text-[11px]"
                  :class="
                    pluginTestMode === 'safe'
                      ? 't-badge-accent'
                      : 'border-rose-500/35 bg-rose-500/12 text-rose-700 dark:text-rose-300'
                  "
                >
                  {{
                    pluginTestMode === 'safe'
                      ? '✓ [AST Check] 0 violations · dry_run elapsed 18ms · Ready to enable'
                      : '✗ [AST BLOCKED] 拒绝上传：检测到禁止导入 subprocess 与高危外部命令执行'
                  }}
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
