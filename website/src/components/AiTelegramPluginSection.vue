<script setup lang="ts">
import { ref } from 'vue'
import { Bot, Send, Puzzle, CheckCircle2, ShieldCheck, Terminal, Copy, Check } from 'lucide-vue-next'

const activeTab = ref<'ai' | 'telegram' | 'plugin'>('ai')
const copied = ref(false)

const pluginCodeSnippet = `from app.extensions.base import BaseCasPlugin

class MyCustomNotifyPlugin(BaseCasPlugin):
    name = "自定义入库通知"
    version = "1.0.0"

    default_config = {
        "webhook_url": "",  # 接收通知的 Webhook 地址
        "api_token": "",    # 鉴权令牌（含 token 自动 Fernet 加密脱敏）
    }

    def task_after(self, context: dict) -> dict:
        # 5 层安全护栏：AST 静态拦截 / 30s 超时隔离 / 30次/分频控 / 外联校验 / 5次熔断
        return {"ok": True, "processed": len(context.get("items", []))}`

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
  <section id="ai-agent" class="t-border theme-band-soft relative scroll-mt-20 overflow-hidden border-y py-24 backdrop-blur-[2px] lg:py-32">
    <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <div class="grid gap-12 lg:grid-cols-12 lg:items-center">
        <div class="lg:col-span-5">
          <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
            <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" />
            AI AGENT · TELEGRAM · PLUGINS
          </div>
          <h2 class="apple-display t-ink text-3xl sm:text-4xl lg:text-5xl">
            AI 助手、TG 抓链<br />
            <span class="apple-gradient-text">还能自己写插件</span>
          </h2>
          <p class="t-muted mt-4 text-sm leading-relaxed sm:text-base">
            懒得点菜单时可以直接用自然语言让 AI 帮你跑巡检；习惯在 Telegram 蹲资源的，绑上 Bot 或个人号就能秒转存；有定制需求还可以传自己的 Python 脚本。
          </p>

          <div class="mt-7 space-y-3">
            <div class="glass-card flex items-start gap-3 rounded-2xl p-4">
              <CheckCircle2 class="t-accent-text mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <div class="t-ink text-sm font-bold">AI 智能体 · 24 项业务工具 + 三档审批</div>
                <p class="t-muted mt-0.5 text-xs">兼容 DeepSeek / OpenAI / 百炼 / Ollama。只读自动，常规写入可配，删库操作强制弹出人工确认卡片。</p>
              </div>
            </div>
            <div class="glass-card flex items-start gap-3 rounded-2xl p-4">
              <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-teal-500" />
              <div>
                <div class="t-ink text-sm font-bold">Telegram Bot &amp; MTProto 个人号监控</div>
                <p class="t-muted mt-0.5 text-xs">Web 面板直接验证码/2FA 登录个人号，勾选公开/私密群组实时抓磁力与 8 盘链接自动入库。</p>
              </div>
            </div>
            <div class="glass-card flex items-start gap-3 rounded-2xl p-4">
              <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
              <div>
                <div class="t-ink text-sm font-bold">自定义插件 5 层防瘫痪护栏</div>
                <p class="t-muted mt-0.5 text-xs">支持「下载模板 → 上传 → 在线干跑测试」，AST 拦截危险调用、30s 线程池超时与 5 次失败自动熔断。</p>
              </div>
            </div>
          </div>
        </div>

        <div class="lg:col-span-7">
          <div class="glass-card overflow-hidden rounded-3xl">
            <div class="t-subbox t-border flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3">
              <div class="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'ai' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'ai'"
                >
                  <Bot class="h-3.5 w-3.5" />
                  AI 智能体对话
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'telegram' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'telegram'"
                >
                  <Send class="h-3.5 w-3.5" />
                  TG 监控与 115 磁力
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-medium transition"
                  :class="activeTab === 'plugin' ? 'cinema-gold-btn font-semibold' : 't-body hover:t-subbox-alt'"
                  @click="activeTab = 'plugin'"
                >
                  <Puzzle class="h-3.5 w-3.5" />
                  自定义插件沙箱
                </button>
              </div>
              <span class="t-accent-text hidden items-center gap-1.5 font-mono text-[11px] font-semibold sm:inline-flex">
                <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                Live Spec
              </span>
            </div>

            <div class="min-h-[360px] p-5 sm:p-6">
              <div v-if="activeTab === 'ai'" class="space-y-4 text-xs">
                <div class="flex justify-end">
                  <div class="cinema-gold-btn max-w-[85%] rounded-2xl rounded-tr-sm px-4 py-2.5 font-medium">
                    最近播放日志有报错吗？帮我检查一下天翼和夸克账号，顺便对 `/媒体库/电影` 跑个重整预览。
                  </div>
                </div>
                <div class="flex items-start gap-3">
                  <div class="cinema-gold-btn flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[10px] font-bold">
                    AI
                  </div>
                  <div class="w-full space-y-2.5">
                    <div class="flex flex-wrap gap-1.5">
                      <span class="t-badge-accent rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold">✓ query_operation_logs</span>
                      <span class="t-badge-accent rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold">✓ run_system_selfcheck</span>
                      <span class="rounded-full border border-amber-500/30 bg-amber-500/12 px-2.5 py-0.5 font-mono text-[10px] font-semibold text-amber-700 dark:text-[#f3d999]">✓ library_repair_preview(dry_run=true)</span>
                    </div>
                    <div class="t-subbox t-border t-body rounded-2xl border p-4 leading-relaxed">
                      • 24h 播放与任务异常为 <strong class="t-accent-text">0 条</strong>，天翼真 302 与夸克 8 MiB 窗口探针均健康。<br />
                      • 库内重整预览发现 <strong class="t-ink">3 部电影</strong> 命名缺少年份括号（例如 <code class="t-subbox-alt t-accent-text rounded px-1 py-0.5 font-semibold">沙丘2 → 沙丘2 (2024)</code>），无同名冲突。是否需要我执行重整并同步刷新 `.strm`？
                    </div>
                    <div class="grid grid-cols-3 gap-2 pt-1 text-center text-[10px] font-semibold">
                      <div class="t-badge-accent rounded-lg border py-1.5">只读 · 自动执行</div>
                      <div class="rounded-lg border border-amber-500/30 bg-amber-500/12 py-1.5 text-amber-700 dark:text-[#f3d999]">写入 · 可配确认</div>
                      <div class="rounded-lg border border-rose-500/30 bg-rose-500/12 py-1.5 text-rose-600 dark:text-rose-300">删除 · 强制审批</div>
                    </div>
                  </div>
                </div>
              </div>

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

              <div v-else class="space-y-3">
                <div class="t-subbox t-border flex items-center justify-between rounded-xl border px-3.5 py-2">
                  <div class="t-body flex items-center gap-2 font-mono text-[11px] font-medium">
                    <Terminal class="t-accent-text h-3.5 w-3.5" />
                    data/custom_plugins/cas/my_notify.py
                  </div>
                  <button
                    type="button"
                    class="t-subbox-alt t-ink t-border inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-semibold transition hover:border-emerald-600/40"
                    @click="copyCode(pluginCodeSnippet)"
                  >
                    <Check v-if="copied" class="t-accent-text h-3 w-3" />
                    <Copy v-else class="h-3 w-3" />
                    {{ copied ? '已复制' : '复制模板' }}
                  </button>
                </div>

                <pre class="overflow-x-auto rounded-2xl bg-[#0f1419] p-4 font-mono text-[11px] leading-relaxed text-[#f3d999]"><code>{{ pluginCodeSnippet }}</code></pre>

                <div class="flex flex-wrap gap-2 text-[11px]">
                  <span class="t-subbox t-border t-body inline-flex items-center gap-1 rounded-full border px-2.5 py-1 font-medium">
                    <ShieldCheck class="t-accent-text h-3 w-3" />AST 禁 subprocess/eval/rmtree
                  </span>
                  <span class="t-subbox t-border t-body inline-flex items-center gap-1 rounded-full border px-2.5 py-1 font-medium">
                    30s 线程池隔离超时
                  </span>
                  <span class="t-subbox t-border t-body inline-flex items-center gap-1 rounded-full border px-2.5 py-1 font-medium">
                    5 次连续异常自动熔断
                  </span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
