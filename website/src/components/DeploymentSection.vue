<script setup lang="ts">
import { ref, computed } from 'vue'
import { Copy, Check, Download, Terminal, Server, HardDrive, ShieldAlert, Cpu, Compass } from 'lucide-vue-next'
import { DEPLOY_MODES } from '../data/siteData'
import { useSiteExperience } from '../composables/useSiteExperience'

const { playTick, playSwitch } = useSiteExperience()

const activeModeId = ref<'compose-sqlite' | 'docker-cli' | 'compose-mysql'>('compose-sqlite')
const webPort = ref('5115')
type MirrorSource = 'ghcr' | 'nju' | 'daocloud'
const mirrorSource = ref<MirrorSource>('ghcr')
const MIRROR_OPTIONS: { id: MirrorSource; label: string; host: string }[] = [
  { id: 'ghcr', label: '官方 GHCR', host: 'ghcr.io' },
  { id: 'nju', label: '南大加速', host: 'ghcr.nju.edu.cn' },
  { id: 'daocloud', label: 'DaoCloud', host: 'ghcr.m.daocloud.io' },
]
const copied = ref(false)

// 3-Question Scenario Prescriber State
const deviceType = ref<'fnos' | 'synology' | 'vps' | 'qnap'>('fnos')
const accessScope = ref<'lan' | 'wan'>('lan')
const embyPlacement = ref<'same' | 'remote'>('same')

const mountRoot = computed(() => {
  if (deviceType.value === 'synology') return '/volume1/docker/cloudautostrm'
  if (deviceType.value === 'fnos') return '/vol1/1000/docker/cloudautostrm'
  if (deviceType.value === 'qnap') return '/share/Container/cloudautostrm'
  return '/opt/cloudautostrm'
})

const activeMode = computed(() => DEPLOY_MODES.find((m) => m.id === activeModeId.value) ?? DEPLOY_MODES[0])

const renderedCode = computed(() => {
  let code = activeMode.value.code
  if (webPort.value !== '5115') {
    code = code
      .replace(/5115:5115/g, `${webPort.value}:5115`)
      .replace(/localhost:5115/g, `localhost:${webPort.value}`)
      .replace(/127\.0\.0\.1:5115/g, `127.0.0.1:${webPort.value}`)
  }
  const selectedMirror = MIRROR_OPTIONS.find((m) => m.id === mirrorSource.value)
  if (selectedMirror && selectedMirror.host !== 'ghcr.io') {
    code = code.replace(/ghcr\.io\/hufangchao123\/cloudautostrm:latest/g, `${selectedMirror.host}/hufangchao123/cloudautostrm:latest`)
  }
  // Inject user's chosen NAS directory prefix cleanly
  const root = mountRoot.value
  code = code
    .replace(/\.\/data:\/app\/backend\/data/g, `${root}/data:/app/backend/data`)
    .replace(/\.\/strm:\/strm/g, `${root}/strm:/strm`)
    .replace(/\$\(pwd\)\/data:\/app\/backend\/data/g, `${root}/data:/app/backend/data`)
    .replace(/\$\(pwd\)\/strm:\/strm/g, `${root}/strm:/strm`)
    .replace(/\.\/mysql-data:\/var\/lib\/mysql/g, `${root}/mysql-data:/var/lib/mysql`)
  return code
})

const tailoredChecklist = computed(() => {
  const tips: string[] = []
  if (deviceType.value === 'synology') {
    tips.push(`群晖 DSM：在 File Station 先建好 ${mountRoot.value}/data 与 /strm，Container Manager 给足读写权限。`)
  } else if (deviceType.value === 'fnos') {
    tips.push(`飞牛 fnOS：建议放 ${mountRoot.value}；如开启飞牛影视，把 ${mountRoot.value}/strm 一并授权给飞牛媒体库。`)
  } else if (deviceType.value === 'qnap') {
    tips.push(`威联通 / Unraid：先在宿主机创建好 ${mountRoot.value}/data 与 /strm 再启动，避免容器重启丢配置。`)
  } else {
    tips.push(`Linux / 1Panel VPS：可直接把 ${mountRoot.value}/strm 挂载进本机 Docker Emby，小容量系统盘也能塞上万部剧。`)
  }

  if (accessScope.value === 'wan') {
    tips.push(`公网外网访问：务必套 1Panel / Nginx HTTPS 反向代理并放行大流量头，升级镜像前绝对保留 data/secrets.json。`)
  } else {
    tips.push(`家里局域网观看：.strm 播放前缀可直接填 http://<宿主机局域网IP>:${webPort.value}，电视端延迟低至几十毫秒。`)
  }

  if (embyPlacement.value === 'remote') {
    tips.push(`Emby 在另一台机器：可通过 NFS/SMB 把 ${mountRoot.value}/strm 共享给 Emby，且播放前缀必须写云盘所在容器的局域网或域名地址（切忌填 127.0.0.1）。`)
  } else {
    tips.push(`Emby 与本容器同机：将 Emby 容器内也挂载同一份 ${mountRoot.value}/strm，即可 0 延迟扫出海报名片。`)
  }

  return tips
})

async function copyCode() {
  try {
    await navigator.clipboard.writeText(renderedCode.value)
    copied.value = true
    playSwitch(true)
    setTimeout(() => {
      copied.value = false
    }, 1800)
  } catch {
    // ignore
  }
}

function downloadConfig() {
  const filename = activeModeId.value === 'docker-cli' ? 'deploy-cloudautostrm.sh' : 'docker-compose.yml'
  const blob = new Blob([renderedCode.value], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
  playSwitch(true)
}
</script>

<template>
  <section id="deploy" class="relative scroll-mt-20 py-24 lg:py-32">
    <div class="mx-auto max-w-6xl px-4 sm:px-6 lg:px-8">
      <div class="mx-auto max-w-3xl text-center">
        <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
          <span class="h-1.5 w-1.5 rounded-full bg-emerald-600" />
          QUICK DEPLOYMENT · 场景化三步定制部署
        </div>
        <h2 class="apple-display t-ink text-3xl sm:text-5xl">
          按你的设备选好勾选<br />
          <span class="apple-gradient-text">直接下载 Compose 一键启动</span>
        </h2>
        <p class="t-muted mt-4 text-base">
          支持 x86_64 与 ARM64。点选下方你的机器、网络和 Emby 位置，配置路径和避坑清单会自动匹配好。
        </p>
      </div>

      <!-- 3-Question Scenario Prescriber -->
      <div class="glass-card mt-10 rounded-3xl p-5 sm:p-6">
        <div class="t-ink mb-4 flex items-center gap-2 text-xs font-bold uppercase tracking-wider">
          <Compass class="h-4 w-4 text-emerald-600" />
          场景处方器：按实际情况勾选这三项
        </div>

        <div class="grid gap-4 lg:grid-cols-3">
          <!-- Q1 Device -->
          <div class="t-subbox t-border rounded-2xl border p-3.5">
            <div class="t-muted mb-2 text-[11px] font-semibold">1. 你用什么机器跑？</div>
            <div class="flex flex-wrap gap-1.5">
              <button
                v-for="d in [
                  { id: 'fnos', label: '飞牛 fnOS' },
                  { id: 'synology', label: '群晖 DSM' },
                  { id: 'vps', label: '1Panel / Linux' },
                  { id: 'qnap', label: '威联通 / Unraid' },
                ]"
                :key="d.id"
                type="button"
                class="rounded-full px-3 py-1 text-xs font-medium transition"
                :class="deviceType === d.id ? 'cinema-gold-btn font-semibold' : 't-subbox-alt t-body t-border border hover:t-ink'"
                @click="deviceType = d.id as typeof deviceType; playTick(600)"
              >
                {{ d.label }}
              </button>
            </div>
          </div>

          <!-- Q2 Network -->
          <div class="t-subbox t-border rounded-2xl border p-3.5">
            <div class="t-muted mb-2 text-[11px] font-semibold">2. 在哪看片？</div>
            <div class="flex flex-wrap gap-1.5">
              <button
                v-for="n in [
                  { id: 'lan', label: '仅家里局域网' },
                  { id: 'wan', label: '要外网 / 手机远程看' },
                ]"
                :key="n.id"
                type="button"
                class="rounded-full px-3 py-1 text-xs font-medium transition"
                :class="accessScope === n.id ? 'cinema-gold-btn font-semibold' : 't-subbox-alt t-body t-border border hover:t-ink'"
                @click="accessScope = n.id as typeof accessScope; playTick(660)"
              >
                {{ n.label }}
              </button>
            </div>
          </div>

          <!-- Q3 Emby placement -->
          <div class="t-subbox t-border rounded-2xl border p-3.5">
            <div class="t-muted mb-2 text-[11px] font-semibold">3. Emby / 飞牛影视装在哪？</div>
            <div class="flex flex-wrap gap-1.5">
              <button
                v-for="e in [
                  { id: 'same', label: '跟它同一台机器' },
                  { id: 'remote', label: '装在另一台设备上' },
                ]"
                :key="e.id"
                type="button"
                class="rounded-full px-3 py-1 text-xs font-medium transition"
                :class="embyPlacement === e.id ? 'cinema-gold-btn font-semibold' : 't-subbox-alt t-body t-border border hover:t-ink'"
                @click="embyPlacement = e.id as typeof embyPlacement; playTick(720)"
              >
                {{ e.label }}
              </button>
            </div>
          </div>
        </div>

        <!-- Dynamic Tailored Notes -->
        <div class="mt-4 grid gap-2.5 sm:grid-cols-3">
          <div
            v-for="note in tailoredChecklist"
            :key="note"
            class="t-badge-accent rounded-xl border px-3.5 py-2.5 text-xs leading-relaxed font-medium"
          >
            ✓ {{ note }}
          </div>
        </div>
      </div>

      <!-- Deployment Mode & Port Bar -->
      <div class="mt-7 flex flex-col items-center justify-between gap-4 sm:flex-row">
        <div class="flex flex-wrap justify-center gap-2">
          <button
            v-for="mode in DEPLOY_MODES"
            :key="mode.id"
            type="button"
            class="inline-flex items-center gap-2 rounded-full px-4 py-2 text-xs font-medium transition sm:text-sm"
            :class="
              activeModeId === mode.id
                ? 'cinema-gold-btn font-semibold'
                : 't-subbox-alt t-body t-border border hover:border-emerald-600/40 hover:t-ink'
            "
            @click="activeModeId = mode.id as typeof activeModeId; playTick(620)"
          >
            <span>{{ mode.label }}</span>
            <span
              class="rounded-full px-2 py-0.5 text-[10px]"
              :class="activeModeId === mode.id ? 'bg-black/15' : 't-subbox t-muted'"
            >
              {{ mode.badge }}
            </span>
          </button>
        </div>

        <div class="t-subbox-alt t-border flex flex-wrap items-center gap-2 rounded-full border px-3 py-1.5 text-xs shadow-2xs">
          <span class="t-muted font-medium">端口:</span>
          <button
            type="button"
            class="rounded-full px-2.5 py-0.5 font-mono font-semibold transition"
            :class="webPort === '5115' ? 'cinema-gold-btn' : 't-muted hover:t-ink'"
            @click="webPort = '5115'"
          >
            5115
          </button>
          <button
            type="button"
            class="rounded-full px-2.5 py-0.5 font-mono font-semibold transition"
            :class="webPort === '5116' ? 'cinema-gold-btn' : 't-muted hover:t-ink'"
            @click="webPort = '5116'"
          >
            5116
          </button>
          <span class="t-border mx-1 h-3 w-px border-l" />
          <span class="t-muted font-medium">镜像源:</span>
          <button
            v-for="m in MIRROR_OPTIONS"
            :key="m.id"
            type="button"
            class="rounded-full px-2.5 py-0.5 font-semibold transition"
            :class="mirrorSource === m.id ? 'cinema-gold-btn' : 't-muted hover:t-ink'"
            :title="m.host"
            @click="mirrorSource = m.id; playSwitch()"
          >
            {{ m.label }}
          </button>
        </div>
      </div>

      <!-- Generated Compose / Script Box -->
      <div class="glass-card mt-5 overflow-hidden rounded-3xl">
        <div class="t-subbox t-border flex flex-wrap items-center justify-between gap-3 border-b px-5 py-3.5">
          <div>
            <div class="flex items-center gap-2">
              <Terminal class="t-accent-text h-4 w-4" />
              <span class="t-ink font-mono text-xs font-bold">{{ activeMode.filename }}</span>
              <span class="t-badge-accent rounded border px-2 py-0.5 font-mono text-[10px] font-semibold">
                挂载目录: {{ mountRoot }}
              </span>
            </div>
            <p class="t-muted mt-0.5 text-xs">{{ activeMode.summary }}</p>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <button
              type="button"
              class="t-subbox-alt t-ink t-border inline-flex items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-xs font-semibold transition hover:border-emerald-600/40"
              @click="downloadConfig"
            >
              <Download class="h-3.5 w-3.5 text-emerald-600" />
              {{ activeModeId === 'docker-cli' ? '下载 .sh 脚本' : '下载 docker-compose.yml' }}
            </button>

            <button
              type="button"
              class="cinema-gold-btn inline-flex items-center gap-1.5 rounded-full px-4 py-1.5 text-xs font-semibold"
              @click="copyCode"
            >
              <Check v-if="copied" class="h-3.5 w-3.5" />
              <Copy v-else class="h-3.5 w-3.5" />
              {{ copied ? '已复制配置' : '复制配置' }}
            </button>
          </div>
        </div>

        <pre class="overflow-x-auto bg-[#0f1419] p-5 font-mono text-xs leading-relaxed text-[#f3d999] sm:p-6"><code>{{ renderedCode }}</code></pre>

        <div class="t-subbox t-border grid gap-3 border-t p-4 sm:grid-cols-3 sm:p-5">
          <div
            v-for="tip in activeMode.tips"
            :key="tip"
            class="t-subbox-alt t-border t-body flex items-start gap-2 rounded-xl border p-3 text-xs"
          >
            <span class="t-badge-accent mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full border text-[10px] font-bold">i</span>
            <span>{{ tip }}</span>
          </div>
        </div>
      </div>

      <div class="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <div class="glass-card rounded-2xl p-5">
          <Server class="t-accent-text h-5 w-5" />
          <h3 class="t-ink mt-3 text-sm font-bold">5115 主服务端口</h3>
          <p class="t-muted mt-1.5 text-xs leading-relaxed">
            Web 管理台、REST API、以及 <code class="t-accent-text font-semibold">/dl/</code>、<code class="t-accent-text font-semibold">/dl2/</code> 播放与 <code class="t-accent-text font-semibold">/dav/</code> 只读 WebDAV 入口统一走此端口（宿主机端口冲突时可改映射如 5116:5115）。
          </p>
        </div>
        <div class="glass-card rounded-2xl p-5">
          <Cpu class="h-5 w-5 text-teal-600" />
          <h3 class="t-ink mt-3 text-sm font-bold">8097 反代端口（可选 · 可自定义）</h3>
          <p class="t-muted mt-1.5 text-xs leading-relaxed">
            仅当设置 <code class="font-semibold text-teal-600">REVERSE_PROXY_302_ENABLED=1</code> 开启 Emby/Jellyfin 外网 302 反代（保持内网 .strm 不变）时按需映射，端口号须与「反代设置」监听端口一致；默认关闭零开销，普通 STRM / WebDAV 无需映射。
          </p>
        </div>
        <div class="glass-card rounded-2xl p-5">
          <HardDrive class="h-5 w-5 text-amber-600" />
          <h3 class="t-ink mt-3 text-sm font-bold">./data 与 ./strm 挂载</h3>
          <p class="t-muted mt-1.5 text-xs leading-relaxed">
            <code class="font-semibold text-amber-600">/app/backend/data</code> 存库与主密钥；<code class="font-semibold text-amber-600">/strm</code> 存 .strm 与 NFO，需同时挂载给 Emby/Jellyfin 扫描。
          </p>
        </div>
        <div class="glass-card rounded-2xl p-5">
          <ShieldAlert class="h-5 w-5 text-rose-600" />
          <h3 class="t-ink mt-3 text-sm font-bold">新用户安全防线</h3>
          <p class="t-muted mt-1.5 text-xs leading-relaxed">
            公网映射建议前置 Nginx/1Panel HTTPS 反代与强密码；升级镜像切勿删除 <code class="font-semibold text-rose-600">data/secrets.json</code>。
          </p>
        </div>
      </div>
    </div>
  </section>
</template>
