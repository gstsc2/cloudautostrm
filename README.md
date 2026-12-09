<div align="center">

<img src="docs/images/logo.png" alt="cloudautostrm logo" width="92" />

# cloudautostrm

**10 大网盘自动追剧 · 云盘/本地监控整理 · 纯 Python `/dl2/` 真 302 与 8M 反代 · 原生 CAS 秒传 · STRM / NFO 刮削 · AI 智能体 · Telegram 抓链**

[![Version](https://img.shields.io/badge/Version-v2.60.2-15803d?style=flat-square)](./CHANGELOG.md)
[![License](https://img.shields.io/badge/License-AGPL--3.0-b45309?style=flat-square)](./LICENSE)
[![Python](https://img.shields.io/badge/Runtime-100%25%20Pure%20Python%20%2B%20Vue3-0f766e?style=flat-square)](./Dockerfile)
[![Official Site & Wiki](https://img.shields.io/badge/Official%20Wiki-hfchfc.top-111315?style=flat-square&logo=googlechrome&logoColor=white)](https://www.hfchfc.top/)
[![Telegram Group](https://img.shields.io/badge/Telegram-%E4%BA%A4%E6%B5%81%E7%BE%A4%20%40cloudautostrm-229ED9?style=flat-square&logo=telegram&logoColor=white)](https://t.me/cloudautostrm)

🌐 **官方主页与交互式详细功能指南（Wiki）**：**[https://www.hfchfc.top/](https://www.hfchfc.top/)**（备用入口：[https://hfchfc.top/](https://hfchfc.top/)） ｜ 💬 **官方交流群**：**[https://t.me/cloudautostrm](https://t.me/cloudautostrm)**  
📖 **仓库内完整功能手册**：**[docs/WIKI.md](docs/WIKI.md)** ｜ 📋 **版本迭代日志**：**[CHANGELOG.md](CHANGELOG.md)** ｜ 📜 **上游源码说明**：**[ORIGIN.md](ORIGIN.md)**

</div>

---

> [!IMPORTANT]
> ## 独立重构架构与开源溯源说明（Architecture & Attribution）
>
> **定位说明**：截至 **`v2.60.2`**，**cloudautostrm** 已历经 **177 个版本**底层重构与独立重建（后端 **503 模块 / 24 万+ 行 Python**、前端 **298 源码 / 14 万+ 行**、OpenAPI **511 条接口**）。除早期数据库迁移起点外，**纯 Python 播放/反代/WebDAV/CAS 引擎、全 10 盘协议与双进程刷新锁、四大运行中枢、5 层识别整理流水线、AI 智能体与全套 Vue 3 控制台均已完全独立构建，非上游源码的延续修补**。
>
> **合规溯源**：本项目早期历史起点源自开源项目 **`github.com/OzoO0/cloud-auto-save-x`**（**AGPL-3.0**）于 2026-08-06 归档前最后公开提交（`8e3ce1c`，2026-08-02，详见 [`ORIGIN.md`](./ORIGIN.md)），严格遵守 **AGPL-3.0** 协议完整保留 [`LICENSE`](./LICENSE) 与 [`ORIGIN.md`](./ORIGIN.md)。
>
> 独立设计与彻底重构的核心底层包括但不限于（持续演进至 **`v2.60.2`**）：
> - **100% 纯 Python 运行时重构（`v2.33.0`+）**：彻底移除 84 MB 闭源 Go `dl302` 二进制，由纯 Python 自研 `/dl2/` 8 盘真 302（含夸克全场景转码 302 与内外网独立画质 `quark_play_mode` / 3 板块优缺点预设、冷启动 Token Fail-Closed 与 80T 后台断点 STRM 扫盘）与 8 MiB 有界窗口流式反代引擎（可选 `DL2_PROXY_PARALLEL` 多路预取 + 零泄漏防惊群保护）、纯 Python CAS 秒传与 **天翼 / 115 / 移动 139 原生流式跨盘同步**（含 `cloud139_upload.py` 免 OpenList 直传 / 单向防自毁删源 / `.iso` 假后缀 / 强制洗码 / 互通矩阵与 OpenList 弹窗）全面替代；
> - **统一「文件管理」「整理记录」、MP v2 文件夹一键整理与刮削 & 全站同源 5 层识别（`v2.39.11`–`v2.60.2`）**：新增 `/organize/records` 整理记录总账、统一「手动整理」居中毛玻璃面板及全站 30+ 弹窗大圆角视觉统一（目标库下拉 + 零风控可视化目录树 + 模板/综艺编集覆写 + `tmdb_season` 全季智能匹配）与多级路径精准三档彻底清理防复活、统一 8 盘+本地全宽「文件管理」中心（`cache_freshness_coordinator` 智能新鲜度协调 + 分区差异化软 TTL + 写锁 Write-Through 缓存防 ABA 脏覆写 + 200 万分片断点异步扫盘 + 静态大库父目录轻探针 + 账号级 STRM 输出子目录 + 文件夹一键整理与 TMDB 手动刮削 + 双端实时进度条与历史批次回滚）、内置只读 WebDAV `/dav/`（8 大播放器兼容 + 多子账号与 FRP 带宽保护）与 `:8097` Emby/Jellyfin 外网 302 反代 `PlaybackInfo` 改写、CAS 自动化增量任务与四层媒体双向同步自愈；全站统一 5 层识别命名引擎、追剧多账号优先队列 / 原生云解压（zip/rar/7z）/ 139 提取码回写 / 发现页库内实时核验与批管换链 / 诊断模式与一键脱敏诊断包 / 纯正则通知模板与 0 变动静默防刷屏；
> - **MP v2 极简 `3/3/3/3` 全宽 12 栅格控制台 & 扩展中心与安全闭环**：极简「首页 + 3/3/3/3」导航与顶部横排 8 Tab 悬浮白卡全宽系统设置、顶栏 `2×4` 「捷径」浮层、全局可拖拽悬浮 AI 小机器人（位置记忆 + 快速定位轨道，32 工具 + 脱敏加密落库 + 高危仅 Web 审批）、卡片化「扩展中心」（GitHub 扩展市场 SSRF 逐跳阻断 + AI 一句话生成插件 + 严格 AST 白名单零主进程执行）、Telegram & 企业微信双向收发、115 磁力订阅与广告过滤、工作流编排、全站 Fernet 加密、`swallow_baseline=174` 与 6 道静态门禁。

> [!CAUTION]
> ## 免责声明（Disclaimer）
>
> 1. **开源与用途限定**：本项目基于个人技术学习与家庭个人媒体库自动化整理研究目的开发并依据 **AGPL-3.0** 开源发布，仅对各网盘及媒体服务器公开接口进行合规封装与协议调用，**不包含任何破解、脱壳、绕过收费限制或非法盗链行为**。
> 2. **内容与合规责任**：本项目本身不提供、不存储、不传播任何影视资源或分享链接，所有文件及数据均来自用户个人网盘账号或合法授权来源；用户使用本程序前须确保遵守当地法律法规及第三方网盘服务条款，**严禁用于商业盈利、侵权传播或任何违法用途**。
> 3. **账号风控与数据安全**：频繁或高并发调用网盘 API 可能触发第三方平台限流或账号风控，请严格控制定时扫描与自动追更频率；重要数据库（`data/app.db`）及加密主密钥（`data/secrets.json`）请务必自行做好定期异地备份。
> 4. **无担保声明**：本软件按「现状（AS-IS）」提供，不附带任何明示或暗示的适用性或无故障保证。**任何因使用、误配置、第三方 API 变更、账号受限或数据操作引发的直接或间接后果，均由使用者自行承担**，原作者与贡献者不承担任何责任。

---

## 一、功能首页图与界面预览

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/official-home-daylight.png" alt="官方主页 - 晨曦浅色模式" />
      <sub><b>官网首页 · 晨曦模式</b>（<a href="https://www.hfchfc.top/">hfchfc.top</a>，随系统深浅色与昼夜 06:00–19:00 自动切换）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/official-home-cinema.png" alt="官方主页 - 影院黑金模式" />
      <sub><b>官网首页 · 影院黑金模式</b>（夜间 19:00–06:00 或系统深色模式自动切换）</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/official-showcase.png" alt="控制台仪表盘与七日追剧周历" />
      <sub><b>控制台总览 & 七日横排追剧周历</b>（实时追更进度、302 播放次数与多盘容量分布）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/official-drives.png" alt="10 大网盘能力矩阵" />
      <sub><b>10 大网盘全原生适配矩阵</b>（真 302 直连 / 8M 窗口流式反代 / 扫码与短信登录）</sub>
    </td>
  </tr>
</table>

> 💡 **查看交互式 302/STRM 原理对照、多网盘拓扑沙盒与完整新手教程**，请访问官方网站：👉 **[https://www.hfchfc.top/](https://www.hfchfc.top/)**

---

## 二、核心功能介绍

### 1. 10 大网盘支持与扫码 / 短信一站式登录

| 网盘 | 每日签到 | 登录方式 | 播放链路（纯 Python `/dl2/`） | 原生 CAS 秒传 | `.strm` 生成 |
|:---:|:---:|:---:|:---:|:---:|:---:|
| **天翼云盘 (`189`)** | ✅ | App 扫码 / 短信 / 账密 | ✅ **真 302 直链**（含 >1 GB 回退） | ✅ | ✅ |
| **夸克网盘 (`quark`)** | ✅ | **网页扫码自动得 Cookie** | ✅ **8 MiB 窗口流式反代** + 首尾内存快缓 | ✅* | ✅* |
| **115 网盘 (`115`)** | ❌ | 8 端型扫码 / Cookie | ✅ **真 302 直链**（按播放器 UA 分桶） | ✅ | ✅ |
| **阿里云盘 (`aliyun`)** | ❌ | App 扫码 | ✅ **真 302 直链** | ✅ | ✅ |
| **123 云盘 (`123pan`)** | ❌ | 账密 / Authorization | ✅ **真 302 直链** | ✅ | ✅ |
| **中国移动 (`139`)** | ✅ | **网页短信自动换 Authorization** | ✅ **真 302 直链** | ✅ | ✅ |
| **UC 网盘 (`uc`)** | ❌ | **网页扫码自动得 Cookie** | ✅ **8 MiB 窗口流式反代** | ✅* | ✅* |
| **光鸭云盘 (`guangya`)** | ❌ | 手机短信 / Token | ✅ **流式反代** + 首尾内存快缓 | ✅ | ✅ |
| **百度网盘 (`baidu`)** | ✅ | Cookie | 转存 / 签到 | ❌ | ❌ |
| **迅雷网盘 (`xunlei`)** | ❌ | Token / Cookie | 转存 | ❌ | ❌ |

> \* 注：夸克与 UC 的云端目录整理与 `.strm` 生成依赖有效**网页 Cookie**（夸克与自 `v2.37.13` 起的 UC 均支持一键网页扫码自动获取）；天翼除内置 **30 天 `/_回收/` 软删除隔离区**外，自 `v2.37.10`–`v2.37.12` 起与 115 均支持官方原生回收站面板查看、确认彻底清空及每日 `03:15` 定时清理。

### 2. 核心业务与自动化矩阵

- **🔄 智能追剧与多源发现**：内置 `CloudSaver`（25s 读超时与 60s 短熔断）/ `PanSou` / `聚影` / `RE0` 搜源、豆瓣/TMDB 多维榜单与追剧日历，支持空链接自动搜源回填、精准 `subscription_completed` 完结口径（不误停未转存任务）、换链质量校验回滚与「完结自删任务」开关。
- **🗂️ 云盘 & 本地监控整理**：监控网盘暂存目录或宿主机 `/media:ro`，经「规则清洗 → TMDB 匹配（90 天缓存）→ AI 兜底」三阶识别后分类重命名；硬校验先 `dry_run` 预演再 `apply` 执行，整理完联动 `strm → nfo → Emby/Plex/飞牛刷库 → 20+ 渠道通知`。
- **⚡ 纯 Python `/dl2/` 播放 & 原生 CAS 秒传**：移除 Go 二进制，容器瘦身且不锁死内存；真 302 盘零流量走 NAS，夸克/UC 采用 8 MiB 窗口流式反代告别 CDN 限速卡顿；内置 `.cas` 跨盘多源故障转移与 115 / 天翼原生流式跨盘搬运。
- **🧲 115 磁力/直链离线 + Telegram 抓链**：支持 Torznab（Prowlarr/Jackett）& 磁力 RSS 定时离线并自动过滤广告视频/推广文本（绝不误删字幕与 NFO），`v2.37.8`（D-39）同步放开 115 离线下载 `http`/`https`/`ed2k`/`ftp` 直链与按盘协议隔离校验；支持 Bot（10 键控制台、`/ai` 对话、诊断日志）与个人账号 MTProto（`/telegram`，Session 持久化保活）实时捕获群组频道磁力与网盘链。
- **🤖 内置 AI 智能体 `/agent` & 企业微信/工作流**：对接 OpenAI / DeepSeek / OpenCode Zen & Go 等兼容模型即可通过 Web、Telegram Bot 或企业微信自建应用（推送/双向对话收发合一 + 底部自定义菜单）远程调度全站 32 项业务工具（删除操作强制确认审批）；可视化画布串联 9 大动作节点自动化编排。
- **🛡️ 安全、版本检查与媒体库健康运维**：全网盘凭据 Fernet 加密、RBAC 权限隔离、出站代理分作用域走直连/代理、顶栏 GitHub 直达与零限额版本检查（`/api/health/version-check`）、媒体库健康巡检与 Emby 一键零流量补齐 MediaInfo（`v2.37.13`）、11 项系统探针自检（`/api/health/probes`）与每日 `04:50` 自动快照备份。

---

## 三、部署方式

> ⚠️ 前提：已安装 Docker 与 Docker Compose（`linux/amd64` 或 `linux/arm64`）。预编译多架构镜像发布于 GitHub Container Registry：**`ghcr.io/hufangchao123/cloudautostrm:latest`**（也支持仓库源码本地构建）。

### 方式 1：Docker Compose 直接拉取 GHCR 官方镜像（推荐）

```bash
git clone https://github.com/hufangchao123/cloudautostrm.git
cd cloudautostrm/deploy
cp .env.example .env
mkdir -p data strm

# 默认拉取 ghcr.io/hufangchao123/cloudautostrm:latest（amd64 / arm64 自适应）
# 国内机直连 GHCR 较慢可在 .env 中改为南大或 DaoCloud 加速源：
# CLOUDAUTOSTRM_IMAGE=ghcr.nju.edu.cn/hufangchao123/cloudautostrm:latest
# CLOUDAUTOSTRM_IMAGE=ghcr.m.daocloud.io/hufangchao123/cloudautostrm:latest
docker compose -f cloudautostrm.compose.yaml -p cloudautostrm up -d

# 验证启动状态（约 15~25 秒就绪）
curl -s http://127.0.0.1:5116/api/health
```

### 方式 2：Docker CLI 一行命令快速启动（SQLite）

```bash
mkdir -p ~/cloudautostrm/data ~/cloudautostrm/strm

docker run -d \
  --name cloudautostrm \
  --restart unless-stopped \
  -p 5115:5115 \
  -e TZ=Asia/Shanghai \
  -e RUN_MIGRATIONS=1 \
  -e DRIVE_CREDENTIALS_ENCRYPT_ALL=1 \
  -v ~/cloudautostrm/data:/app/backend/data \
  -v ~/cloudautostrm/strm:/strm \
  ghcr.io/hufangchao123/cloudautostrm:latest
```
> 若需挂载宿主机本地电影文件夹进行监控整理，额外追加 `-v /你的媒体目录:/media:ro` 即可；如需开启 Emby/Jellyfin 外网 302 反代，可追加 `-e REVERSE_PROXY_302_ENABLED=1 -p 8097:8097`；如需指定版本标签可将 `:latest` 改为 `:v2.45.8`。

### 方式 3：Docker Compose + MySQL 8.0 生产版（大库高并发推荐）

```bash
cd cloudautostrm/deploy
cp .env.example .env
# ⚠️ 请务必先编辑 .env，修改 MYSQL_ROOT_PASSWORD 与 MYSQL_PASSWORD 为强密码！
mkdir -p data strm mysql-data
docker compose -f cloudautostrm-mysql.compose.yaml -p cloudautostrm-prod up -d
```
> 若早期已使用 SQLite 积累了数据，启动 MySQL 版后可在容器内一键迁移历史库：`docker exec -it cloudautostrm /app/migrate-to-mysql.sh --dry-run` → `-y`。

### 方式 4：从本仓库源码本地构建镜像（可选）

```bash
git clone https://github.com/hufangchao123/cloudautostrm.git
cd cloudautostrm

# 构建单容器纯 Python + Nginx 镜像（自动构建前端 + 后端）
docker build -t cloudautostrm:latest .
# 也可使用部署脚本（自动识别本机 amd64/arm64 与执行静态门禁检查）：
# sh deploy/build-image.sh --tag v2.60.2
# 如需使用本地自建镜像启动，在 deploy/.env 中设置 CLOUDAUTOSTRM_IMAGE=cloudautostrm:latest
```

### 方式 5：运行/二次开发本仓库官网与 Wiki（`website/`）

```bash
cd cloudautostrm/website
npm install
npm run dev     # 本地调试官网（Vite + Vue3 + Tailwind + Three.js CC0 3D 首屏）
npm run build   # 构建静态站点至 website/dist/
```

---

## 四、基本功能使用（5 分钟上手指南）

### 1. 初始化五步曲

1. **创建管理员**：浏览器打开 `http://<你的IP>:5116`（CLI 版为 `:5115`），按向导注册首个管理员账号。系统自动在 `data/secrets.json` 生成加密主密钥，**升级迁移务必保留 `data/` 目录**。
2. **添加网盘账号**：进入「网盘账号 → 添加」：夸克与 UC 均支持「网页扫码登录」自动拿到完整 Cookie、115 扫二维码、天翼/移动/光鸭支持页面内发短信直登、123 云盘支持账密或 Authorization 登录；填写存储根目录（例如 `/媒体库`）并确保「缓存路径」与「STRM 扫描路径」一致。
3. **填好 TMDB 与媒体库**：
   - 在「设置 → TMDB 设置」填入 API Key（若网络受限，可在「出站代理」单独给 TMDB 勾上代理）；
   - 在「媒体库目标」添加你的 Emby / Plex / 飞牛地址与 API Token 并点测试通过。
4. **打开 302 与 `.strm` 前缀**：进入「302 代理 → 302 设置」，启用 STRM 生成，**前缀 URL 填 `http://<你的机器IP>:<宿主机WEB端口>`**（例如 `http://192.168.1.100:5116`，切勿填成 `127.0.0.1` 或反代端口 `8097`），勾选走 `/dl2/` 引擎。
5. **挂载 `/strm` 到 Emby 开播**：将部署时映射的 `./strm` 目录以只读或同路径挂进 Emby/Jellyfin 媒体库扫描即可；每个视频在本地仅生成几十字节 `.strm` + 元数据，点播时自动 302 直链网盘原文件。

### 2. 常见用法速查

- **场景 A · 贴分享链接分钟级进 Emby**：「追剧任务 → 新建」粘入分享链接（含提取码 `&pwd=xxxx`），选好账号与目标目录，点预览确认命名后保存运行，1~3 分钟自动转存、出 `.strm` 并通知 Emby 刷库。
- **场景 B · 追连载新番自动补集**：新建追剧任务仅填剧名关键字（或在「影视发现」榜单中直接点追更），开启「自动搜源 + 自动补新集」（建议 Cron `>= 2` 小时），已入库集数自动跳过，完结后可配「完结自删」。
- **场景 C · 目录托管全自动洗版整理**：在「监控整理」建好监控源（如 `/转存目录`）和整理任务，先跑一遍 **`dry_run` 预演**查看识别计划，在右侧抽屉修正少数疑难剧名后再切 **`apply`**，全自动改名归档 + 生成 STRM/NFO + 刷库。
- **场景 D · 乱库一键挽救**：访问「库内重整（`/tools/library-repair`）」扫描历史杂乱目录，核对分栏计划执行重整，不满意可从历史批次记录一键整批回滚。

> 📚 需要深入配置**魔法正则变量、工作流编排、自定义 Python 插件开发或排障排查**？  
> 👉 请访问官方在线指南 **[https://www.hfchfc.top/](https://www.hfchfc.top/)**、加入官方交流群 **[https://t.me/cloudautostrm](https://t.me/cloudautostrm)**，或查阅仓库完整手册 **[docs/WIKI.md](./docs/WIKI.md)** 与部署文档 **[deploy/DEPLOYMENT.md](./deploy/DEPLOYMENT.md)**。

---

## 五、开源协议与项目结构

```text
cloudautostrm/
├── README.md                 # 项目总览、声明、功能首页图与使用入口
├── ORIGIN.md                 # 上游 OzoO0/cloud-auto-save-x 归属与基线说明
├── LICENSE                   # GNU Affero General Public License v3.0 (AGPL-3.0)
├── CHANGELOG.md              # v2.0.0 ~ v2.60.2 全版本详细变更日志
├── Dockerfile                # 单容器 Pure Python (uvicorn + nginx) 生产构建文件
├── backend/                  # FastAPI 后端源码、Alembic 迁移、4 道门禁脚本与 pytest 单测
├── frontend/                 # Vue 3 + Tailwind CSS + Radix-Vue 管理控制台源码
├── deploy/                   # Docker Compose 编排（SQLite / MySQL 8.0）、.env.example 与部署文档
├── scripts/                  # 部署与完整回归测试脚本（run_tests.sh / deploy.sh）
├── docs/                     # 详细功能 Wiki（WIKI.md）与首页配图
└── website/                  # 官方主页 & 可视化教程网站源码（https://www.hfchfc.top/）
```

本项目严格遵循 **[GNU Affero General Public License v3.0 (AGPL-3.0)](./LICENSE)** 开源发布。任何基于本项目的修改或通过网络提供给第三方用户的部署实例，均须按 AGPL-3.0 协议保留原始版权与来源声明并开放对应完整源码。
