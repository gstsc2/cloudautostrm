<div align="center">

<img src="docs/images/logo.png" alt="cloudautostrm logo" width="92" />

# cloudautostrm

**Open-Core 一体化云盘影视自动化中心：10 大网盘追剧转存 · 自适应监控整理 · NFO 刮削 · STRM 生成 · 302 秒播 / WebDAV / CAS 多盘灾备 · AI 运维助手**

[![Version](https://img.shields.io/badge/Version-v2.61.0-15803d?style=flat-square)](./CHANGELOG.md)
[![License](https://img.shields.io/badge/License-AGPL--3.0%20(Shell)%20%2B%20Free%20Core-blue?style=flat-square)](./LICENSE)
[![Multi-Arch](https://img.shields.io/badge/Docker-linux%2Famd64%20%7C%20linux%2Farm64-0f766e?style=flat-square)](https://github.com/hufangchao123/cloudautostrm/pkgs/container/cloudautostrm)
[![Official Wiki](https://img.shields.io/badge/Official%20Wiki-hfchfc.top-111315?style=flat-square&logo=googlechrome&logoColor=white)](https://www.hfchfc.top/)
[![Telegram Group](https://img.shields.io/badge/Telegram-%E4%BA%A4%E6%B5%81%E7%BE%A4%20%40cloudautostrm-229ED9?style=flat-square&logo=telegram&logoColor=white)](https://t.me/cloudautostrm)

🌐 **官方主页与交互式详细教程（Wiki）**：**[https://www.hfchfc.top/](https://www.hfchfc.top/)**（备用：[https://hfchfc.top/](https://hfchfc.top/)） ｜ 💬 **官方交流群**：**[https://t.me/cloudautostrm](https://t.me/cloudautostrm)**  
📖 **仓库完整功能手册**：**[docs/WIKI.md](docs/WIKI.md)** ｜ 📋 **版本迭代日志**：**[CHANGELOG.md](CHANGELOG.md)**

</div>

---

> [!IMPORTANT]
> ## Open-Core 架构与镜像说明（新用户必读）
>
> **cloudautostrm** 采用 **「AGPL-3.0 开源控制面 + 免费零联网核心引擎」** 双进程隔离架构：
> - **✅ 普通用户部署请直接拉取官方完整镜像**：`ghcr.io/hufangchao123/cloudautostrm:latest`（同时提供 `linux/amd64` 与 `linux/arm64`，国内支持南大 / DaoCloud 加速源）。内置完整 Cython 原生 `.so` 高性能播放/反代/CAS 核心引擎，**全功能永久免费、绝对零联网验权**。
> - **🧩 本公开仓库定位**：完整开源外层控制面（`backend/`）、Web 控制台（`frontend/`）与编排脚本（遵循 **AGPL-3.0**）。仓库内 `Dockerfile` 用于构建**纯开源控制面外壳**（不内置播放核心，无核心时 `/dl2/*` 与 `/dav/*` 安全返回 `503 CORE_ENGINE_UNAVAILABLE`，可通过 [docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md) 对接外部核心边车）；**直接用本仓库源码 `docker build` 不带播放核心，日常部署请直接拉取上方官方镜像**。

> [!CAUTION]
> 请合理设置定时任务与网盘扫描频率，避免高频请求触发网盘官方风控；所有网盘凭据均在本地容器内采用 Fernet 加密存储，切勿在公开网络裸露未鉴权端口；升级容器前务必保留 `./data`（含 `app.db` 与加密主密钥 `secrets.json`）。

---

## 一、界面预览与架构一览

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/official-home-daylight.png" alt="官方主页 - 晨曦浅色模式" />
      <sub><b>官网首页 · 晨曦模式</b>（<a href="https://www.hfchfc.top/">hfchfc.top</a>，随系统深浅色与昼夜自动切换）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/official-home-cinema.png" alt="官方主页 - 影院黑金模式" />
      <sub><b>官网首页 · 影院黑金模式</b>（夜间或系统深色模式自动切换）</sub>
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

> 💡 **想体验交互式 302/STRM 原理对照、场景化部署生成器与完整避坑手册？** 请访问官方网站 👉 **[https://www.hfchfc.top/](https://www.hfchfc.top/)**

```mermaid
flowchart LR
    Client["Emby / Jellyfin / Infuse / 浏览器"] --> Nginx["Nginx 入口 :5115"]
    Nginx -- "/api/* & WebUI" --> Control["Control 进程 :8000<br/>调度 / 扫盘 / 整理 / STRM / CAS / AI"]
    Nginx -- "/dl2/* · /dl/* · /dav/* · /api/dl2/*" --> Playback["Playback 进程 :8001<br/>真 302 / 窗口流式反代 / 负缓存 / CAS 切源"]
    Client -. "可选 :8097 透明反代 (默认 auto)" .-> RevProxy["Reverse Proxy :8097<br/>PlaybackInfo 0-RTT + 302 劫持 + WS"]
    Edge["可选外部边缘网关 (Edge v1.1)"] -. "HMAC-SHA256 /api/dl2/edge/*" .-> Playback
    Control --> DB[("SQLite / MySQL 8.0")]
    Playback --> DB
    Control --> STRM[("/strm 本地 STRM + NFO/字幕")]
```

---

## 二、核心功能与 10 大网盘支持矩阵

### 1. 10 大网盘全原生适配一览

| 网盘 | 每日签到 | 登录方式 | 播放链路（`/dl2/`） | 扫盘 / 监控加速 | CAS 跨盘秒传 | 备注 |
|:---:|:---:|:---:|:---:|:---:|:---:|---|
| **115 网盘 (`115`)** | ❌ | 扫码 / Cookie / OpenAPI | ✅ **真 302**（按 UA 分桶） | 扁平极速建库 + 生活事件增量 | 源 / 目标（`sha1+pre_sha1`） | 离线目录默认走轻量轮询（115 离线无生活事件） |
| **天翼云盘 (`189`)** | ✅ | 扫码 / 短信 / 账密 | ✅ **真 302**（>1GB 回退） | 目录 `mtime` 剪枝 + 软回收区 | 源 / 目标（`md5+slice_md5`） | 内置 S3 HEAD-403 回退、30 天 `/_回收/` 与流式直传 |
| **夸克网盘 (`quark`)** | ✅ | **网页扫码得 Cookie** / TV | ✅ **8 MiB 反代** / TV 302 | 标准目录缓存 + 云解压（SVIP） | 源 / 目标（`md5+sha1`） | 支持内外网分码率；网页扫码自动取全量 Cookie |
| **UC 网盘 (`uc`)** | ❌ | **网页扫码自动得 Cookie** | ✅ **8 MiB 窗口流式反代** | 标准目录缓存 + 云解压（SVIP） | 源 / 目标（`md5+sha1`） | 绕过无终点 Range 限速，支持中途自动续链 |
| **移动云盘 (`139`)** | ✅ | **网页短信自动换 Token** | ✅ **真 302** | 目录 `mtime` 剪枝 | 源 / 目标（`sha256`） | 支持免 OpenList 原生直传与旧版 CASX 侧车迁移 |
| **123 云盘 (`123pan`)** | ❌ | 短信 / 账密 / OpenAPI V2 | ✅ **真 302** | OpenAPI V2 游标直列 | 源 / 目标（`md5`） | 支持 `open_client_id/secret` 按 `fid` 直取 |
| **阿里云盘 (`aliyun`)** | ❌ | App 扫码 / OpenAPI | ✅ **真 302** | 目录 `mtime` + `openFile/search` | 源 / 目标（`sha1`） | 支持 OAuth 跨进程刷新锁防并发互踢 |
| **百度网盘 (`baidu`)** | ✅ | 扫码 / Cookie | 需代理 / 同步 | 二级目录分治 `listall` | 暂不作为 302 直连 | 完整支持签到、转存、监控整理与跨盘同步 |
| **光鸭云盘 (`guangya`)** | ❌ | 手机短信 / Token | ✅ **8 MiB 窗口流式反代** | 标准目录缓存 | 源 | 支持跨进程刷新锁与自动代理续链 |
| **迅雷云盘 (`xunlei`)** | ❌ | 扫码 / Token | 同步 / 转存 | 标准目录缓存 | — | 支持 OAuth 跨进程刷新锁与追剧转存 |

### 2. 六大核心自动化板块

- **🎬 三种播放接入 & 全平台首播秒开**：支持本地 `/strm` 挂载直连 Emby/Jellyfin/Plex、内置零 API 扫库只读 WebDAV `/dav/`（适配 Infuse / VidHub / Kodi / SenPlayer）、以及默认 `auto` 就绪的 `:8097` 透明 302 反代（配目标即热启、支持 `PlaybackInfo` 0-RTT 与 WebSocket 转发）；内置新入库增量 MediaInfo 预探测（落盘 `*-mediainfo.json`）、3 层片头首段缓存与一键 **302 播放链路 4 阶段探针**。
- **🔄 智能追剧、高画质等待窗口与自动洗版**：内置多源发现（`CloudSaver` / `PanSou` / `聚影` / `RE0`）、豆瓣/TMDB 榜单与七日追剧周历；支持按剧集/电影/动漫/综艺配置「黄金观影时刻前先等 4K、超时自动兜底」及「后续发现真 4K 自动洗版升级」（4 道安全护栏 + 10 盘先落地校验再安全回收，Web 与 TG Bot 支持一键「⚡ 立刻转存」）。
- **🗂️ 云盘 & 本地监控整理 + 乱库挽救**：同时托管网盘目录与宿主机 `/media:ro`，经「规则清洗 → TMDB 匹配（90 天缓存）→ AI 兜底」三阶识别；强制先 `dry_run` 预演再 `apply`，支持按云盘账号自定义冗余区目录并四方联动防误伤；自带「库内重整」一键梳理历史乱库并支持历史整批回滚。
- **⚡ 原生 CAS 多盘灾备 & 跨盘搬运**：纯 Python 原生 CAS 引擎优先复用网盘 `content_hash`（+ 128 KiB 头校验）零整片下载跨盘秒传，主盘限流或和谐 404 时 `/dl2/` 自动切源或触发按需重新秒传自愈；支持夸克 → 天翼 / 115 / 139 原生流式跨盘同步搬家。
- **🧲 115 磁力离线 + Telegram / 企业微信 / AI 助手**：支持 Torznab（Prowlarr/Jackett）与 RSS 自动离线并清洗广告视频（绝不误删字幕/NFO）；支持 TG Bot、MTProto 个人号实时抓链、企业微信双向收发以及内置 **AI 智能体（32 项业务工具，删除操作仅限 Web 审批）** 与可视化工作流编排。
- **🛡️ 全方位安全加固与双库运维**：双进程控制面（`:8000`）与播放面（`:8001`）物理隔离、全 10 盘凭据 Fernet 加密、全 10 盘跨进程 Token 刷新零竞态、三波次错峰开机编排防锁库、11 项系统探针自检、一键导出脱敏诊断包与 SQLite → MySQL 8.0 无损迁移。

---

## 三、3 分钟快速启动（推荐直接拉取官方镜像）

> ⚠️ 前提：已安装 Docker 与 Docker Compose（支持 `linux/amd64` 与 `linux/arm64`）。**无需自行编译，直接拉取 `ghcr.io/hufangchao123/cloudautostrm:latest` 即享完整免费核心引擎。**

### 方式 1：Docker Compose（推荐 · 支持国内加速镜像源）

```bash
git clone https://github.com/hufangchao123/cloudautostrm.git
cd cloudautostrm
cp .env.example .env
mkdir -p data strm

# 国内机器直连 GHCR 较慢时，可在 .env 中改用以下任一加速源：
# CLOUDAUTOSTRM_IMAGE=ghcr.nju.edu.cn/hufangchao123/cloudautostrm:latest   # 南大加速
# CLOUDAUTOSTRM_IMAGE=ghcr.m.daocloud.io/hufangchao123/cloudautostrm:latest # DaoCloud 加速

# 拉取官方完整镜像启动（切勿在公开壳仓库使用 --build，否则不带核心引擎）
docker compose pull && docker compose up -d

# 约 15~25 秒后查看健康状态
curl -s http://127.0.0.1:5115/api/health
```

> 也可直接使用 `deploy/` 目录下的标准编排：进入 `deploy/` 目录，复制 `.env.example` 为 `.env` 后运行 `docker compose -f cloudautostrm.compose.yaml -p cloudautostrm up -d`（`deploy` Compose 默认映射宿主机端口 `5116:5115`，详见 `deploy/DEPLOYMENT.md`）。

### 方式 2：Docker CLI 一行命令启动（SQLite）

```bash
mkdir -p ~/cloudautostrm/data ~/cloudautostrm/strm

docker run -d \
  --name cloudautostrm \
  --restart unless-stopped \
  -p 5115:5115 \
  -p 8097:8097 \
  -e TZ=Asia/Shanghai \
  -e DRIVE_CREDENTIALS_ENCRYPT_ALL=1 \
  -e DUAL_PROCESS_PLAYBACK=1 \
  -e REVERSE_PROXY_302_ENABLED=auto \
  -v ~/cloudautostrm/data:/app/backend/data \
  -v ~/cloudautostrm/strm:/strm \
  ghcr.io/hufangchao123/cloudautostrm:latest
```
> 若需整理宿主机本地目录，追加 `-v /你的媒体目录:/media:ro`；国内机可将镜像前缀替换为 `ghcr.nju.edu.cn/` 或 `ghcr.m.daocloud.io/`。

### 方式 3：MySQL 8.0 生产版（大库 / 高并发推荐）

媒体库超过数万文件或经常多任务并发写库时，推荐使用 `deploy/cloudautostrm-mysql.compose.yaml`（完整说明见 `deploy/DEPLOYMENT.md`）：

```bash
cd deploy
cp .env.example .env
# ⚠️ 请务必修改 .env 中的 MYSQL_ROOT_PASSWORD 与 MYSQL_PASSWORD 为强密码！
mkdir -p data strm mysql-data
docker compose -f cloudautostrm-mysql.compose.yaml -p cloudautostrm-prod up -d
```
> 已有 SQLite 历史数据？启动 MySQL 版容器后可一键无损迁移：`docker exec -it cloudautostrm /app/migrate-to-mysql.sh --dry-run` → `docker exec -it cloudautostrm /app/migrate-to-mysql.sh -y`。

### 核心环境变量速查

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WEB_PORT`（Compose） | `5115` | 管理台 + API + `/dl2/` 302 + `/dav/` WebDAV 对外映射端口（容器内固定 `5115`） |
| `PROXY_PORT`（Compose） | `8097` | 可选 Emby/Jellyfin 透明反代对外映射端口 |
| `SETUP_TOKEN` | 自动随机生成 | 首次初始化管理员口令，打印在首启容器日志中 |
| `ALLOW_OPEN_SETUP` | `0` | 设为 `1` 允许免口令初始化（仅限纯受信任内网） |
| `CREDENTIAL_ENCRYPTION_KEY` | 自动生成落盘 | Fernet 凭据加密主密钥；留空时自动生成并保存在 `./data/secrets.json` |
| `DRIVE_CREDENTIALS_ENCRYPT_ALL` | `1` | 全部 10 大网盘凭据加密落库 |
| `DUAL_PROCESS_PLAYBACK` | `1` | `1` 启用 `:8000` 控制面 + `:8001` 播放面双进程隔离；低内存机器设 `0` 退回单进程 |
| `REVERSE_PROXY_302_ENABLED` | `auto` | `auto` 配有效 Emby/Jellyfin 目标即自动热启 `:8097` 透明 302 反代（零目标零开销）；设 `0` 强制关闭 |
| `DB_DRIVER` / `DATABASE_URL` | `sqlite` | 数据库驱动（`sqlite` / `mysql`），`DATABASE_URL` 优先级最高 |
| `DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY` | `2` | 后台并发目录扫描上限（SQLite 建议 `<=2`，MySQL 建议 `<=4`） |
| `DRIVE_ACCOUNT_LSDIR_SCAN_RATE_LIMIT_PER_SECOND` | `1.0` | 网盘目录扫描全局限速（请求/秒） |
| `APP_TELEGRAM_GROUP_URL` | `https://t.me/cloudautostrm` | Web 界面与 TG 机器人展示的交流群链接（设为 `none` 可隐藏） |
| `LOG_LEVEL` | `INFO` | 日志级别（可在「运维与日志 → 探针与诊断」一键临时开启 DEBUG 并导出脱敏诊断包） |

<details>
<summary>🧩 进阶：独立构建纯开源控制面外壳（仅开发者 / 外部核心接入）</summary>

本仓库根目录 `Dockerfile` 为**纯开源控制面构建文件**（单进程控制面模式，不含编译版核心 `.so`）：
```bash
docker build -t cloudautostrm-oss:latest .
```
启动后控制面全功能可运行，播放相关端点（`/dl2/*`、`/dav/*`、`/api/dl2/*`）将返回 `503 CORE_ENGINE_UNAVAILABLE`，支持按 [docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md) 挂载外部核心边车。

</details>

---

## 四、5 分钟上手指南与常见问题

### 1. 初始化五步曲

1. **获取口令并创建管理员**：首次启动容器会自动生成一次性口令 `SETUP_TOKEN`：
   ```bash
   docker logs cloudautostrm | grep -i SETUP_TOKEN
   ```
   浏览器打开 `http://<宿主机IP>:5115`，在 `/setup` 页面粘贴口令注册首位管理员（若纯内网部署，也可预先在 `.env` 配 `SETUP_TOKEN` 或 `ALLOW_OPEN_SETUP=1`）。系统会在 `data/secrets.json` 自动生成加密主密钥，**升级迁移务必保留 `data/`**。
2. **添加网盘账号**：进入「网盘 → 账号管理」添加账号：夸克与 UC 支持「网页扫码」自动取完整 Cookie，115 扫二维码，天翼 / 139 / 光鸭支持页面发短信直登，123 支持账密或 OpenAPI；填写「缓存路径」与「STRM 扫描路径」（两者保持一致最不容易踩坑）。
3. **配置 TMDB 与媒体库目标**：在「系统设置 → TMDB、搜源与 AI」填入 TMDB API Key（网络受限可在出站代理仅勾 TMDB 走代理）；在「媒体库目标」添加 Emby / Jellyfin / Plex / 飞牛地址与 Token 并测试连通。
4. **打开 STRM 并写对播放前缀**：在「网盘 → STRM 同步」开启 STRM，**`StrmPrefixURL` 务必填播放器可访问的 `http://<宿主机IP>:5115`**（若改了映射端口请填实际宿主机端口，**切勿填 `127.0.0.1` 或 `8097` 反代端口**）。
5. **接入 Emby / Infuse 验证起播**：将宿主机 `./strm` 目录挂进 Emby/Jellyfin 扫库，或用 Infuse/VidHub 直连内置只读 WebDAV `http://<宿主机IP>:5115/dav/`；可在「系统设置 → 播放与 302」点击 **一键 302 播放链路探针**确认全阶段绿灯。

### 2. 常见用法速查

- **场景 A · 贴分享链接几分钟进 Emby**：「追剧任务 → 新建」粘入分享链接（含提取码 `&pwd=xxxx`），选好账号与目标目录，点预览确认命名后保存运行，1～3 分钟自动转存、出 `.strm` 并刷库。
- **场景 B · 追连载新番自动补集**：新建追剧任务仅填剧名（或在「影视发现」榜单直接点追更），开启「自动搜源 + 自动补新集」（建议 Cron `>= 2` 小时），已入库集数自动跳过，可设高画质等待窗或「完结自删」。
- **场景 C · 目录托管全自动洗版整理**：在「监控整理」建监控源（如 `/转存目录`）和整理任务，先跑一遍 **`dry_run` 预演**核对计划表，再切 **`apply`**，全自动洗名归档 + 出 STRM/NFO + 刷库。
- **场景 D · 乱库一键挽救**：访问「库内重整（`/tools/library-repair`）」扫描历史杂乱目录，核对计划后一键重整，不满意可从历史批次回滚。

### 3. 高频踩坑排查（FAQ）

1. **Emby / 电视 / 手机端无法播放 `.strm`？**
   - 检查 `StrmPrefixURL` 是否仍为 `http://127.0.0.1:5115` 或误填了 `:8097` 反代端口，请改为 `http://<NAS或宿主机IP>:<Web端口>` 后执行 STRM 前缀重写。
2. **夸克 / UC 播放报 403 或被限速 100 KB/s？**
   - 保持夸克传输模式为「自动（8 MiB 窗口反代）」可绕开限速；若需免 Cookie 真 302 可补充夸克 TV 扫码凭据。
3. **115 播放报 403 或离线目录新增文件没有触发监控整理？**
   - 115 直链强绑定 User-Agent，用「一键 302 播放链路探针」核对客户端 UA；115 离线下载不产生生活事件，离线目录保持默认「轻量轮询（`recent_poll`）」。
4. **本地自己 `docker build` 启动后播不了片、提示 `503 CORE_ENGINE_UNAVAILABLE`？**
   - 公开仓源码不含核心播放引擎（`Dockerfile` 仅构建开源控制面壳），请直接运行 `docker pull ghcr.io/hufangchao123/cloudautostrm:latest` 使用官方完整镜像。
5. **NAS 内存较小（如 512MB~1GB）如何降低占用？**
   - 在 `.env` 中设置 `DUAL_PROCESS_PLAYBACK=0` 与 `DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY=1`，可节省一套常驻 Python 播放进程内存。

---

## 五、文档、自动化 CI 与开源声明

- 📖 仓库完整功能指南：[docs/WIKI.md](docs/WIKI.md) ｜ 📋 版本变更记录：[CHANGELOG.md](CHANGELOG.md)
- 🛠️ 部署、MySQL 迁移与运维手册：[deploy/DEPLOYMENT.md](deploy/DEPLOYMENT.md)
- 🔌 Open-Core 双向回环协议（Core Protocol v1）：[docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md)
- 🌐 外部边缘播放网关协议（Edge v1）：[docs/EXTERNAL_EDGE_PROTOCOL_V1.md](docs/EXTERNAL_EDGE_PROTOCOL_V1.md)

仓库内置 GitHub Actions 4-Job 质量门禁（`.github/workflows/ci.yml`）：涵盖 `backend-linux-sqlite`（LF 校验、5 道 AST 门禁、单 Alembic 头与全量 `pytest`）、`backend-mysql8-real`（真实 `mysql:8.0` 迁移往返与 7 场景零 Mock 集成）、`frontend-openapi-drift` 与 `docker-build-smoke`；本机可执行 `sh scripts/run_tests.sh` 运行完整门禁。

```text
cloudautostrm/
├── README.md                 # 项目总览、架构说明、10 盘矩阵与快速上手
├── ORIGIN.md                 # 早期历史起点与开源归属说明
├── LICENSE                   # GNU Affero General Public License v3.0 (AGPL-3.0)
├── CHANGELOG.md              # v2.0.0 ~ v2.61.0 全版本详细变更日志
├── Dockerfile                # 纯开源控制面构建文件（官方完整镜像由 CI 发布至 GHCR）
├── backend/                  # FastAPI 控制面后端源码、Alembic 迁移、门禁脚本与 pytest
├── frontend/                 # Vue 3 + Tailwind CSS + Radix-Vue 管理控制台源码
├── deploy/                   # Docker Compose 编排（SQLite / MySQL 8.0）、.env.example 与运维文档
├── docs/                     # 详细功能 Wiki、内部协议文档与预览配图
└── scripts/                  # 部署、隔离验证与防泄露公开同步脚本
```

本项目严格遵循 **[GNU Affero General Public License v3.0 (AGPL-3.0)](./LICENSE)** 开源发布（早期历史起点归属见 [`ORIGIN.md`](./ORIGIN.md)）；官方完整镜像内含的独立编译核心引擎随官方镜像**永久全功能免费分发、绝对零联网**。本项目仅供个人技术学习与家庭个人媒体库整理研究，严禁用于商业盈利或侵权用途。
