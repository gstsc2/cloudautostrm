<script setup lang="ts">
import { ref } from 'vue'
import { History, Sliders, ChevronDown } from 'lucide-vue-next'

const showAllVersions = ref(false)

const releases = [
  {
    version: 'v2.37.0',
    tag: '115 上传与误删防线',
    title: '纯 Python 115 原生上传器 + 115/阿里真实移动核验 + STRM 子集禁删保护 + 图片 sidecar 清理',
    highlights: [
      'D-37：新增纯 Python 115 原生上传器（ECDH P-224 + AES-128-CBC + 纯 Python LZ4 4.0 秒传 + OSS 分片回调），跨盘搬运/同步支持 115 目标',
      'D-43 / D-41 / D-42：实现 115/阿里云盘真实文件移动与目标 ls_dir 落地核验；/strm/sync 指定 account_ids 子集时精准隔离防跨账号误删，删孤儿同步清空残余剧集海报',
      'D-40 / D-44：修复路径先验把「未分类」目录当强信号锁死问题；回收站清理对不支持接口清空的网盘（如 115）明示跳过原因；受影响回归 86 passed / 0 failed',
    ],
  },
  {
    version: 'v2.36.7',
    tag: '扫码轮询加固',
    title: '扫码登录串行退避轮询 + 115 短超时缓存 + UC TV 扫码等待态修复',
    highlights: [
      'D-32：扫码轮询由固定 setInterval 改为带代际令牌的串行 setTimeout + 指数退避重试，115 上游超时降至 3.5s 并新增 ?wait=0 状态缓存',
      'D-33 / D-34：未完成扫码直接点保存先做中文引导拦截；UC TV 扫码首轮 HTTP 400 errno 11003 正确识别为等待确认，不再误报错误',
      'OpenAPI 保持 388 路由，新增 3 条回归单测且全部 4 道静态门禁全绿',
    ],
  },
  {
    version: 'v2.36.5 ~ v2.36.6',
    tag: '全绿收口与防错',
    title: '649 条全量测试 0 失败 + CAS 跨账号 MD5/128KiB 校验 + 50 万目录分片续扫',
    highlights: [
      'CAS 跨账号落盘取消宽松复用，强制核对 MD5 且试算支持前 128 KiB 抽样验真；全量扫盘未完成禁止删孤儿 .strm',
      '超大网盘支持按 10,000 目录分片断点续扫（最高 50 万目录），显式点名搜索源支持「仍要强制尝试」',
      '修复 RE0 签到兼容读取并消除并发测试多线程 Session 偶发竞态，全量 pytest 649 passed / 0 failed',
    ],
  },
  {
    version: 'v2.36.0 ~ v2.36.4',
    tag: '更多片源与首扫',
    title: '115 磁力订阅 + 离线去广告 + TG 监控 + 聚影/RE0 + 搜索短路与大盘防风控',
    highlights: [
      '新增 Torznab / Magnet RSS 磁力订阅源 + 聚影/RE0/HDHive 每日 08:17 自动签到 + 搜索源 drive_scopes 零请求短路',
      '独立 /telegram 页面支持 Bot 与 telethon MTProto 个人号验证码/2FA 登录勾选群组频道实时抓链',
      '大盘首次全扫并发闸门（默认 2）+ 115 保守速率（0.5 req/s）+ 每 20 目录原子 Checkpoint 断点续扫',
    ],
  },
  {
    version: 'v2.33.0 ~ v2.35.1',
    tag: '纯 Python 提速',
    title: '删掉 84MB Go dl302 + 夸克/UC 8 MiB 满速流 + 12 表 Fernet 加密 + 4 道 AST 门禁',
    highlights: [
      '彻底移除闭源 Go /app/dl302，精简为 Uvicorn + Nginx 双进程；夸克/UC/光鸭自动切片为 8 MiB 有界窗口流 + 备号自动切源',
      '全 10 大网盘默认启用 Fernet 落库加密，支持「一键加密存量明文」与坏密文一键安全清理',
      '自定义插件支持在线干跑测试 + 近 20 条日志查看，全仓 4 道静态 AST 门禁常驻校验',
    ],
  },
  {
    version: 'v2.29.0 ~ v2.32.0',
    tag: 'AI 与 CAS 底座',
    title: 'AI 智能体助手（24 工具）+ 自研 /dl2/ 8 盘播放 + Native CAS 秒传引擎',
    highlights: [
      '内置 AI 智能体助手（/agent + 悬浮抽屉），支持 24 项业务工具与只读/写入/删除三档安全审批',
      '打通天翼/115/移动/123/阿里云盘 5 盘真 302 与夸克/UC/光鸭 3 盘流式反代，支持 4 盘手机号短信登录',
      '上线纯 Python 单遍流式多哈希 Native CAS 引擎与自定义插件 5 层防瘫痪护栏',
    ],
  },
]

const envVars = [
  { name: 'TZ', def: 'Asia/Shanghai', desc: '容器与 Cron 调度时区，直接决定定时任务与日志时间戳' },
  { name: 'DB_DRIVER', def: 'sqlite', desc: '数据库驱动，可选 sqlite 或 mysql（大库推荐 mysql）' },
  { name: 'DRIVE_CREDENTIALS_ENCRYPT_ALL', def: '1', desc: 'v2.33 起默认 1，全 10 盘凭据 Fernet 密文落库并兼容旧明文' },
  { name: 'DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY', def: '2', desc: '跨账号全局扫盘最大并发闸门，防大盘首扫压垮网盘接口' },
  { name: 'REVERSE_PROXY_302_ENABLED', def: '0', desc: '是否启用可选纯 Python Emby/Jellyfin 播放器反代 302 插件' },
  { name: 'SOFT_DELETE_KEEP_DAYS', def: '30', desc: '天翼等永久删除网盘软删除隔离区 /_回收/ 保留天数' },
]
</script>

<template>
  <section id="changelog" class="t-border relative scroll-mt-20 border-t py-20 lg:py-28">
    <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <div class="grid gap-10 lg:grid-cols-12">
        <div class="lg:col-span-7">
          <div class="mb-6 flex items-center justify-between gap-4">
            <div>
              <div class="t-accent-text inline-flex items-center gap-2 text-xs font-bold uppercase tracking-wider">
                <History class="h-4 w-4" />
                CHANGELOG · 最近几个版本改了什么
              </div>
              <h2 class="t-ink mt-2 text-2xl font-bold tracking-tight sm:text-3xl">
                更新记录（最新 v2.37.0）
              </h2>
            </div>
            <button
              type="button"
              class="t-subbox-alt t-ink t-border inline-flex shrink-0 items-center gap-1 rounded-full border px-3.5 py-1.5 text-xs font-semibold shadow-2xs transition hover:border-emerald-600/40"
              @click="showAllVersions = !showAllVersions"
            >
              {{ showAllVersions ? '收起早期里程碑' : '展开全部里程碑' }}
              <ChevronDown class="h-3.5 w-3.5 transition-transform" :class="showAllVersions ? 'rotate-180' : ''" />
            </button>
          </div>

          <div class="space-y-3">
            <div
              v-for="(rel, idx) in showAllVersions ? releases : releases.slice(0, 3)"
              :key="rel.version"
              class="glass-card rounded-2xl p-5"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2.5">
                  <span
                    class="rounded-full px-2.5 py-0.5 font-mono text-xs font-semibold"
                    :class="idx === 0 ? 'cinema-gold-btn' : 't-subbox t-ink t-border border'"
                  >
                    {{ rel.version }}
                  </span>
                  <span class="t-muted text-xs font-medium">{{ rel.tag }}</span>
                </div>
              </div>
              <h3 class="t-ink mt-2 text-sm font-bold">{{ rel.title }}</h3>
              <ul class="t-body mt-2.5 space-y-1 text-xs leading-relaxed">
                <li v-for="h in rel.highlights" :key="h" class="flex items-start gap-2">
                  <span class="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
                  <span>{{ h }}</span>
                </li>
              </ul>
            </div>
          </div>
        </div>

        <div class="lg:col-span-5">
          <div class="mb-6">
            <div class="inline-flex items-center gap-2 text-xs font-bold uppercase tracking-wider text-amber-600 dark:text-[#e6bf73]">
              <Sliders class="h-4 w-4" />
              ENV REFERENCE · 常用环境变量速查
            </div>
            <h2 class="t-ink mt-2 text-2xl font-bold tracking-tight sm:text-3xl">
              核心调优参数
            </h2>
          </div>

          <div class="glass-card overflow-hidden rounded-2xl">
            <div class="t-border divide-y">
              <div v-for="env in envVars" :key="env.name" class="p-4">
                <div class="flex items-center justify-between gap-2">
                  <code class="t-ink font-mono text-xs font-bold">{{ env.name }}</code>
                  <span class="t-badge-accent rounded border px-2 py-0.5 font-mono text-[10px] font-semibold">
                    默认: {{ env.def }}
                  </span>
                </div>
                <p class="t-muted mt-1.5 text-xs leading-relaxed">{{ env.desc }}</p>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
