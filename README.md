<div align="center">

![cloudautostrm](img/icon.png)

# cloudautostrm

**Open-Core 一体化云盘影视自动化中心：多网盘追剧转存 · 自适应监控整理 · NFO 刮削 · STRM 生成 · 302 秒播 / WebDAV / CAS 多盘秒传灾备 · AI 运维助手**

[![License](https://img.shields.io/badge/license-AGPL--3.0%20(Shell)%20%2B%20Free%20Core-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/backend-FastAPI%20%2B%20Python%203.11%2B-3776AB.svg)](backend/)
[![Vue](https://img.shields.io/badge/frontend-Vue%203%20%2B%20Tailwind-42b883.svg)](frontend/)
[![Database](https://img.shields.io/badge/db-SQLite%20%7C%20MySQL%208.0-orange.svg)](backend/alembic/)

</div>

> [!CAUTION]
> 请合理设置定时任务与网盘扫描频率，避免高频请求触发网盘官方风控；所有网盘凭据均在本地容器内采用 Fernet 加密存储，切勿在公开网络裸露未鉴权端口。

---

## 核心定位与架构

**cloudautostrm** 将「找资源 → 自动转存 → 智能整理重命名 → 生成 STRM / 伴随字幕 / NFO → Emby/Jellyfin/Infuse 302 秒播 → 多盘 CAS 秒传灾备」收拢为**单容器 Open-Core 双进程隔离架构**：

- **开源控制面外壳（AGPL-3.0）**：外层控制面（`backend/`）与 Web 控制台（`frontend/`）遵循 **AGPL-3.0** 完全开源，可通过 `Dockerfile.oss` 独立构建运行（单进程零核心模式，缺失核心边车时播放 `/dl2/*`、WebDAV `/dav/*` 与原生 CAS 优雅返回结构化 `503 CORE_ENGINE_UNAVAILABLE`，并支持通过 [docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md) 约定的标准回环协议与 `/api/internal/drive-provider/v1/*` 开放接口按需挂载外部核心边车）。
- **官方免费核心引擎（Cython 原生 `.so` · 永久零联网）**：高性能播放核心（`/dl2/` 302 与流式反代、`:8097` 透明反代、`/dav/` 只读 WebDAV、原生 CAS 秒传与 404 自愈、3 层片头缓存与边缘网关）编译为去符号 Cython 原生 `.so`（`linux/amd64` + `linux/arm64`），随官方镜像 `ghcr.io/hufangchao123/cloudautostrm` **永久全功能免费分发、绝对零联网验权**。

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

- **数据面与控制面物理隔离**：默认启用 `DUAL_PROCESS_PLAYBACK=1`，繁重的扫盘、整理、刮削运行在 `:8000`，观影直链与 WebDAV 运行在独立 `:8001`，互不阻塞（低内存设备可设 `DUAL_PROCESS_PLAYBACK=0` 退回单进程）。
- **三种播放接入方案与全平台首播秒开**：本地 `/strm` 挂载直连 Emby/Jellyfin/Plex、内置零 API 扫库只读 WebDAV `/dav/`（适配 Infuse / VidHub / Kodi / SenPlayer）、以及默认 `auto` 自动就绪的 `:8097` 透明 302 反代（配目标即热启、零目标零开销，支持 `PlaybackInfo` 0-RTT 热缓存、WebSocket 转发、浏览器 CORS/Mixed Content 单跳兜底与内外网统一 302）；内置新入库自动增量 MediaInfo 预探测（顺手落盘 `*-mediainfo.json`）与 3 层片头首段缓存，同时支持 [External Edge Protocol v1](docs/EXTERNAL_EDGE_PROTOCOL_V1.md) 对接外部高性能边缘播放网关。
- **内置一键 302 播放链路探针与 CAS 多盘灾备**：可在界面直接对任意 `.strm`、`/dl2/` URL 或网盘路径执行全链路 4 阶段探测与规则自诊断；纯 Python 原生 CAS 引擎优先复用网盘原生 `content_hash`（+ 128 KiB 头校验）零整片下载跨盘秒传，主盘和谐/失效时普通 `/dl2/{drive}/...` 可透明切至备用盘播放。
- **追剧 / 电影高画质等待窗口、安全自动洗版与分账号自定义冗余区**：支持按剧集 / 电影 / 动漫 / 综艺分档配置「黄金观影时刻前先等 4K、超时自动兜底」与「后续发现真 4K 自动洗版升级」，内置四道护栏与 10 盘先落地校验再安全回收（Web 卡片与 Telegram Bot 一键「⚡ 立刻转存」）；监控整理支持按云盘账号自定义冗余区目录并联动回收站/去重/洗版/备份保护；三波次轻量开机编排器错峰冷启，避免容器启动撞库锁。

---

## 10 大网盘能力矩阵

| 网盘 | 扫码 / 短信登录 | 播放模式（`/dl2/`） | 扫盘 / 监控加速 | CAS 跨盘秒传 | 备注 |
|---|---|---|---|---|---|
| **115 网盘** | 扫码 / Cookie / OpenAPI | 真 302（UA 分桶） | 扁平极速建库 + 生活事件秒级增量 | 源 / 目标（`sha1 + pre_sha1`） | 离线目录自动用轻量轮询（115 离线不产生生活事件） |
| **天翼云盘 189** | 扫码 / 账密 / 短信 | 真 302（>1GB 自动回退） | 目录 `mtime` 剪枝 + 软删除隔离区 | 源 / 目标（`md5 + slice_md5`） | 内置 S3 HEAD-403 自动 Range 回退与原生流式直传 |
| **夸克网盘** | 网页 Cookie / TV 扫码 | TV 真 302 / 8 MiB 窗口反代 | 标准目录缓存 + 自动云解压（SVIP） | 源 / 目标（`md5 + sha1`） | 支持内外网自动多码率；TV 扫码模式无容量/Web 能力 |
| **UC 网盘** | 官方网页扫码 / Cookie | 8 MiB 窗口流式反代 | 标准目录缓存 + 自动云解压（SVIP） | 源 / 目标（`md5 + sha1`） | 绕过无终点 Range 限速，支持中途自动续链 |
| **移动云盘 139** | 短信 / Cookie | 真 302 | 目录 `mtime` 剪枝 | 源 / 目标（`sha256`） | 支持旧版 CASX 侧车批量迁移与纯 Python 原生直传 |
| **123 云盘** | 短信 / 账密 / OpenAPI V2 | 真 302 | OpenAPI V2 游标直列 | 源 / 目标（`md5`） | 支持 `open_client_id/secret` 按 `fid` 直取 |
| **阿里云盘** | 扫码 / Token / OpenAPI | 真 302 | 目录 `mtime` + `openFile/search` | 源 / 目标（`sha1`） | 支持 OAuth 前置跨进程刷新锁防并发互踢 |
| **百度网盘** | 扫码 / Cookie | 需代理 / 同步 | 二级目录分治 `listall` | 暂不作为 302 直连 | 完整支持转存、监控整理与跨盘同步 |
| **光鸭云盘** | 短信 / Cookie | 8 MiB 窗口流式反代 | 标准目录缓存 | 源 | 支持自动代理续链 |
| **迅雷云盘** | 扫码 / Token | 同步 / 转存 | 标准目录缓存 | — | 支持 OAuth 跨进程刷新锁与追剧转存 |

---

## 3 分钟快速启动

### 方式一：Docker Compose（推荐）

```bash
git clone https://github.com/hufangchao123/cloudautostrm.git
cd cloudautostrm
cp .env.example .env
mkdir -p data strm

# 直接拉取镜像启动（或追加 --build 从本地源码构建）
docker compose up -d
```

### 方式二：单条 `docker run`

```bash
mkdir -p ./cloudautostrm/data ./cloudautostrm/strm

docker run -d \
  --name cloudautostrm \
  -p 5115:5115 \
  -p 8097:8097 \
  -v "$(pwd)/cloudautostrm/data:/app/backend/data" \
  -v "$(pwd)/cloudautostrm/strm:/strm" \
  -e TZ=Asia/Shanghai \
  -e DRIVE_CREDENTIALS_ENCRYPT_ALL=1 \
  -e DUAL_PROCESS_PLAYBACK=1 \
  -e REVERSE_PROXY_302_ENABLED=auto \
  --restart unless-stopped \
  ghcr.io/hufangchao123/cloudautostrm:latest
```

### 首次初始化与 5 步开播

1. **获取首次初始化口令（`SETUP_TOKEN`）**：全新部署时系统会自动生成一次性口令并打印在启动日志中：
   ```bash
   docker logs cloudautostrm | grep -i SETUP_TOKEN
   ```
   打开 `http://<宿主机IP>:5115`，在 `/setup` 页面粘贴该口令创建首位管理员（若在纯内网环境部署，也可预先在 `.env` 设置 `SETUP_TOKEN=你的口令` 或 `ALLOW_OPEN_SETUP=1`）。
2. **跟随首页「新手 5 步开播引导」完成配置**：
   - ① **绑定网盘**：在「网盘 → 账号管理」一键扫码登录并配置扫描目录；
   - ② **配置 TMDB**：在「系统设置 → TMDB、搜源与 AI」填入 TMDB API Key（可选配 AI 兜底识别）；
   - ③ **生成 STRM**：在「网盘 → STRM 同步」开启 STRM 生成并把 `StrmPrefixURL` 改为局域网 IP / 公网域名（勿保留 `127.0.0.1`）；
   - ④ **接入播放器**：Emby/Jellyfin 挂载 `./strm:/strm`，或 Infuse/VidHub 直连内置只读 WebDAV `http://<宿主机IP>:5115/dav/`；
   - ⑤ **验证起播**：在「系统设置 → 播放与 302」点击 **一键 302 播放链路探针**，确认全阶段绿灯。

### 生产级 MySQL 8.0 部署

媒体库超过数万文件或需高并发扫盘/追剧时，推荐使用仓库 `deploy/cloudautostrm-mysql.compose.yaml`（完整步骤见 `deploy/DEPLOYMENT.md`），已有 SQLite 数据可在容器内无损迁移：

```bash
docker exec -it cloudautostrm /app/migrate-to-mysql.sh --dry-run
docker exec -it cloudautostrm /app/migrate-to-mysql.sh -y
```

---

## 核心环境变量说明

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WEB_PORT`（Compose） | `5115` | 管理台 + API + `/dl2/` 302 + `/dav/` WebDAV 对外映射端口（容器内固定 `5115`） |
| `PROXY_PORT`（Compose） | `8097` | 可选 Emby/Jellyfin 透明反代对外映射端口 |
| `SETUP_TOKEN` | 自动随机生成 | 首次初始化管理员口令，打印在首启容器日志中 |
| `ALLOW_OPEN_SETUP` | `0` | 设为 `1` 允许免口令初始化（仅限纯受信任内网） |
| `CREDENTIAL_ENCRYPTION_KEY` | 自动生成落盘 | Fernet 凭据加密主密钥；留空时自动生成并保存在 `./data/secrets.json` |
| `DRIVE_CREDENTIALS_ENCRYPT_ALL` | `1` | 全部 10 大网盘凭据加密落库（保持向后兼容读存量明文） |
| `DUAL_PROCESS_PLAYBACK` | `1` | `1` 启用 `:8000` 控制面 + `:8001` 播放面双进程隔离；低内存机器设 `0` 退回单进程 |
| `REVERSE_PROXY_302_ENABLED` | `auto` | `auto` 配有效 Emby/Jellyfin 目标即自动热启 `:8097` 透明 302 反代（零目标零开销）；设 `0` 强制关闭 |
| `DB_DRIVER` / `DATABASE_URL` | `sqlite` | 数据库驱动（`sqlite` / `mysql`），`DATABASE_URL` 优先级最高 |
| `DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY` | `2` | 后台并发目录扫描上限（SQLite 建议 `<=2`，MySQL 建议 `<=4`） |
| `DRIVE_ACCOUNT_LSDIR_SCAN_RATE_LIMIT_PER_SECOND` | `1.0` | 网盘目录扫描全局限速（请求/秒） |
| `DRAMA_SCHEDULE_TASK_INTERVAL_MAX_SECONDS` | `30` | 追剧定时任务间隔上限（秒） |
| `DRAMA_SCHEDULE_RANDOM_DELAY_MAX_SECONDS` | `300` | 定时任务错峰随机抖动上限（秒） |
| `APP_TELEGRAM_GROUP_URL` | `https://t.me/cloudautostrm` | Web 界面与 TG 机器人展示的交流群链接（仅允许合法 `https://t.me/...` 或 `https://telegram.me/...` 群地址；设为 `none` 或空串可完全隐藏） |
| `LOG_LEVEL` | `INFO` | 日志级别（也可在「运维与日志 → 探针与诊断」一键临时开启 DEBUG 诊断模式并导出脱敏诊断包） |

---

## 常见问题排查（FAQ）

1. **Emby / 电视 / 手机端无法播放 `.strm`，提示连接失败？**
   - 检查「网盘 → STRM 同步」中的 `StrmPrefixURL` 是否仍为 `http://127.0.0.1:5115`（回环地址仅本机可达），请改为 NAS 局域网 IP 或公网域名并执行一次 STRM 增量重写。
2. **夸克 / UC 播放报 403 或限速 100 KB/s？**
   - Web 通道直链绑定 Cookie/Referer，外置播放器直连常 403；请将夸克传输模式保持「自动（8 MiB 窗口反代）」，或补充夸克 TV 扫码凭据走免 Cookie 真 302。
3. **115 播放报 403 或离线目录新增文件没有触发监控整理？**
   - 115 直链强绑定 User-Agent，请使用「一键 302 播放链路探针」检查客户端 UA 与 Cookie 状态；115 离线下载不产生生活事件，离线目录监控请保持默认的「轻量轮询（`recent_poll`）」。
4. **首次打开 `/setup` 提示需要口令？**
   - 执行 `docker logs cloudautostrm | grep -i SETUP_TOKEN` 复制一次性初始化口令即可（绝不会把管理员初始化裸露在公网）。
5. **NAS 内存较小（如 512MB~1GB）如何降低占用？**
   - 在 `.env` 中设置 `DUAL_PROCESS_PLAYBACK=0` 与 `DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY=1`，可节省一套常驻 Python 播放进程内存。

---

## 文档与版本记录

- 完整版本变更记录：[CHANGELOG.md](CHANGELOG.md)
- 容器打包、MySQL 迁移与运维手册：`deploy/DEPLOYMENT.md`
- Open-Core 双向回环契约与开放驱动接口（Core Protocol v1）：[docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md)
- 外部边缘播放网关协议（External Edge Protocol v1）：[docs/EXTERNAL_EDGE_PROTOCOL_V1.md](docs/EXTERNAL_EDGE_PROTOCOL_V1.md)
- 开源渊源与归属说明：[ORIGIN.md](ORIGIN.md)

## 自动化 CI 与本地/离线验证

仓库内置 GitHub Actions 4-Job 质量门禁（`.github/workflows/ci.yml`）：

1. **`backend-linux-sqlite`**：64 位 Linux 下校验全仓 LF 换行与 `.sh` 语法、5 道后端 AST 静态门禁、SQLite Alembic 单头与 `Base.metadata` 零差异、全量 `pytest` 及 64 位 Linux `NAME_MAX=255`/符号链接专项测试（`REQUIRE_LINUX_FS_TESTS=1`）；
2. **`backend-mysql8-real`**：真实 `mysql:8.0`（`utf8mb4_0900_ai_ci` + `utf8mb4_unicode_ci` 双排序规则）全量迁移、可逆性往返、`Base.metadata` 对齐及 7 场景零 Mock 专项集成测试（`REQUIRE_MYSQL_INTEGRATION=1`）；
3. **`frontend-openapi-drift`**：实时 OpenAPI 与 `frontend/openapi.json`、`api.gen.ts` 零漂移校验及 `pnpm build`；
4. **`docker-build-smoke`**：`linux/amd64` 镜像冒烟构建、零密钥/DB 落盘校验及容器实启 `/api/health` + 3 常驻进程验收。

本地或离线宿主机可执行 `sh scripts/run_tests.sh` 运行完整本地门禁，或执行 `deploy/scripts/verify-mysql8-isolated.sh` 拉起全内存 `--tmpfs` 临时 `mysql:8.0` 容器跑真库隔离验证（零挂载生产 `data/`，跑完自动清理）。镜像多架构发布由 `.github/workflows/docker-publish.yml` 在 `v*` Tag 或手动触发时默认推送至 GHCR。

## 致谢与声明

本项目仅供个人学习与自托管媒体库技术研究使用，不包含任何破解行为，仅封装网盘官方与公开接口。  
早期架构参考并衍生自 [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save) 与 [OzoO0/cloud-auto-save-x](https://github.com/OzoO0/cloud-auto-save-x)，详见 [ORIGIN.md](ORIGIN.md) 与 [LICENSE](LICENSE)，感谢开源社区贡献。
