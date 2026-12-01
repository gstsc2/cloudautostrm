<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import {
  ChevronLeft,
  ChevronRight,
  Lock,
  CheckCircle2,
  Bot,
  Send,
  ShieldCheck,
  Zap,
  FolderSync,
  Calendar,
} from 'lucide-vue-next'
import { SHOWCASE_TABS } from '../data/siteData'

const activeIndex = ref(0)
const progress = ref(0)
const paused = ref(false)
let timer: number | undefined

const activeTab = computed(() => SHOWCASE_TABS[activeIndex.value])

function selectTab(idx: number) {
  activeIndex.value = idx
  progress.value = 0
}

function prevTab() {
  selectTab((activeIndex.value - 1 + SHOWCASE_TABS.length) % SHOWCASE_TABS.length)
}

function nextTab() {
  selectTab((activeIndex.value + 1) % SHOWCASE_TABS.length)
}

onMounted(() => {
  timer = window.setInterval(() => {
    if (paused.value) return
    progress.value += 2
    if (progress.value >= 100) {
      nextTab()
    }
  }, 120)
})

onBeforeUnmount(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<template>
  <section id="showcase" class="relative mx-auto max-w-6xl scroll-mt-24 px-4 sm:px-6 lg:px-8">
    <!-- Pill Tabs -->
    <div class="mb-6 flex flex-wrap items-center justify-center gap-2">
      <button
        v-for="(tab, idx) in SHOWCASE_TABS"
        :key="tab.id"
        type="button"
        class="rounded-full px-4 py-2 text-xs font-medium transition-[transform,border-color,box-shadow] duration-200 sm:text-sm"
        :class="
          idx === activeIndex
            ? 'cinema-gold-btn font-semibold'
            : 't-subbox-alt t-body t-border border hover:border-emerald-600/35 hover:t-ink'
        "
        @click="selectTab(idx)"
      >
        {{ tab.label }}
      </button>
    </div>

    <!-- macOS Cinema Noir Window Mockup (Matches cloudautostrm's real UI) -->
    <div
      class="glass-card overflow-hidden rounded-3xl border border-[#fff5e0]/12"
      @mouseenter="paused = true"
      @mouseleave="paused = false"
    >
      <div class="flex items-center justify-between border-b border-white/[0.08] bg-[#141312]/95 px-4 py-3 sm:px-6">
        <div class="flex items-center gap-2">
          <span class="h-3 w-3 rounded-full bg-[#ff5f57]" />
          <span class="h-3 w-3 rounded-full bg-[#febc2e]" />
          <span class="h-3 w-3 rounded-full bg-[#28c840]" />
        </div>

        <div class="hidden items-center gap-2 rounded-full border border-[#fff5e0]/10 bg-black/35 px-4 py-1 text-xs font-mono text-[#d6d2c9] sm:flex">
          <Lock class="h-3 w-3 text-emerald-400" />
          <span>{{ activeTab.urlPath }}</span>
        </div>

        <div class="flex items-center gap-1.5">
          <button
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-full border border-white/10 bg-white/[0.04] text-[#d6d2c9] transition hover:border-[#e6bf73]/40 hover:text-white"
            aria-label="上一张"
            @click="prevTab"
          >
            <ChevronLeft class="h-4 w-4" />
          </button>
          <button
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-full border border-white/10 bg-white/[0.04] text-[#d6d2c9] transition hover:border-[#e6bf73]/40 hover:text-white"
            aria-label="下一张"
            @click="nextTab"
          >
            <ChevronRight class="h-4 w-4" />
          </button>
        </div>
      </div>

      <!-- Authentic cloudautostrm Warm Darkroom App Screen -->
      <div class="relative min-h-[370px] bg-gradient-to-br from-[#121110] via-[#0c0b0a] to-[#171411] p-5 sm:p-8">
        <!-- Tab 0: Dashboard & Calendar -->
        <div v-if="activeIndex === 0" class="space-y-5">
          <div class="flex flex-wrap items-center justify-between gap-3 rounded-full border border-[#fff5e0]/12 bg-[#1a1815]/95 px-4 py-2 shadow-md backdrop-blur-xl">
            <div class="flex items-center gap-2.5">
              <img src="/logo.png" alt="icon" class="h-6 w-6 rounded-lg" />
              <span class="text-xs font-semibold text-[#fffaf0]">cloudautostrm</span>
              <div class="hidden gap-1 pl-2 sm:flex">
                <span class="rounded-full bg-[#e6bf73]/18 px-2.5 py-0.5 text-[11px] font-medium text-[#f3d999]">追剧首页</span>
                <span class="rounded-full px-2.5 py-0.5 text-[11px] text-[#a19e97]">发现</span>
                <span class="rounded-full px-2.5 py-0.5 text-[11px] text-[#a19e97]">整理</span>
                <span class="rounded-full px-2.5 py-0.5 text-[11px] text-[#a19e97]">302 / STRM</span>
                <span class="rounded-full px-2.5 py-0.5 text-[11px] text-[#a19e97]">AI 助手</span>
              </div>
            </div>
            <div class="flex items-center gap-2">
              <span class="rounded-full border border-white/10 bg-white/[0.04] px-2.5 py-0.5 font-mono text-[10px] text-[#a19e97]">⌘ / 搜索</span>
              <span class="rounded-full border border-emerald-400/30 bg-emerald-500/15 px-2.5 py-0.5 text-[10px] text-emerald-300">健康 11/11</span>
            </div>
          </div>

          <div class="grid grid-cols-2 gap-3 sm:grid-cols-5">
            <div class="rounded-2xl border border-[#fff5e0]/8 bg-white/[0.03] p-3.5">
              <div class="text-[11px] text-[#a19e97]">活跃追剧</div>
              <div class="mt-1 text-xl font-bold text-[#fffaf0]">18</div>
              <div class="text-[10px] text-emerald-400">自动搜源启用 12</div>
            </div>
            <div class="rounded-2xl border border-[#fff5e0]/8 bg-white/[0.03] p-3.5">
              <div class="text-[11px] text-[#a19e97]">已生成 STRM</div>
              <div class="mt-1 text-xl font-bold text-[#f3d999]">2,480</div>
              <div class="text-[10px] text-[#a19e97]">本地占用 168 KB</div>
            </div>
            <div class="rounded-2xl border border-[#fff5e0]/8 bg-white/[0.03] p-3.5">
              <div class="text-[11px] text-[#a19e97]">今日 302 播放</div>
              <div class="mt-1 text-xl font-bold text-amber-300">94 次</div>
              <div class="text-[10px] text-emerald-400">缓存命中 96.8%</div>
            </div>
            <div class="rounded-2xl border border-[#fff5e0]/8 bg-white/[0.03] p-3.5">
              <div class="text-[11px] text-[#a19e97]">网盘总空间</div>
              <div class="mt-1 text-xl font-bold text-[#fffaf0]">74.1 TB</div>
              <div class="text-[10px] text-[#e6bf73]">3 账号健康在线</div>
            </div>
            <div class="col-span-2 rounded-2xl border border-[#fff5e0]/8 bg-white/[0.03] p-3.5 sm:col-span-1">
              <div class="text-[11px] text-[#a19e97]">24h 异常</div>
              <div class="mt-1 text-xl font-bold text-emerald-400">0</div>
              <div class="text-[10px] text-[#a19e97]">04:50 自动快照已完成</div>
            </div>
          </div>

          <div class="grid gap-4 lg:grid-cols-3">
            <div class="rounded-2xl border border-[#fff5e0]/8 bg-white/[0.025] p-4 lg:col-span-2">
              <div class="mb-3 flex items-center justify-between">
                <div class="flex items-center gap-2 text-xs font-semibold text-[#fffaf0]">
                  <Calendar class="h-3.5 w-3.5 text-[#e6bf73]" />
                  7 日横排追剧周历
                </div>
                <span class="text-[11px] text-[#a19e97]">自动追更 · 到点补齐</span>
              </div>
              <div class="grid grid-cols-2 gap-1.5 text-center text-[10px] sm:grid-cols-4 md:grid-cols-7">
                <div v-for="(day, i) in ['周一', '周二', '周三', '周四', '周五', '周六', '周日']" :key="day" class="rounded-xl border border-white/6 bg-black/30 p-2">
                  <div class="font-medium" :class="i === 2 ? 'text-[#f3d999]' : 'text-[#a19e97]'">{{ day }}</div>
                  <div class="mt-1.5 truncate rounded bg-[#e6bf73]/18 px-1 py-0.5 text-[9px] text-[#f3d999]">
                    {{ ['庆余年 S2', '凡人修仙', '国色芳华', '芙莉莲', '大奉打更人', '斗罗大陆II', '歌手2026'][i] }}
                  </div>
                  <div class="mt-1 text-[9px] text-emerald-400">E{{ 12 + i }}</div>
                </div>
              </div>
            </div>

            <div class="rounded-2xl border border-[#fff5e0]/8 bg-white/[0.025] p-4">
              <div class="mb-3 text-xs font-semibold text-[#fffaf0]">多网盘容量分布</div>
              <div class="flex h-2.5 w-full overflow-hidden rounded-full bg-white/10">
                <div class="w-[45%] bg-gradient-to-r from-[#eed08e] to-[#d7a64c]" />
                <div class="w-[33%] bg-gradient-to-r from-emerald-400 to-teal-500" />
                <div class="w-[22%] bg-gradient-to-r from-amber-500 to-orange-500" />
              </div>
              <div class="mt-3 space-y-1.5 text-[11px] text-[#d6d2c9]">
                <div class="flex justify-between"><span class="text-[#f3d999]">● 天翼云盘 (真302)</span><span>11.2 / 20 TB</span></div>
                <div class="flex justify-between"><span class="text-emerald-300">● 夸克网盘 (8M窗)</span><span>6.8 / 24 TB</span></div>
                <div class="flex justify-between"><span class="text-amber-300">● 115 网盘 (离线)</span><span>3.5 / 30 TB</span></div>
              </div>
            </div>
          </div>
        </div>

        <!-- Tab 1: Monitor Organize -->
        <div v-else-if="activeIndex === 1" class="space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 text-sm font-semibold text-[#fffaf0]">
              <FolderSync class="h-4 w-4 text-[#e6bf73]" />
              三阶识别流水线 · 监控整理任务预演（dry_run）
            </div>
            <span class="rounded-full border border-emerald-400/30 bg-emerald-500/10 px-3 py-1 text-[11px] text-emerald-300">
              硬保护：dry_run 零写入校验通过后才允许 apply
            </span>
          </div>

          <div class="grid gap-3 md:grid-cols-3">
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4">
              <div class="text-[11px] font-semibold uppercase tracking-wider text-[#f3d999]">Stage 1 · 规则清洗</div>
              <div class="mt-1.5 font-mono text-xs text-[#e5e2db]">【HDR压制组】庆余年.2024.S02E05.2160p.HEVC.mkv</div>
              <div class="mt-2 text-[11px] text-[#a19e97]">剥离压制组/编码噪声，抽取出季=02、集=05</div>
            </div>
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4">
              <div class="text-[11px] font-semibold uppercase tracking-wider text-emerald-300">Stage 2 · TMDB 检索</div>
              <div class="mt-1.5 text-xs font-medium text-[#fffaf0]">TMDB ID: 95490 · 庆余年 (2019)</div>
              <div class="mt-2 text-[11px] text-emerald-400">命中 identify_cache（90天 TTL）· 分类：电视剧/国产剧</div>
            </div>
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4">
              <div class="text-[11px] font-semibold uppercase tracking-wider text-amber-300">Stage 3 · 归档与后处理</div>
              <div class="mt-1.5 font-mono text-xs text-[#f3d999]">/媒体库/电视剧/国产剧/庆余年 (2019)/Season 02/庆余年.S02E05.mkv</div>
              <div class="mt-2 text-[11px] text-[#a19e97]">串联执行：strm → nfo → Emby 刷新 → 通知</div>
            </div>
          </div>

          <div class="rounded-2xl border border-white/8 bg-black/35 p-4 text-xs">
            <div class="mb-2 flex items-center justify-between text-[#a19e97]">
              <span>计划明细预览（作品×季组级归并 · 洗版策略 keep_best）</span>
              <span class="text-[#f3d999]">待确认 0 · 冲突 0 · 准备搬迁 12</span>
            </div>
            <div class="space-y-1.5 font-mono text-[11px]">
              <div class="flex items-center justify-between rounded-lg bg-white/[0.03] px-3 py-1.5">
                <span class="text-[#e5e2db]">E05 4K版本 (6.2 GB)</span>
                <span class="text-emerald-400">MOVE → Season 02/庆余年.S02E05.mkv</span>
              </div>
              <div class="flex items-center justify-between rounded-lg bg-white/[0.03] px-3 py-1.5">
                <span class="text-[#a19e97]">E05 1080p旧版 (1.4 GB)</span>
                <span class="text-amber-300">SKIPPED · 洗版淘汰（保留 4K 更高清版本）</span>
              </div>
            </div>
          </div>
        </div>

        <!-- Tab 2: /dl2/ & CAS -->
        <div v-else-if="activeIndex === 2" class="space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 text-sm font-semibold text-[#fffaf0]">
              <Zap class="h-4 w-4 text-[#e6bf73]" />
              自研纯 Python /dl2/ 引擎 & Native CAS 多源故障转移
            </div>
            <span class="rounded-full border border-[#e6bf73]/30 bg-[#e6bf73]/10 px-3 py-1 text-[11px] text-[#f3d999]">
              已彻底移除 84MB Go 二进制 · 纯 Python FastAPI 直驱
            </span>
          </div>

          <div class="grid gap-4 md:grid-cols-2">
            <div class="rounded-2xl border border-[#e6bf73]/25 bg-[#e6bf73]/[0.06] p-4">
              <div class="flex items-center justify-between">
                <span class="text-xs font-semibold text-[#f3d999]">5 盘真 302 直连（redirect 模式）</span>
                <span class="rounded bg-[#e6bf73]/20 px-2 py-0.5 font-mono text-[10px] text-[#f3d999]">HTTP 307</span>
              </div>
              <p class="mt-1.5 text-xs text-[#d6d2c9]">天翼 189 · 115 · 移动 139 · 123 云盘 · 阿里云盘</p>
              <div class="mt-3 space-y-1.5 text-[11px] text-[#d6d2c9]">
                <div>• 天翼实测：单流 <strong class="text-white">38 MB/s</strong> · 4 路并发 <strong class="text-white">108 MB/s</strong></div>
                <div>• 服务端直出 <code class="text-[#f3d999]">HEAD 200 OK</code> 消除 S3 GET-only 403</div>
                <div>• 天翼 &gt;950 MiB 自动回退 getFileInfo 获取直链</div>
              </div>
            </div>

            <div class="rounded-2xl border border-emerald-400/20 bg-emerald-500/[0.05] p-4">
              <div class="flex items-center justify-between">
                <span class="text-xs font-semibold text-emerald-200">3 盘满速流式反代（proxy 模式）</span>
                <span class="rounded bg-emerald-500/20 px-2 py-0.5 font-mono text-[10px] text-emerald-200">8 MiB Window</span>
              </div>
              <p class="mt-1.5 text-xs text-[#d6d2c9]">夸克网盘 · UC 网盘 · 光鸭云盘</p>
              <div class="mt-3 space-y-1.5 text-[11px] text-[#d6d2c9]">
                <div>• 8 MiB 有界 Range 窗口循环，绕过 CDN 100 KB/s 涓流限速</div>
                <div>• 片头 2 MiB + 片尾 1 MiB 内存快缓，拖动进度毫秒响应</div>
                <div>• 中途 401/403 无感续链，同盘备号故障自动切源</div>
              </div>
            </div>
          </div>

          <div class="break-all rounded-2xl border border-white/8 bg-black/45 p-3.5 font-mono text-[11px] text-[#d6d2c9]">
            <div class="text-emerald-400"># 示例 .strm 文件内容（仅 68 字节，本地零占盘）</div>
            <div class="mt-1 text-[#f3d999]">http://192.168.1.100:5115/dl2/189/媒体库/电影/外语电影/星际穿越 (2014)/星际穿越.mkv</div>
          </div>
        </div>

        <!-- Tab 3: AI Agent -->
        <div v-else-if="activeIndex === 3" class="space-y-4">
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-2 text-sm font-semibold text-[#fffaf0]">
              <Bot class="h-4 w-4 text-[#e6bf73]" />
              AI 智能体助手 · 24 项真实业务工具调用演示
            </div>
            <span class="rounded-full border border-emerald-400/30 bg-emerald-500/10 px-2.5 py-0.5 text-[11px] text-emerald-300">● Agent Ready</span>
          </div>

          <div class="space-y-3 rounded-2xl border border-white/8 bg-black/35 p-4 text-xs">
            <div class="flex justify-end">
              <div class="cinema-gold-btn rounded-2xl rounded-tr-sm px-4 py-2 font-medium">
                帮我巡检一下 STRM 和 Emby 有没有漂移，顺便把昨晚的待整理目录跑一下 dry_run 看看。
              </div>
            </div>

            <div class="flex items-start gap-3">
              <div class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-gradient-to-br from-[#eed08e] to-[#c9973e] text-[10px] font-bold text-[#141210]">
                AI
              </div>
              <div class="space-y-2">
                <div class="flex flex-wrap gap-1.5">
                  <span class="rounded-full border border-emerald-400/30 bg-emerald-500/10 px-2.5 py-0.5 font-mono text-[10px] text-emerald-300">✓ check_strm_and_emby_health (只读自动)</span>
                  <span class="rounded-full border border-[#e6bf73]/30 bg-[#e6bf73]/10 px-2.5 py-0.5 font-mono text-[10px] text-[#f3d999]">✓ run_monitor_organize_task(dry_run=true)</span>
                </div>
                <p class="leading-relaxed text-[#e5e2db]">
                  已完成巡检：当前 2,480 个 .strm 文件 100% 健康，Emby 11 个媒体库零漂移；监控整理任务预演命中 6 集新剧集，均已精准识别 TMDB 信息，无冲突项。
                </p>
                <div class="rounded-xl border border-amber-400/30 bg-amber-500/10 p-3">
                  <div class="flex items-center justify-between text-[11px] font-semibold text-amber-200">
                    <span>🛡️ 高危 / 写入审批卡片示例</span>
                    <span class="rounded bg-amber-400/20 px-1.5 py-0.5 text-[10px]">需人工确认</span>
                  </div>
                  <p class="mt-1 text-[11px] text-[#d6d2c9]">删除作品或「跨盘搬运并删源」强制弹出确认卡，须人工点击「批准执行」才落盘并记录审计日志。</p>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Tab 4: Telegram & 115 Magnet -->
        <div v-else-if="activeIndex === 4" class="space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 text-sm font-semibold text-[#fffaf0]">
              <Send class="h-4 w-4 text-[#e6bf73]" />
              Telegram Bot & MTProto 群组监听 + 115 磁力离线广告清洗
            </div>
            <span class="rounded-full border border-[#e6bf73]/30 bg-[#e6bf73]/10 px-3 py-1 text-[11px] text-[#f3d999]">
              内置 telethon 1.38.1 · Fernet 加密会话
            </span>
          </div>

          <div class="grid gap-4 md:grid-cols-2">
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4">
              <div class="text-xs font-semibold text-[#fffaf0]">1. TG 群组/频道秒抓入库</div>
              <div class="mt-2 space-y-2 text-[11px] text-[#d6d2c9]">
                <div class="rounded-lg bg-black/35 p-2.5">
                  <span class="text-[#f3d999]">[频道推送]</span> 发现新分享链接 <code class="text-emerald-300">pan.quark.cn/s/9a8f...</code>
                  <div class="mt-1 text-emerald-400">→ 自动匹配转存至「追剧任务」</div>
                </div>
                <div class="rounded-lg bg-black/35 p-2.5">
                  <span class="text-[#e6bf73]">[磁力订阅]</span> Prowlarr Torznab + DMHY RSS 命中 4K 合集
                  <div class="mt-1 text-emerald-400">→ info_hash 去重并提交 115 离线</div>
                </div>
              </div>
            </div>

            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4">
              <div class="text-xs font-semibold text-[#fffaf0]">2. 115 离线广告智能过滤（offline_ad_filter）</div>
              <div class="mt-2 space-y-1.5 font-mono text-[11px]">
                <div class="flex justify-between rounded bg-rose-500/10 px-2.5 py-1 text-rose-300">
                  <span>最新澳门赌场.mp4 (12 MB)</span><span>✕ 广告过滤移除</span>
                </div>
                <div class="flex justify-between rounded bg-rose-500/10 px-2.5 py-1 text-rose-300">
                  <span>扫码进群看新片.txt (2 KB)</span><span>✕ 推广文本移除</span>
                </div>
                <div class="flex justify-between rounded bg-emerald-500/10 px-2.5 py-1 text-emerald-300">
                  <span>正片.S01E01.mkv + .ass + .nfo</span><span>✓ 完整保留入库</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Tab 5: Three-way reconcile & selfcheck -->
        <div v-else class="space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 text-sm font-semibold text-[#fffaf0]">
              <ShieldCheck class="h-4 w-4 text-emerald-300" />
              三方差集对账 & 11 项系统一键只读自检
            </div>
            <span class="rounded-full border border-emerald-400/30 bg-emerald-500/10 px-3 py-1 text-[11px] text-emerald-300">
              总体健康 · 11 / 11 全部通过
            </span>
          </div>

          <div class="grid gap-3 sm:grid-cols-3">
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4 text-center">
              <div class="text-xs text-[#a19e97]">网盘 lsdir 缓存</div>
              <div class="mt-1 text-2xl font-bold text-[#fffaf0]">2,480</div>
              <div class="text-[11px] text-emerald-400">断点续扫 100% 同步</div>
            </div>
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4 text-center">
              <div class="text-xs text-[#a19e97]">本地磁盘 .strm</div>
              <div class="mt-1 text-2xl font-bold text-[#f3d999]">2,480</div>
              <div class="text-[11px] text-emerald-400">坏链 0 · 孤儿 0</div>
            </div>
            <div class="rounded-2xl border border-white/8 bg-white/[0.03] p-4 text-center">
              <div class="text-xs text-[#a19e97]">Emby 媒体库条目</div>
              <div class="mt-1 text-2xl font-bold text-amber-300">2,480</div>
              <div class="text-[11px] text-emerald-400">反向漂移差集 0</div>
            </div>
          </div>

          <div class="grid grid-cols-2 gap-2 text-[11px] sm:grid-cols-4">
            <div
              v-for="check in [
                '数据库完整性 OK',
                '12 表 Fernet 加密 OK',
                '账号与探针连通 OK',
                'STRM 前缀校验 OK',
                '命名冲突巡检 0',
                'OpenAPI 388 路由 OK',
                '四道 AST 门禁 OK',
                '04:50 自动备份 OK',
              ]"
              :key="check"
              class="flex items-center gap-1.5 rounded-xl border border-white/6 bg-white/[0.025] px-3 py-2 text-[#e5e2db]"
            >
              <CheckCircle2 class="h-3.5 w-3.5 shrink-0 text-emerald-400" />
              <span class="truncate">{{ check }}</span>
            </div>
          </div>
        </div>
      </div>

      <div class="h-0.5 w-full bg-white/[0.06]">
        <div
          class="h-full bg-gradient-to-r from-[#e6bf73] via-[#f3d999] to-emerald-400 transition-[width] duration-100"
          :style="{ width: `${progress}%` }"
        />
      </div>

      <div class="t-border t-subbox-alt grid gap-6 border-t p-6 sm:p-8 lg:grid-cols-12 lg:items-center">
        <div class="lg:col-span-6">
          <div class="mb-2 flex items-center gap-2.5">
            <span class="t-badge-accent rounded-full border px-2.5 py-0.5 text-[11px] font-semibold">
              {{ activeTab.category }}
            </span>
            <span class="t-muted font-mono text-xs font-medium">0{{ activeIndex + 1 }} / 0{{ SHOWCASE_TABS.length }}</span>
          </div>
          <h3 class="t-ink text-xl font-bold tracking-tight sm:text-2xl">{{ activeTab.title }}</h3>
          <p class="t-muted mt-2 text-sm leading-relaxed">{{ activeTab.description }}</p>
        </div>

        <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:col-span-6">
          <div
            v-for="item in activeTab.highlights"
            :key="item"
            class="t-subbox t-border t-body flex items-center gap-2.5 rounded-xl border px-3.5 py-2.5 text-xs font-medium"
          >
            <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
            <span>{{ item }}</span>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
