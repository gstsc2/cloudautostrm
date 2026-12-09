# cloudautostrm 容器镜像打包与生产部署工作文档

> 适用版本：**cloudautostrm v2.60.2（全 10 盘协议、限流与双进程 Token 刷新锁防坑热修〔天翼 189 批量失败校验与反转义 + 189/139/123 时间戳横向对齐 + 夸克/UC HTML 实体反转义 + 百度 31034 及高频限流精准接入 + 139 CDN `e`/`exp` 过期解析 + 139/光鸭双进程刷新锁〕；叠加 v2.60.1 自定义命名模板三端贯通与 v2.60.0 STRM 全平台首播秒开优化；纯后端零新迁移，Alembic Schema Head：`20261208_mysql_dedup_unique_indexes`，OpenAPI 511 路由，吞错基线 `0/0`，5 道后端静态门禁全 `0`，PWA `sw.js` `v2.60.2`，SQLite / MySQL 8.0 双数据库兼容）**  
> 镜像架构：`linux/amd64`、`linux/arm64`（100% 纯 Python FastAPI 控制面 :8000 + 独立播放数据面 :8001 + Nginx 三进程物理隔离，支持 `DUAL_PROCESS_PLAYBACK=0` 退回低内存单进程，内置 `telethon==1.38.1` 与 `watchdog==6.0.0`；支持 `docker build --target test` 跑全量测试）  
> 提示：配置 `StrmPrefixURL` 时请指向 Nginx `WEB_PORT`（如 `http://<宿主机IP>:5115` 或宿主机映射端口 `5116`）；可选纯 Python 播放器反代 302 插件默认采用 **`REVERSE_PROXY_302_ENABLED=auto`**（零目标零开销，在「反代设置」添加有效 Emby/Jellyfin 目标后即自动热启监听 `:8097`；设 `0` 可强制关闭）。  
> 时间与发布门禁约定：全站时间**一律 UTC 存储、`Z` 后缀输出、前端统一使用 `parseServerDate()` 解析**；发布前必跑 `sh scripts/run_tests.sh`（自动初始化独立临时 `APP_DATA_DIR` + `alembic upgrade head`，串联 `pytest -q`、`check_static_f823.py`、`check_error_catalog.py`、`check_cross_module_calls.py`、`check_swallow.py --baseline`、`check_architecture_bounds.py` 与 `pnpm build`）。  
> 完整版本变更记录请参见同目录 **`CHANGELOG.md`**（源码内同步维护于 `fork-full/CHANGELOG.md`）。  
> **当前发布节奏与路线图**：`v2.60.2` 为纯后端零迁移防坑热修，针对全 10 盘补齐天翼批量失败防伪绿与反转义、189/139/123 时间戳毫秒与 `UTC+8` 横向对齐、夸克/UC HTML 实体反转义、百度 `31034` 及高频限流精准分类、139 CDN `e`/`exp` 过期解析与 139/光鸭双进程 `token_refresh_lock_context` 零竞态刷新，通过 5 道后端静态门禁全 `0`、4 套目标隔离库回归与 `511` 路由零漂移校验；后续按工作区 `待改清单.md` 推进。  
> **生产宿主机部署规范**：在生产 NAS / 宿主机执行构建与部署时，请将全部编排文件与卷隔离在独立应用部署目录（如 `<DEPLOY_DIR>`）内，严禁覆盖 `data/`（线上数据库 `app.db` 与 `secrets.json`）或在仓库/脚本中落盘明文密码。

---

## 0. 最新版本变更摘要（v2.60.2 / v2.60.1 / v2.60.0 / v2.59.0 / v2.58.3 / v2.58.2 / v2.58.1 / v2.58.0 / v2.57.5 / v2.57.4 / v2.57.3 / v2.57.2 / v2.57.1 / v2.57.0 ...）

- **v2.60.2 全 10 盘协议、限流与双进程 Token 刷新锁防坑热修（纯后端零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 511 路由，吞错基线 `0/0`，5 道后端静态门禁全 `0`，PWA `sw.js` `v2.60.2`）**：
  - **天翼 189 批量失败校验 + 三盘时间戳横向对齐 + 文件名反转义**：`cloud189_adapter` 在 `delete`/`move_files`/`query_task(SHARE_SAVE)` 显式核验 `failedCount`/`failedFileIdList` 与 `remaining` 杜绝伪绿并按失败项精准兜底单移；天翼 189、移动 139、123 云盘时间戳解析统一拒收 `bool`/`<=0`、13 位毫秒 `// 1000` 与无时区东八区 `UTC+8` 转 UTC（保留带时区 ISO 原 `tzinfo`）；天翼统一 `html.unescape()` + `\' → '` 反转义，夸克与 UC 在 `ls_dir`/`get_detail`/下载元数据/`get_fids`/路径查找全链路做 HTML 实体反转义与同口径匹配；
  - **百度 31034 及高频限流精准接入 + 139 CDN `e`/`exp` 过期解析 + 139/光鸭双进程刷新锁**：`baidu_adapter.ERROR_CODES` 补齐 `31034`/`110`，`drive_op` 精确接入 `errno=31034`/`code=31034`/`hit interface limit`/`访问上限`/`40140121`（优先于 `"401"` 防误判鉴权）/`code=23018`/`http 405`/`status=405`/`code=405` 并避开裸数字误伤文件名或 `fid`；`_parse_url_expiry()` 补齐 `e`/`exp` 10 位秒与 13 位毫秒解析且忽略 `e=1`；`cloud139_adapter` 与 `guangya_adapter` 补接 `token_refresh_lock_context` 跨进程刷新锁、DB 最新凭据双检复用与 `__lock_timeout__` 保护（严格兼容 `ephemeral_preview_credential_guard`），实现全 10 盘双进程 Token 刷新零竞态。

- **v2.60.1 全三端打通「我的自定义模板方案」+ 前端高级正则入口瘦身去重 + 清零 v2.60.0 终审两项后端微优化（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 511 路由，吞错基线 `0/0`，5 道后端静态门禁全 `0`，PWA `sw.js` `v2.60.1`）**：
  - **全三端打通设置页「我的自定义模板方案」**：`system_settings.resolve_custom_naming_template()` 提供单一真相源，`task_executor` 与 `task_share_preview` 同步消费 `custom_naming_template_id`（模板已删安全回退全局默认），`get_manual_organize_options` 返回 `custom_naming_templates`；前端新增共享 `useNamingCenterAdvancedQuery()`（设置页增删改实时失效缓存），在追剧弹窗主下拉（含分享预览透传与已删安全回显）、监控整理弹窗一键套用与手动整理抽屉输出模板下拉三端全部贯通；
  - **彻底消除高级正则双入口**：`TransferAndRenameSection` 仅在库内存在历史自定义/覆盖正则或通过 `?section=magic_regex&sub=magic_regex` 深链访问时按需浮现维护折叠区，平时完全隐藏让设置页只见「2. 输出命名风格」唯一入口；`MagicRegexSection` 聚焦「自定义规则」主卡并默认折叠 7 条历史内置规则（保留覆盖计数徽章、编辑与恢复默认、`canWrite` 门禁）；`OrganizeTasksSection` 移除多余「套用 `$规则...`」下拉框与冗余查询，对历史 `$` 开头老任务展示温和只读提示并保留预览兼容；`ManualOrganizeDrawer` 移除 `magic_regex` 选项，同步统一 `CommandPalette` 与 `DocsPage` 口径（后端 `magic_regex` API/表与 TG Bot 100% 不动）；
  - **后端两项微优化**：`routes/playback.py::get_stream_cache_stats` 调整 `"config": cfg` 置于 `**head_stats` / `**get_cache_stats()` 之后防止过期缓存覆盖 DB 最新加速配置；`dl2_redirect._resolve_cas_manifest_link()` 与 `native_cas.rematerialize_cas_manifest_sources()` 将 CAS 404 重新秒传网络 I/O 移出长 DB 会话，仅在快照启用账号与缺哈希回退云端两处按需开启短会话并 100% 兼容原有传 `db` 签名。

- **v2.60.0 STRM 全平台客户端首播秒开优化 + 按云盘账号自定义整理冗余区目录 + 三波次轻量开机编排与 4 大守护防锁退 + 前端清理与操作日志动态映射（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 511 路由〔新增 `GET/PUT /api/monitor-organize/redundant/settings`、`GET/PUT /api/playback/first-play-config`〕，吞错基线 `0/0`，5 道后端静态门禁全 `0`，PWA `sw.js` `v2.60.0-r1`）**：
  - **STRM 全平台客户端首播秒开优化**：新增 Emby + Jellyfin 双兼容自动增量 MediaInfo 预探测（接入 `PostIngestPipeline` 与 115 实时增量口，按变更父目录局部检索防跨剧投毒，受 `<=50` 触发上限/单批 `<=15`/115 `>=3s`/其他 `>=2s` 单并发避让护栏控制，零额外流量顺手落盘 `*-mediainfo.json`）；`:8097` 反代默认 `REVERSE_PROXY_302_ENABLED=auto`（配目标即热启、零目标零开销，同步对齐 `deploy/` 模板），新增 `bypass_intranet`（默认关闭内外网统一 302）/ `bypass_cidrs`、按 Token 隔离的 0-RTT `PlaybackInfo` 热缓存、WebSocket 透传、浏览器 CORS/Mixed Content 单跳代理兜底（透传客户端 UA）与 115 真实流 UA 记忆抢跑；全端 `/dl2/`、`:8097`、`/dav/` 统一 `302 Found` + `Cache-Control: no-store`、Nginx `32k` 头缓冲、`playback_accel` `(drive_key, fid, file_size)` 3 层片头缓存与双进程 `accel_only` 轻失效，控制面 `GET /api/playback/stream-cache-stats` 实时聚合 `:8001` 片头命中率与 `:8097` 指标并在 302 设置页完整展示与可配；
  - **按云盘账号自定义整理冗余区目录与前端清理**：新增 `GET/PUT /api/monitor-organize/redundant/settings`（默认关闭零影响、防路径重叠与冲突 Fail-Closed，四方联动 `drive_trash`/`library_dedup`/`library_episode_dedup`/`backup_restore` 及前端 `RedundantSection`/`OrganizeTasksSection`）；零迁移清理 7 份前端确认 0 引用废弃组件并补齐操作日志动态模块映射；
  - **三波次轻量开机编排器与 4 大守护防锁退**：新增 `services/startup_sequencer.py`（Wave 0 迁移/脏锁清理即 `yield` → Wave 1 T+3~8s 轻守护与 APScheduler → Wave 2 T+20~45s 重写库恢复，支持 `RLock` 防重入与 `queued` 0ms 取消；仅 `<20s` 短间隔延迟首发），加固 4 大常驻守护冷启 SQLite 锁重试、TG 个人号指数退避防 FloodWait、反代仅无运行监听暂态读库错指数退避自愈及停机立即 `break`。

- **v2.59.0 追剧 / 电影高画质延迟等待窗口 + 四道安全护栏自动洗版升级 + 10 盘先落地校验再安全回收 + 全栈 UI / 通知 / TG Bot「⚡ 立刻转存」闭环（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 509 路由〔新增 `GET/PUT /api/settings/drama-quality-policy`、`POST /api/tasks/{task_id}/quality/flush-pending`〕，吞错基线 `0/0`，5 道后端静态门禁全 `0`，15 套隔离库回归 `129 passed`，PWA `sw.js` `v2.59.0`）**：
  - **画质策略引擎与黄金观影等待窗口**：新增 `drama_quality_policy.py`（统一分辨率/HDR·DV/两层防误杀枪版解析、全局 `scope` → `tv`/`movie`/`anime`/`variety` 四档 → 单任务覆盖三层继承、`min(first_seen + wait_max_hours, 当天本地 wait_cutoff_time)` 等待窗口与 `quality_state` TTL 自动裁剪），同步接入 `backup_restore` 声明式白名单与零长 DB 会话立刻转存接口；
  - **四道洗版安全护栏与 10 盘安全回收**：`library_episode_dedup.collect_library_existing_episodes_detailed()` 零外网 API 汇总库内画质/体积元数据；实施封顶 Cutoff、冷却期、近期入库时间窗与防假 4K/无分辨率旧片保护四道护栏；洗版先落地校验新文件、防自删与同名延迟改名、暂存目录分流、跨账号隔离，并前置阻断迅雷/光鸭物理强删，其余 8 盘统一走 `drive_trash` 软删/回收站并即时同步本地 STRM 与缓存新鲜度；自动搜源支持等待/未达封顶任务 2–2.5h 复查与 12h 慢速冷却；
  - **Web UI、通知与 TG Bot 闭环**：在「系统设置 → 识别与命名中心 → 4. 画质等待与洗版」落地全局+四分档+折叠护栏面板，新建/编辑追剧任务弹窗新增默认折叠「画质策略覆盖」并完整保留后端 `extra` 运行态键；任务卡片/列表/预演弹窗展示等待高画质/已洗版胶囊、洗版旧→新与拦截徽标及受 `TASK_RUN` 保护的「立刻转存」按钮；`task_notify` 汇总洗版升级明细与等待数量，TG Bot 任务详情卡与等待通知附带鉴权「⚡ 立刻转存」回调按钮复用 `flush_pending_quality_wait` 返回真实结果。

- **v2.58.3 网站与 TG 机器人接入交流群 `@cloudautostrm` + 重启启动通知 + NFO 补全后通知 Emby 局部刷新 + 增量审计 P0/P1/P2 全量加固（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 507 路由，吞错基线 `0/0`，5 道后端静态门禁全 `0`，`schemas -> services = 0`，15 套隔离库回归 `150 passed`，PWA `sw.js` `v2.58.3-r2`）**：
  - **网站与 TG 机器人交流群**：`version.py` 统一维护 `https://t.me/cloudautostrm` / `@cloudautostrm`（支持 `APP_TELEGRAM_GROUP_URL` 严格 `urlparse` 校验覆盖或 `none` 关闭）并随 `/api/health` 下发；Web 顶栏快捷入口、用户下拉菜单与登录页底部均动态读取 `/api/health` 经 `safeExternalHttpUrl` 安全渲染（初始置空消短闪）；TG 机器人重启初始化完成后向管理员发送带 HTML 转义 **`💬 TG 交流群: @cloudautostrm`** 尾注的启动就绪消息（状态锁防代理变更重复刷屏、失败有限退避重试），并在 `/start` `/menu` 同步附带；
  - **NFO 补全自动通知 Emby 局部刷新 + 增量审计 P0/P0-R/P1/P2 全量闭环**：NFO 补全、单条重刮、同剧重匹配与 AI 同意落盘统一支持「通知 Emby 刷新」开关（100 目录分批入队、`min_depth_offset=2` 绝不上卷账号顶层、`want_strm=False` 跳过全表死链巡检）；TMDB 429/5xx/熔断/刷新锁忙与真 404 彻底区分防误清 `tmdb_id`；`ai-preview`/`ai-apply`/`_apply_outcomes_to_db` 全链守住 `locked=True` 保护、LLM 零长 DB 会话、并发限流与 `deferred_rescrape=True` 反伪绿；抽取共享 `isolated_short_session` 与 `sqlite_session_holds_write_lock` 彻底根治缓存写锁污染与 SQLite 同线程自死锁；AI 熔断器加锁、轻量单次详情核验与候选白名单防幻觉；前端 `StrmScrapeSection`/`StrmScrapeAiPreviewModal`/`OrganizeRecordsPage` 收口所见即所操作禁用态、`canWrite` 写权限门禁、`reqSeq`+`AbortController`+`X-Silent-Toast` 防竞态双 Toast 与移动端换行，后端消除 `schemas -> services` 反向依赖与死 `LIKE` 条件。

- **v2.58.2 STRM 刮削两步式「AI 兜底预览 → 勾选同意并补全」+「整理记录 / STRM 刮削」识别来源标签与「仅看 AI 兜底」筛选（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 507 路由〔新增 `POST /api/strm-scrape/ai-preview`、`POST /api/strm-scrape/ai-apply`〕，吞错基线 `0/0`，5 道后端静态门禁全 `0`，目标隔离库回归 `86 passed`，PWA `sw.js` `v2.58.2`）**：
  - **两步式 AI 兜底预览与确认补全**：新增 `POST /api/strm-scrape/ai-preview`（`require_permissions_scoped` 零长 DB 会话、按作品合并每剧仅调 1 次 AI、单批上限 5/10/20 部、纯只读零写入）与 `POST /api/strm-scrape/ai-apply`（仅落盘用户明确勾选同意的作品并自动排队写 NFO 与海报、支持写入后自动锁定）；同步增强 AI 输出双语 `search_queries` + TMDB 别名表二次交叉核验，前端新增居中毛玻璃弹窗 `StrmScrapeAiPreviewModal.vue` 展示本批战绩汇总与逐部对照表；
  - **「整理记录」与「STRM 刮削」来源标签与「仅看 AI 兜底」筛选**：两页统一展示 `规则` / `TMDB` / `AI 救回` / `AI 未命中` / `手动` 来源徽章，并支持「仅看 AI 兜底」一键筛选（零数据库迁移，STRM 刮削经 `metadata_json` 持久保留粘性来源标记，来源筛选视图未勾选时禁点主刮削按钮防退化全库）。

- **v2.58.1 STRM 刮削失效 404 TMDB ID 自动回退按片名重搜 + 刮削列表一键批量锁定/解锁（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 505 路由〔新增 `POST /api/strm-scrape/items/batch-lock`〕，吞错基线 `0/0`，5 道后端静态门禁全 `0`，目标隔离库回归 `84 passed`，PWA `sw.js` `v2.58.1`）**：
  - **失效 / 已删除 404 TMDB ID 自动回退重搜与报错拆分**：`identify._apply_locked_tmdb_id()` 精准区分未配置、临时网络异常与确认 404，对目录显式 `[tmdb=...]` 或本地 `.nfo` 中已失效的旧 TMDB ID 自动放弃硬锁并回退按片名+年份检索；`batch_engine.process_work_group()` 与 `_scrape_single()` 对未锁定条目按作品组仅重搜 1 次并覆盖更新旧 NFO，无法恢复时清空死 ID 转 `doubt` 提示手动重匹配，对已锁定条目严格保护原 ID 不覆写，并将「TMDB 未配置」与「ID 404 无效/已删除」彻底拆清报错文案；
  - **刮削列表一键「批量锁定 / 批量解锁」**：新增 `POST /api/strm-scrape/items/batch-lock`（`TASK_WRITE`、`1–500` 条正整数严格校验防空参数全表误改、单 SQL 批量更新并登记审计日志 `strm_scrape.items.batch_lock`），前端勾选批量条内置「批量锁定」「批量解锁」与毛玻璃悬停提示并补齐行级锁按钮说明。

- **v2.58.0 多网盘 API 变动防护 Wave 1 + 两大核心巨石薄拆 + STRM 三方对账极简合一与口径对齐 + 元数据刮削「所见即所刮」定向补刮（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 504 路由〔新增 `POST /api/drive-accounts/{account_id}/protocol-diagnostic`〕，吞错基线 `0/0`，5 道后端静态门禁全 `0`，隔离库回归全绿，PWA `sw.js` `v2.58.0-r2`）**：
  - **`API-1` 协议漂移感知与非空大目录归零断崖保护**：扩展 `DriveErrorKind.PROTOCOL_DRIFT`、`ProtocolDriftError` 与 `AccountHealthGatekeeper` 按 `(drive_type, channel)` 6h 合并告警并透出 `/api/diagnostics/status`；`extract_listing_items_strict` 严格区分合法空列表与缺核心键 Fail-Closed；`cliff_guard` 对原缓存 `>=10` 条突变为 0 条的目录自动冻结清空并在 `run_strm_sync` 强制 `prune_orphans=False`（`prune_downgraded_reason="cliff_drop_frozen"`），同时保留 `force_empty_overwrite=True` 人工放行口；
  - **`API-2` 白名单骨架式一键脱敏协议诊断快照**：新增 `POST /api/drive-accounts/{account_id}/protocol-diagnostic`（`DRIVE_ACCOUNT_WRITE`、`*_scoped` 零长 DB 会话、先验账号合法性再扣 60s 冷却 `429`、`PRIORITY_BACKGROUND` 独立临时实例且合法保留生产账号旋转 `refresh_token` 持久化，仅导出接口路径骨架、JSON 结构类型与白名单状态码，绝不含 Cookie/Token/私网 IP/文件名/直链参数）及前端「协议诊断」毛玻璃弹窗（递增序号 + `AbortController` 切号防串味、局域网 HTTP 复制回退与下载）；
  - **`API-3` OpenList 驱动变动哨兵 + `P3-1` 两大巨石薄拆**：新增 `.github/workflows/openlist-driver-sentinel.yml`（最小权限 `permissions: {}`、超时与并发护栏、全失败非零退出反伪绿、Markdown 转义与 `https://` Webhook 校验）定时巡检 OpenList 13 个网盘驱动目录提交动态；将 `drive_account_lsdir_scan._refresh_account_paths`（`1,110L → 101L`）与 `dl302_strm.run_strm_sync`（`1,117L → 201L`）按天然阶段薄拆至 `lsdir_engine/{cliff_guard,scan_checkpoint_state,wave_runner}.py` 与 `dl302_strm_parts/sync_stages.py`；
  - **STRM 三方对账极简合一与路径口径对齐 + 性能解耦**：`three_way_reconcile.py` 对齐 `_safe_strm_path_parts()` 与 `collect_strm_safe_keys()` 根治路径口径冲突并消除 3w+ 冗余签名开销，外部未纳管 `.strm` 校验增加 `(rel_path, mtime_ns, size)` 进程内缓存，路由切 `require_permissions_scoped` 零长 DB 会话；修复 `strm_health.py` 自动跳过 `.trash/`、`_artifacts-backup/`、隐藏目录及非 `/dl2/` 外部 `.strm`；前端去掉冗余 5 按钮与套娃折叠，未实扫不提前亮绿 `0`、完整覆盖 `partial` 终态与 `AbortController` 防僵尸轮询，按钮大白话化并全量补齐毛玻璃悬停说明气泡（`核对缺漏` / `检查坏链` / `重建修复` / `导出 CSV`），高危清理补居中确认弹窗；
  - **STRM 元数据刮削「所见即所刮」定向补刮 + 多选 + 同剧整目录重匹配 + TMDB 识别增强**：7 张 KPI 卡片可点击筛选（首次加载态防误触全盘重扫），支持「存疑 + 失败 / 仅缺 NFO / 已锁定」与 SQL 下推定向补刮（含空/非法状态 Fail-Closed、扁平电影/账号根/已锁定异作品防护、同步重匹配 NFO/海报去重与 `is_season_dir_name` 对齐）；增强 TMDB 识别支持冒号副标题降级检索、异语候选 `alternative_titles`/`translations` 别名表核验及季包压制目录清洗并继承父目录中文名；前端对「已锁定」视图未勾选时禁用主按钮防误触全库、`loadAll()` 递增序号防竞态、搜索按提交态同步、行级防连点并补全多选批量补刮与 100 条分页。

- **v2.57.5 多网盘新增首扫伪绿根治 + 审计 R1 `F-M01`–`F-M04` 全量闭环（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 503 路由，吞错基线 `0/0`，6 道静态/LF 门禁全 `0`，PWA `sw.js` `v2.57.5`）**：
  - **多网盘新增首扫“伪绿”根治（`dl302_strm.py` + `Dl302StrmOpsPanel.vue` + `api/opsCenter.ts`）**：后端 `run_strm_sync` 显式捕获 `DriveAccountLsdirScanBusyError` 给出清晰的后台首扫占锁超时与重跑引导，并将部分账号 `refresh_errors` 与本地写盘 `skipped_os_errors > 0` 纳入 `warn_notes` / `message`；前端核验横幅改为严格由 `syncIntegrityIncomplete` 派生（综合 `integrity.complete` / `failed_dirs` / `refresh_errors` / `empty_cache_accounts` / `missing_count` / `skipped_os_errors`），彻底杜绝仅因 `failed_dirs === 0` 即显示绿色「完整性核验通过：0 遗漏」，支持展开 `refresh_errors` 明细并一键重新全量同步；
  - **审计 R1 `F-M01`–`F-M04` 闭环**：修复夸克 `data: null` 防崩、阿里/迅雷/移动循环游标与零新增重复页即时熔断、115 OpenAPI 与 Web 双通道限页/去重对称、`_parse_remote_datetime` 拒收 `0`/`"0"`/`-1` 防落库 `1970-01-01` 以及 115 无时区 `t` 串显式按 `UTC+8` 转 UTC 消除排序 `+8h` 偏移。

- **v2.57.4 123 云盘 >500 项大目录翻页截断根治与全网盘翻页横向加固 + 外部 `/strm` 防误删纵深守卫 STAGING-B1/B2 + 新建网盘保存前实时可视化选目录 + STRM 首屏极简化 + 123 原生移动与蓝光封装分离 + 用户 3 真实场景 7 项打磨 + 平板/手机端排版修复（零新迁移，Alembic Head `20261208_mysql_dedup_unique_indexes`，OpenAPI 503 路由〔新增 `POST /api/drive-accounts/preview-browse`〕，吞错基线 `0/0`，6 道静态/LF 门禁全 `0`，PWA `sw.js` `v2.57.4`）**：
  - **123 云盘 >500 项大目录翻页截断根治与全网盘翻页横向加固（含审计 `F-M01`–`F-M04` 收口）**：修复 `Pan123Adapter.ls_dir()` Web 通道将 `Next="0"` 误判为末页导致单目录超过 500 项在第 1 页静默截断的缺陷，对齐 OpenList `drivers/123/util.go` 官方协议（`limit=100` + `Page=1,2,3...` + `Next="-1"` 终止、兼容游标模式与 `added_in_page==0` 防死循环、单目录上限 100,000 项），并横向加固 UC/夸克（含 `data: null` 防崩）/115 Web & OpenAPI/光鸭/阿里 v3 & OpenAPI/移动/迅雷 7 家适配器的循环游标判重、防截断与满页 Fail-Closed 护栏；同步修复 `_parse_remote_datetime` 拒收 `0`/`"0"`/`-1` 防落库 `1970-01-01` 与 115 无时区 `t` 串 `UTC+8` 对齐；
  - **外部 `/strm` 两层纵深防误删（`STAGING-B1` + `STAGING-B2`）与 STRM 首屏极简化**：后端 `strm_enabled` 默认常开、收口全链 `strm_prefix_url` 自动落盘门控并移除未填默认目录账号兜底扫描根目录 `"/"` 的危险回退；`STAGING-B1` 锁死 0 已配扫描路径账号保存配置/重建不误删外部 `/strm`；`STAGING-B2` 进一步确保首次无有效 manifest（含损坏 JSON）即使本轮生成 `>=1` 条新 `.strm` 也强制禁删（`first_sync_no_manifest` / `reconcile` `no_manifest`），且已有清单后未纳管磁盘 `.strm` 须经 `is_cloudautostrm_owned_strm_url()` 校验首行 `urlsplit.path` 精确命中本系统 `/dl2/<drive>/`（及历史 `/dl/<drive>/`）归属才允许清理，外部 HTTP/OpenList/CD2/CMS/P115StrmHelper/本地路径/查询串伪造/软链一律保护跳过；
  - **新建网盘保存前实时可视化「选目录」与 R1/R2 审计全量收口**：新增 `POST /api/drive-accounts/preview-browse`（`DRIVE_ACCOUNT_WRITE` 鉴权、零长 DB 会话、SSRF 代理校验、`contextvars` 只读守卫阻断适配器写库与刷新锁回读、修复光鸭 `_client._session` 代理与关流、夸克/UC 非零 `code` 零伪空、错误脱敏防代理密码回显、编辑态剥离 DB 重叠路径）；前端 `DriveAccountSheet.vue` 新建/编辑态统一开放「选目录」与扫码/短信快捷入口、自动识别手改凭据、递增序号防竞态、致命报错禁点与 NAS 本地路径/根目录 `/` 防呆提醒；
  - **双进程 `secrets.json` 跨进程锁 + 123 原生移动与蓝光封装多版本分离 + 用户 3 真实场景 7 项打磨 + 移动端排版与文件管理排序**：根治 `:8000`/`:8001` 冷启抢写 `secrets.json` 与 `dl2_stream_proxy` 并行刷链惊群；补齐 `Pan123Adapter` 原生 `move_files` 及纯 OpenAPI 写接口，蓝光归集扩展 `.mkv`/`.mp4` 封装版 4K 蓝光电影多版本安全分离；全端贯通综艺 `tmdb_season`（监控整理懒加载 `seasons_full` 且模糊项强制待确认、普通带日期电视剧放行）、双进程 `:8001` 反代与探针纠偏、`GET /api/tasks` 去全表扫 `lsdir_cache`、手动整理待确认一键/逐条采纳与微调季集、Guessit 仅过滤醒目告警与同步单文件实时进度日志；修复 `SettingsPage.vue` 顶部 8 分区栏、`SettingsSubRail.vue` 子功能栏自适应换行防遮挡，以及 `SettingCard.vue` 手机端标题防竖排挤压与 `StrmDirectoryPreviewCard.vue` 表格防挤碎；「文件管理」网盘与本地文件夹新增按名称/时间升降序排序并修复实时刷新保留真实 `updated_at`。

- **v2.57.3 跨平台只读元数据迁移全面提速与刷新续传 + STRM 极简收口（首屏 3 选 1 + 极速秒开内建默认开启）+ 跨盘同步后置联动 + TG 去前缀 + Priority 1 64 位 Linux & 真实 MySQL 8.0 自动化 CI 与实机排雷（新增 1 个 MySQL 专享迁移 `20261208_mysql_dedup_unique_indexes`，OpenAPI 502 路由，吞错基线 `0/0`，6 道静态/LF 门禁全 `0`，PWA `sw.js` `v2.57.3-r1`）**：补齐 64 位 Linux + 真实 MySQL 8.0 GitHub Actions 4-Job CI（`fork-full/.github/workflows/ci.yml`：`backend-linux-sqlite` / `backend-mysql8-real` / `frontend-openapi-drift` / `docker-build-smoke`）、改造 `docker-publish.yml`（仅 `v*` Tag / 手动触发、默认原生 `GITHUB_TOKEN` 推 GHCR、步骤输出判断可选镜像仓、海外官方构建源覆写、保持 `Dockerfile` 默认 `mirrors.tuna.tsinghua.edu.cn` 不变）、锚定 `.gitignore` `/dl302` 避免遗漏前端 14 个 `dl302/` 组件、新增纯标准库 LF 检查脚本 `check_line_endings.py`、真实 MySQL 8.0 7 场景零 Mock 集成测试（`REQUIRE_MYSQL_INTEGRATION=1`）、64 位 Linux `NAME_MAX=255`/符号链接专项测试（`REQUIRE_LINUX_FS_TESTS=1`）及全内存离线验证脚本 `deploy/scripts/verify-mysql8-isolated.sh`；同步修复 CI 实机挖出的 6 项底层缺陷（`20261208_mysql_dedup_unique_indexes` 清理 MySQL 8.0 历史冗余唯一索引、`dl2_redirect_parts/prewarm.py` Linux 新开机 `<120s` 冷却误判、`quark/baidu/uc` 适配器丢 `account_name`、`dl2_playback_probe`/`emby.py` 显式超时、`notifications/sender.py` + `edge_gateway.py` + `background_jobs.wait_idle` 单连接 `StaticPool` 防 UAF SIGSEGV 与跨文件测试隔离）；同步修复跨盘同步目标位于静态目录时未刷缓存及未接入 `PostIngestPipeline`（STRM/伴随/NFO/刷库）的问题，移除 TG 丢链接任务 `[TG] ` 前缀并修复 `TaskListRow.vue` 账号名与盘型重复显示，将 STRM「生成模式 + 目录结构」合并为首屏常驻 3 选 1 分段器与防误触内联确认条，并将「播放直链极速秒开（内嵌防伪文件 ID）」改为独立模式后台默认内建开启（忽略老用户旧库 `false`、彻底移除前端开关与状态胶囊，仅留 `STRM_EMBED_FID_ANCHOR=0` 应急关闭，顺手修复 `preview.py` 单文件预览锚点比对）；重构跨平台只读元数据导入与预演为单趟高速扫描 + `BackgroundJobManager("strm_platform_preview")` 异步 3 阶段实时进度条/取消/页面刷新自动续传（新增 4 条 `/api/dl302/strm/migrate/preview/jobs*` 路由），修复电视剧父目录/9 类附属子目录（含 `.actors`）误跳、升级 0/1/2 级分层对齐与未命中前缀可点击诊断面板，并放行 `/strm/115` 等子目录目标按 `dir_prefix` 自动排队 TMDB 补全与更新根 Manifest。

- **v2.57.2 全站上线前深度审计 P0 + P1 + P2 全量整改闭环（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 498 路由，吞错基线 `0/0`，5 道静态门禁全 `0`，27 组隔离库回归 `218 passed, 0 failed`，前端构建 `0` 错误，`Dockerfile` `BUILD_TAG=v2.57.2`，PWA `sw.js` `v2.57.2`）**：
  - **Batch P0 安全边界与单号代理纵深防护**：收紧 `/api/dl2/edge/resolve`、`:8097` 反代与 `dl2_stream_proxy` 鉴权、跨源剥头与手动逐跳 SSRF；新增 `validate_account_proxy_url()` 覆盖单号 CRUD/批量/`AdapterFactory`，统一补齐 `socks*`/空用户名代理脱敏与 `MONITOR_LOCAL_ALLOWED_ROOTS=""` Fail-Closed；修复 `backup_restore` 声明式导入回归；
  - **Batch P1 MySQL 双库、30–50 并发 302、Edge v1.1 与 PB 级 STRM/媒体治理加固**：`drive_account_lsdir_cache` 升级 `NFKD`+`casefold` 免疫 `utf8mb4_0900_ai_ci`；夸克/UC 补持久 Session 接入单号代理，补齐 8 个非凭据键彻底防 Cookie 污染；新增 `get_cached_dl2_routing_policy_fast()` 实现热命中 0-DB、拆离 CAS/自愈/`dl2_probe`/`prewarm` DB 长会话、SingleFlight 超时返 `504 DL2_UPSTREAM_TIMEOUT`、跨进程冷却/配额与全链路失效收敛；Edge v1.1 `/register`/`/resolve`/`/heartbeat` 限流解耦 DB + Webhook `stream=True` 16 KiB 上限 + 按 `node_id` 隔离 Nonce；PB STRM 短随机 `.strmtmp.*` 原子写盘（防 Linux 255B `ENAMETOOLONG` 与双关 FD）、锁排空 Fail-Closed/防 TOCTOU、全量前缀审计多槽缓存回填；修复 `media_discovery` 误回滚、`library_episode_dedup` S00 保留、蓝光防混片移动与扁平多片目录 `<stem>-poster.jpg` 独立海报；
  - **Batch P2 前端全站 RBAC、表单防丢、轮询卫生与测试文档收口**：`lib/permission.ts` 空权限 Fail-Closed、`http.ts` 静默/可选只读 403 不强跳 `/403`、联动对齐后端 `/strm/delete-sync/quick-enable` `DRIVE_ACCOUNT_WRITE` 及全站 15+ 写/执行按钮与次要只读守卫；`DriveAccountSheet` 防切窗清空、`useDl302State` + 5 面板 `configLoaded` 守卫、`TmdbSection`/`OrganizeTasksSection`/`DriveBulkImportModal`/`EdgeNodeDialog` 防误覆盖；8 个轮询组件全补 `disposed` + `AbortController` + `inFlight` + 上限；`GlobalConfirmDialog` 升级 FIFO 队列 + `openSeq` 聚焦 + 捕获阶段 `Escape`；`Dl302StrmOpsPanel` 展示抽样截断提示并接入「全量后台审计」作业；修复历史迁移/Edge 测试夹具漂移并同步 `EXTERNAL_EDGE_PROTOCOL_V1.md` §4、`openapi.json`、`CHANGELOG.md` 与 `DEPLOYMENT.md`。

- **v2.57.1 STRM 同步主卡合并伴随补全 + 115 外部删源说明 + 全局调度总闸全覆盖与清理空转配额框（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 498 路由，吞错基线 `0/0`，5 项架构门禁全 `0`，隔离库回归 `29 passed`，PWA `sw.js` `v2.57.1`）**：
  - **STRM 伴随补全合并进主同步卡（唯一真相来源）**：撤掉下方工具箱独立「伴随字幕 / NFO」磁贴（精简为 3 格均衡布局，兼容 `?sub=sidecars` 深链）并移除 `StrmConfigModal` 重复开关；主同步卡常驻简洁伴随开关与摘要胶囊，展开支持类型多选、单批上限（10–2000）、覆盖保护与「仅预览 / 仅补伴随」并复用主卡账号范围，阶段 2 限速进度与「安全停止 / 继续下一批」内联主卡；后端新增持久化字段 `strm_sidecar_categories` / `strm_sidecar_max_files` / `strm_sidecar_overwrite_existing`（同步 `backup_restore` 声明式配置白名单），实现**全量同步=所选账号全库补漏、增量同步/后台自动入库=仅补变动目录**；
  - **115 外部实时删源小字补充**：在 STRM 首页删源联动状态条下补充用途、15–120 秒轮询说明与选配建议；
  - **全局调度暂停总闸全覆盖 + 移除空转配额框**：`task_scheduler.py` 全部后台业务定时任务统一接入 `_skip_if_scheduler_paused()`（与监控整理/115 增量与实时守护/静态库探针汇合全覆盖，不影响 Emby 302 播放与手动运行）；移除「调度管理」页未接通的 3 个空转配额输入框及恒 `0 / 4` 虚假槽位显示，清晰列出暂停受控清单。

- **v2.57.0 全站深度体检与 3 批次打磨收口（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 498 路由，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.57.0-r2`）**：
  - **后端 4 项线上实测缺陷根治 + 慢速 NFS/SMB 8s 封顶**：修复 `telegram_user_monitor.py` 探活缺失 `global _TG_SEARCH_FLOOD_UNTIL` 的 `UnboundLocalError`；修复 `share_preview_batch.py` 跨线程 ORM `DetachedInstanceError` 与内部异常污染坏链黑名单；`strm_scrape/scraper.py` 过滤 `.trash` 与隐藏目录；`task_scheduler.py` + `scheduler_calendar.py` 错峰 `subscriptions_auto_sync`（`6-59/15`）与 `edge_nodes_health_check`（`2-59/2`）将 24h 内置调度冲突由 50 降至 `0` 并补中文名；`dl302_strm_parts/audit.py` 增加 `max_seconds=8.0` 墙钟上限；
  - **批次 1（修白屏断链与去重清理）**：提取 `PlaybackSessionsTab.vue` 修复「播放记录 → 播放日志」白屏；修复 `/media-targets` 404 等全部 4 处断链及历史旧路由；移除 `TmdbSection.vue` 重复模板编辑器、合并 `DiagnosticsSection.vue` 5 处重复刷新按钮、删除 7 份废弃组件；修复首页 `skipped` 误标红、账号名重复显示及停用账号状态文案；
  - **批次 2（去套娃导航、115 离线置顶、`<select>` 对齐与 30–50 账号布局防护）**：`OperationLogsPage.vue` 展平 4 组嵌套 Tab 为 8 项单层左侧栏；`SettingsPage.vue` 顶栏防裁切；`SystemMaintenanceSection` / `PluginsSection` / `ResourceSearchSection` / `CacheSection` / `AuditLogSection` / `TelegramPage` 去嵌套 Tab；`TasksPage.vue`「115 离线下载」与 `SubscriptionsHubPage.vue`「求片与审批」折叠条均移至页面顶部防止条目增多顶到底部；`globals.css` 统一修复原生 `<select>` 垂直居中与浅/深色箭头；补齐 8 处多账号限高滚动/紧凑表/下拉自适应防护；
  - **批次 3（清零原生弹窗与全站文案脱敏打磨）**：全站 20 处原生 `window.confirm`/`prompt` 全部升级为居中毛玻璃 `useConfirmDialog()` 并补齐 6 处高危删除二次确认；清零 8 处泄露内部编号（`F-0xx`/`T5/T8/T9`）、8 处真实私网示例 IP（`192.168.9.*`）、`Sidebar.vue` 硬编码 `v2.7.0` 及 `Go dl302`/`赌狗签到`/`干跑`/`Dry-Run`/`Fernet`/`0-API`/英文表头等术语，同步站内 `DocsPage.vue` 至 `v2.57.0`。

- **v2.56.1 全站 4 大高频工作台极简瘦身与冗余收口（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 498 路由〔向后兼容 `GET /api/dl302/strm/preview?accounts_only=true`〕，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.56.1-r1`）**：
  - **STRM 各网盘目录缓存状态毫秒化（`preview.py` + `StrmDirectoryPreviewCard.vue` + `StrmConfigModal.vue`）**：新增 `accounts_only=true` 毫秒极速通道（跳过磁盘遍历与后台整库差异统计），删除与「文件管理」重合的冗余目录树、慢速 6 格计数卡及「验收成品」按钮，改为直达 `/organize/files` 查看 `/strm`；
  - **「追剧任务（`/tasks`）」单页全宽重构（`TasksPage.vue` + `DramaSchedulerModal.vue` + `OfflineAdFilterModal.vue`）**：去掉 2 项左侧栏与 Tab 套 Tab，合并统计/调度为单行状态条 + 居中弹窗、删重复「新建任务」按钮、单盘自动隐藏筛选行；底部收口可折叠「115 离线下载」与居中弹窗版广告过滤规则，兼容 `?tab=offline` / `?tab=magnet` 旧书签；
  - **「自动订阅（`/subscriptions`）」6 源统一合表（`SubscriptionsHubPage.vue` + `CreateSubscriptionModal.vue` + `MagnetSourcesModal.vue`）**：去掉 6 项左侧栏，合并豆瓣/关键词/RSS 片单/TMDB/115 磁力/MoviePilot 为单张响应式规则表 + 来源胶囊筛选 + 居中弹窗新建与磁力源配置，底部可折叠「求片与审批」（有待审批自动展开并亮角标），清零遗留 `window.confirm`；
  - **「监控与整理目录（`/organize/directories`）」去重（`MonitorTasksSettingsSection.vue`）**：移除顶部与「网盘账号 / 文件管理 / 新建监控目录」三重重合的「存储与网盘」卡片墙与冗余目录浏览弹窗，适配 30–50 多账号不撑爆首屏。

- **v2.56.0 网盘媒体库精准去重 + 蓝光原盘（BDMV / .iso）自动识别与一键归集 + flat 多号副本删保护修复（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 498 路由〔新增 `/api/library-governance/dedup/*` 与 `/api/library-governance/bluray/*` 共 8 条路由〕，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.56.0-r1`）**：
  - **网盘媒体库精准去重（`services/library_dedup.py` + `LibraryDedupSection.vue`）**：零云盘 API 主键游标扫描本地缓存，默认「精确哈希 + 同体积」100% 相同零误杀（同时支持无哈希盘「同作品同集 + 精确同体积」），自动排除 `/_回收`、`/冗余`、暂存目录与 `BDMV/VIDEO_TS` 原盘内部碎片；智能推荐保留项并强制每组至少保留 1 份；后台软删走回收站/30 天隔离区，并 0 秒 O(1) 同步删除对应本地 `.strm`、伴随与单版本空目录、裁剪 `StrmScrapeItem` 并局部刷新 Emby；
  - **蓝光原盘（`BDMV` / `.iso`）识别与一键归集（`services/bluray_migrate.py` + `BlurayMigrateSection.vue`）**：自动识别混放在普通电影目录的 BDMV 文件夹原盘与 `.iso` 镜像（跳过已在目标目录与受保护根）；BDMV 与独占作品目录 ISO 整目录原子移动，混放在大类/多片目录的散落 ISO 自动新建作品目录单文件移入防误搬大类目录；支持 115/夸克/UC/阿里/天翼云端移动与真实落盘核验，同步迁移 `lsdir_cache` 子树与本地 `.strm`；
  - **入口与缺陷修复**：在「设置 → 媒体库与刮削补全」左侧分栏平级新增「网盘重复去重」与「蓝光原盘归集」及 `Ctrl+K` 快捷指令；修复 `incremental_ops._flat_other_replica_exists()` 列名与多账号 `strm_scan_path` 匹配缺陷。

- **v2.55.0 MySQL / PB 级大库 5 项诊断故障清零 + 跨平台 STRM/NFO 迁移全闭环 + 全网盘删源即时联动与一键配置（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 490 路由〔新增 `GET /api/dl302/strm/delete-sync/status`、`POST /api/dl302/strm/delete-sync/quick-enable`〕，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.55.0-r1`）**：
  - **MySQL / PB 级大库 5 项诊断故障根因清零 + 伴随 403 强刷**：修复 MySQL `utf8mb4_0900_ai_ci` 大小写/尾空格不敏感引发 `lsdir_scan` 1062 唯一键重试死循环（归一去重 + 存量复用 + `IntegrityError` 快速失败）；`audit.iter_safe_strm_files` 改用 O(深度) 流式 `os.scandir` DFS 消除大库 `sorted(rglob)` 阻塞；`preview._count_account_cached_media_fast` 改用稳定键 + 扫盘期 300s 快照复用与 SQL 计数兜底防止穿透；`strm_scrape` `list_items`/`list_dirs` 改为 SQL 单次聚合防止 MySQL `2013` 断连；修复 `library_episode_dedup` `.period` 异常并为 `sidecar_mirror` 缓存 403 增加强刷重试；
  - **跨平台 STRM + NFO 迁移闭环**：模式 1（原地改写 `.strm`）与模式 2（只读导入 NFO/海报/字幕）均支持默认开启的「缺 NFO 自动排队 TMDB 后台补全」与默认关闭的「安全清理目标失联孤儿 `.strm`/单版本空目录」（源目录只读 + Fail-Closed 完整缓存/断点/刷新守卫 + ZIP 备份回滚 + 多版本保护 + Emby 局部刷新）；
  - **全网盘删源即时联动与一键配置**：站内「文件管理 / 云盘回收站」删源立即 O(1) 清理对应 `.strm`、伴随与单版本空目录并 O(Δ) 裁剪 `StrmScrapeItem` 与局部刷新 Emby；新增 `/api/dl302/strm/delete-sync/{status,quick-enable}` 与 STRM 首屏紧凑状态条 + 居中 `.modal-surface` 一键开启弹窗（批量配置 115 实时删源与 Emby 局部刷新）。

- **v2.54.0 数十账号 115/123 × 30–50 人峰值 Emby 302 高并发引擎 + IP 粘性副本均衡 / 配额熔断 / 单账号独立出口代理 + `:8097` 并发加固 + 多账号批量运维工作台（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 488 路由〔新增异步批量探测、批量治理与批量导入 4 接口〕，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.54.0-r1`）**：
  - **30–50 人峰值 302 播放引擎高并发重构**：新增 `dl2_redirect_parts/pool_cache.py`（专用 `DL2_PLAYBACK_THREADS=64` 有界播放线程池、前置 `async_probe_gate` 防 Emby `ffprobe` 挤垮线程、`dl2_account_snapshot` 预解密与 `IN (...)` 批量缓存查表替代 50 次 N+1）；`resolve_for_redirect_in_fresh_session` 零 DB 连接跨 SingleFlight/HTTP 取链；`dl2_adapter_cache` 扩至 `256`、`dl2_link_cache` 扩至 `8192` 并精确解析 115 `t=` / 123 `auth_key=` 过期时间；`PlaybackStateWatcher` 升级为逐账号外科式失效（消灭 2h Token 轮换触发 50 号全清雪崩）；新增 `sticky_ip` 加权一致性哈希副本均衡、账号级 QPS/日取链配额、115 风控/123 日流量耗尽自动冷却切源、有界切源防 49 号风暴与 `flat` 副本删保护；容器 `:8001` 扩容 `DB_POOL_SIZE=10/MAX_OVERFLOW=20/THREADS=64`，Nginx 扩容 `keepalive 64` + 缓冲访问日志；
  - **115/123 协议加固 + 单账号独立出口代理 + `:8097` 反代并发升级**：支持在加密 `config_json` 配置账号级独立 `proxy_url`（`socks5://→socks5h://`、脱敏展示、备份自动剥离、零迁移）且轮换 Token 淘汰旧缓存防 Session 泄漏；修复 123 登录并发锁、401 `failed_token` 透传、连接池复用与 429 快速失败，115 OpenAPI 405 快速失败及 `PriorityDrivePacer` 冷却尊重；`:8097` 扩容 `httpx.Limits(256/64)`、新增 30s `/Items` 缓存并保留 `.strm` 签名锚点参数；
  - **数十账号批量运维工作台**：`GET /api/drive-accounts` 改单 SQL `GROUP BY` 统计并附实时冷却/日取链状态；新增异步批量探测、批量启停/调权/分组/限额/代理、批量多行导入（115 Cookie & 123 OpenAPI/账密）与 `DriveAccountsSection.vue` 紧凑表格（`>=12` 账号自动切换）、健康/分组筛选及居中毛玻璃弹窗；「播放与 302」选路策略同步上线 `IP 粘性副本均衡`。

- **v2.53.0 PB 级 STRM 扫盘零遗漏 & 偶发 502 根因清零 + 115 流式扁平建库页级断点续扫 + STRM 同步面板极简瘦身（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 484 路由，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.53.0-r1`）**：
  - **502 根因清零与 115 瞬时重试**：双 Uvicorn 进程（`:8000`/`:8001`）显式启用 `--timeout-keep-alive 75 --backlog 2048`，Nginx 上游 `keepalive_timeout` 下调至 `55s` 并对 `/api/` 与 `/api/dl2/` 开启 `proxy_next_upstream http_502` 2 次保护，消除半关连接竞态 `502`；115 扁平翻页与 `get_dir_path_by_cid` 内置 3 次瞬时 502/429/断连带抖动重试；
  - **PB 级流式建库与零静默遗漏闭环**：115 默认扫盘速率调优至 `1.0 req/s`（抖动 `0.8–1.2`），扁平建库提升至 `2,000` 页（`230 万+` 文件）/`50,000` 目录反查，改为每 `5,000` 文件流式落库并写入页级断点续扫（暂停不丢已拉页、完整收官安全清理陈旧行且保护静态排除子树）；BFS 扫盘新增 2 轮末尾死信回炉，顽固失败目录落盘精准遗漏断点（剔除 `visited_paths` 确保一键仅补扫遗漏）并输出 `integrity` 核验报告且锁死孤儿删除；
  - **STRM 同步面板极简瘦身**：合并顶部 KPI 为单行状态条，将「STRM 开关与配置」移入居中毛玻璃弹窗（`StrmConfigModal.vue`），精简主同步卡为双核心按钮 + 折叠参数 + 完整性核验/一键补扫遗漏条，将「目录预览与缓存」「伴随字幕 / NFO」「巡检、孤儿与对账」「跨平台迁移 / 换前缀」收口为 2×2 单开互斥工具箱。

- **v2.52.1 伴随元数据镜像故障根治 + 防风控限速熔断加固 + 文件筛选 / 本地保护 / 实时进度与安全停止（零新迁移，Alembic Head `20261207_drive_probe_signin_opt`，OpenAPI 484 路由〔新增 `POST /api/dl302/strm/mirror-sidecars/stop`〕，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.52.1-r1`）**：
  - **代理路由与防风控故障根治**：`sidecar_mirror` 下载默认直连并批内复用 `requests.Session(trust_env=False)`（彻底消除开启 SOCKS5 代理后 115 等国内网盘 CDN 报 `SSLEOFError` / `ConnectionResetError`）；`core/outbound.py` 默认作用域移出 `drive_api` 并在 `DEFAULT_NO_PROXY` 自动放行主流国内网盘 CDN；修复失败跳过限速导致的 0ms 连撞风控 Bug（成败均限速：115 默认 1.2s、其余盘 0.6s），补齐同直链瞬时断连退避重试 2 次、单账号连续失败 5 次批内自动熔断与签名链接脱敏人话报错；
  - **功能与运行态交互升级**：默认保护本地已有非空 `.nfo`/海报/字幕不被网盘覆盖（提供可选 `overwrite_existing` 开关），新增外挂字幕/NFO/海报三类独立勾选，修复前端运行态进度错位，补齐实时进度条/百分比/ETA/当前文件、「安全停止」按钮及达单批上限一键「继续补齐下一批」。

- **v2.52.0 PB 级流式分批 + 有界并发 `.strm` 落盘引擎 + 全量同步 ETA 估算 + STRM 单页工作台 + NFO 异步作品聚合补全 + External Edge Protocol v1.1 + 网盘签到默认关闭与能力区分 + 跨平台 STRM/NFO 一键迁移向导（新增 2 迁移 `20261207_edge_gateway_v11` / `20261207_drive_probe_signin_opt`，OpenAPI 483 路由，吞错基线 `0/0`，5 项架构门禁全 `0`，PWA `sw.js` `v2.52.0-r7`）**：
  - **External Edge Protocol v1.1（Phase 1 + Phase 2 全量落地）**：新增双库幂等迁移 `20261207_edge_gateway_v11`（扩展 `edge_gateway_nodes` 心跳遥测、Webhook 回执、治理与双密钥宽限字段并同步备份脱敏）；新增 `POST /api/dl2/edge/heartbeat`（30–60s HMAC 心跳上报、>180s 离线判定、兼容 `__ping__` 及双进程遥测聚合）、`POST /api/dl2/edge/nodes/{node_id}/test-webhook`（签名 `event="ping"` 零副作用探活）、`POST /api/dl2/edge/invalidate-all`（分组/全节点清缓存 + 瞬断重试与回执落库）与 `POST /api/dl2/edge/nodes/batch-toggle`（批量启停）；落地单节点 `allowed_drives` 网盘白名单（`403 EDGE_DRIVE_FORBIDDEN`）、`max_resolve_qps` 令牌桶限流（`429 EDGE_RATE_LIMITED`）、`rotate-secret` `grace_seconds` 双密钥平滑轮换及 2 分钟定时离线巡检 / 连续 3 次 Webhook 失败异步站内告警（`send_runtime_async`）；升级前端「外部边缘网关」渐进式单页控制台（5 项实况卡、在线绿灯、遥测条、30 秒部署命令生成器、`>=4` 节点自动浮现车队搜索/分组筛选/表格视图与批量治理、折叠式防风控护栏与宽限期轮换）及「系统诊断」边缘遥测卡；配套 `strmedge v1.1.0` 跨进程 E2E 13/13 全通过；
  - 新增 `services/dl302_strm_parts/streaming_writer.py`，`rebuild_dl302_strm` / `run_strm_sync` 全面切为游标分批流式边读边写（零整树常驻内存、预热 URL 采样封顶 `2048`），配合可配置微批有界并发写盘（`STRM_WRITE_WORKERS`，默认 `2–8` 线程）、`_SafeDirCache` 目录级安全解析缓存（先验符号链接逃逸再 `mkdir`）、单次 `os.lstat()` 哈希快路径、写盘中途安全暂停续写与原子紧凑 Manifest/Hashes 持久化；本地 Windows NTFS 20,000 文件实测 8 线程冷写 `5,315 files/s`（堆峰值 `8.36 MiB`）、热差量 `41,996 files/s`；
  - 新增全量 STRM 同步启动前耗时估算（`full_sync_estimate`）与运行中实时 `eta_seconds` 动态倒计时；将 STRM 运维彻底合并精简为单页 5 层工作台（移除仅 2 项的左侧分栏，低频配置/预览/对账/迁移智能折叠），更名「播放直链极速秒开（内嵌防伪文件 ID）」并标注「独立模式推荐开启」，配置变更保存后当页直出 0-API 重写实时进度条与写完弹窗提醒；升级全库 STRM NFO 补全引擎（`strm_scrape/batch_engine.py`）：支持后台异步作业防超时、按作品目录聚合刮削（同剧多集共享 1 次 TMDB/封面、复用本地 `.nfo`）、海报长连接池、3 档并发令牌桶与 429 自适应降速退避、设置页实时进度条与安全暂停/断点续刮；新增网盘定时签到独立开关 `sign_in_enabled`（默认关闭不勾选）并全栈按网盘能力前置区分签到支持度（支持：天翼 189/移动 139/百度/夸克 App 参数；115/UC/阿里/123/光鸭/迅雷隐藏按钮与跳过调度）；新增跨平台 STRM 一键改写与本地 NFO/海报保留迁移向导（支持 CMS/P115StrmHelper/OpenList/CD2 4 级零 API 匹配原地改写+ZIP 备份回滚，以及从只读旧目录同卷硬链/跨卷复制导入 NFO/海报/字幕）；修复手机端看板娘换肤按钮遮挡立绘、Telegram 机器人写锁误报代理故障及诊断页各卡「刷新」无反馈问题。

- **v2.51.0 开源体验 5 批次深度打磨 + External Edge Protocol v1（新增 1 迁移 `20261206_edge_gateway_nodes`，OpenAPI 473 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **Batch 1（前端缺陷与双端体验）**：新增 404 页与历史路由重定向、修复 `/setup`/写操作 403 误跳、替换全站原生 `confirm/prompt` 为 `.modal-surface` 弹窗、收敛设置页单层滚动并修复移动端搜索/捷径裁切与空态引导；
  - **Batch 2（扫盘队列与通知解耦）**：多盘扫盘全量迁入 `BackgroundJobManager`（默认并发 `2`）清零裸线程；`legacy_notify` 读配置无锁化 + 后台通知全面走 `send_runtime_async()` 独立队列短会话，彻底消除首页卡顿；
  - **Batch 3（302 端到端探针、负缓存与 `:8001` 聚合）**：上线 `POST /api/dl2/probe` 4 阶段安全探针（STRM/URL/网盘路径 + HEAD-403 Range 回退 + SSRF 防护 + 5 大规则自诊断）、20s 确定性负缓存与控制面 `:8000` 自动回环聚合 `:8001` 播放指标；
  - **Batch 4（CAS 深度打磨与透明切源）**：优先复用 `lsdir_cache.content_hash`（+ 128 KiB 头微拉）免整片下载秒传、秒传结果非裁剪即时回写 `lsdir_cache`、普通 `/dl2/{drive}/...` 故障透明切至 `.cas` 备源、新增 CAS 资产覆盖率/孤儿清理面板并清零废弃 Go gRPC 死分支；
  - **Batch 5（0→1 开播引导与开源交付）**：服务端直算 5 步开播引导、健康探针/全量自检补齐一键「去修复 →」直达链接、重写 `fork-full/README.md` 并新增开箱 `fork-full/docker-compose.yml`/`.env.example` 与补全 `deploy/*.compose.yaml` 关键环境变量透传；
  - **External Edge Protocol v1**：新增 `edge_gateway_nodes` 表、配对/注册/鉴权握手探针（`__ping__`）/轮换/解析/双进程遥测聚合与缓存失效 Webhook 全套开放协议（见 `fork-full/docs/EXTERNAL_EDGE_PROTOCOL_V1.md`）；
  - **扫盘进度与 STRM 运维专项修复**：修复 115/百度极速扫盘进度回调兼容与逐页上报/暂停响应、网盘卡片双路径透出、STRM 同步直扫 `strm_scan_path` 与静态断点标签、并发扫盘前置提示、115 生活事件三态互斥单选、默认业务目录冲突一键同步，以及 STRM 运维页合并伴随字幕折叠条并重排「主同步 → 目录预览与缓存 → 底部维护/对账」动线；
  - **可视化自定义洗版规则与跨时间智能洗版（零迁移）**：新增 `wash_rules.py` 评分引擎、`upgrade` 智能洗版冲突策略（高优替换并将旧版安全移入 `/冗余/` 台账，失败自动回滚）、可视化洗版规则自定义面板（3 套预设、清晰度/片源排序、DV/HDR/HEVC/压制组加分、体积区间与枪版黑名单），并在监控来源配置补充轮询间隔与分网盘监控策略关系说明。

- **v2.50.1 移动端丝滑度全面升级 + 扩展市场新增 8 套官方精选插件配方至 13 套（零新迁移，Alembic Head `20261206_monitor_source_mode`，OpenAPI 463 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **移动端原生触控、单层流畅滚动与 PWA 秒开**：`AppLayout` 切换 `100dvh` + `overscroll-y-contain` + 路由切页自动回顶；全站 16 个标准功能页统一收敛为单层滚动，彻底消除手机/平板端 `SettingsSubRail` 吸顶功能栏下偏 `24px` 悬空漏内容及桌面端 `PageHeader` 底线横切卡片问题，并修复 `TasksPage` 离线子栏重叠；修复 115 离线不生成生活事件导致的离线目录监控漏检（`scanner.py` 对 `offline_complete` 绕过 `life_event`、`strategies.py` 对 115 `offline` 源及 `/云下载`、`/离线下载`、`/离线磁力` 自动切轻量轮询并同步前端提醒与 `OfflineTasksSection` 文案）；精简 `OrganizeTasksSection.vue` 移除遗留「复用已有监控源」双模式切换，同步修正 `StrmScrapeSection` / `DriveFileTrashDialog` / `CommandPalette` / `useCreateTaskForm` 过时入口指引、设置顶栏更名为「TMDB、搜源与 AI」并澄清 8097 反代路径映射自动识别说明；`globals.css` 去点击灰蓝高亮并启用 `touch-action: manipulation` + `overscroll-behavior: none`，`sw.js` 升级至 `v2.50.1-r5` 对带 hash `/assets/*` 启用 Cache-First 秒开与 HTML Network-First 自动清旧缓存；`FloatingAgentMascot` 接入 `ai_agent_settings` 跨端同步形象并拆分手机端独立尺寸（`44–120px`，默认 `64px`）与桌面端尺寸（`72–156px`，默认 `112px`），修复手机端调节大小无反应并避让底部 Dock；
  - **全站 38+ 弹窗 `dvh` 适配与四大管理页手机卡片流**：全仓弹窗统一 `vh → dvh` 防软键盘遮挡，修复 `SharePreviewDialog` / `CreateTaskPickers` 窄屏固定像素宽横溢，为 `FileManagerPage` / `SubscriptionsHubPage`（5 分表）/ `SyncPage` / `OperationLogsPage`（运行中与历史）落地 `< md` 专属大触控卡片流；
  - **扩展市场官方精选扩容至 13 套（全覆盖 6 分类）**：新增 `emby_daily_digest`（Emby/Jellyfin 每日入库日报）、`subtitle_trigger_bridge`（ChineseSubFinder/Bazarr 字幕触发）、`kodi_library_refresh`（Kodi 局部扫库）、`dingtalk_feishu_bot`（钉钉/飞书加签卡片）、`gotify_ntfy_push`（Gotify/Ntfy 自托管推送）、`homeassistant_announce`（HA 语音/电视播报）、`notion_media_database`（Notion 官方 API 直写）与 `qinglong_batch_runner`（青龙 OpenAPI 任务触发/多站批量签到），全部通过严格 5 层 AST 审计与 `tests/test_curated_plugins_v2501.py` 回归测试。

- **v2.50.0 全局深度审计 14 Blocker + 22 Major 清零 + 统一云盘变更与缓存调度中枢 + 12 项人性化体验升级 + 后端三大统一调度演进（P0–P2）+ 防和谐与追剧脱壳重命名（零新迁移，Alembic Head `20261206_monitor_source_mode`，OpenAPI 463 路由〔新增 `GET /api/dl302/strm/mirror-sidecars/status`、`POST /api/resource-search/sources/tg_user/test`〕，吞错基线 `0/0`，5 项架构门禁全 `0`，隔离回归测试 `211 passed`，前端 `corepack pnpm build` `0` 错误）**：
  - **14 项安全与正确性 Blocker 根治（B-01 ~ B-14）**：`/dl2/` 锚点强制 20-hex HMAC-SHA256 签名防 `?fid=` IDOR 越权且缓存键含 `fid` 隔离防投毒；115/123/阿里 OpenAPI 彻底隔离 Cookie、修复纯 OpenAPI 探活与 `_openapi_request`/`default_drive_id` 缺失并补跨进程令牌锁；百度/115 高速扫盘保护 `excluded_subtrees` 静态归档缓存；Emby/Jellyfin 精确替换 `strm_root_dir` 杜绝双前缀并严禁折叠/删除 `/strm` 根；伴随镜像改为 5 跳手动重定向校验（每跳 SSRF 核验 + 跨源剥离敏感头 + 代理 + 三段短会话异步化）且尊重外层 `PRIORITY_BACKGROUND`；云盘与本地 `mtime_prune` 收紧为仅叶子目录剪枝防 2 层嵌套漏扫；115 监控源父子重叠去重零 `IntegrityError`；Telegram 个人号统一会话锁、`monitored=0` 拒绝退化私聊、`all` 排除 1:1 私聊与真实 `get_me()` 探活；`lsdir_cache` 全 SQL `LIKE` 转义 `_/%` 防误删兄弟目录；115 生活事件 180s 复制延迟留存、拒收未来/毫秒 `since_ts`、`truncated` Fail-Closed、三态目录解析不误删缓存、同批改名同步迁移 `dir_fid_cache` 与三段短会话解耦；
  - **统一云盘变更与缓存调度中枢**：`cache_freshness_coordinator.py` 升级为单一变更调度中枢（`ChangeEvent` / `emit_change_event` / `notify_mutation`），统一汇流站内写路径、115 生活事件、本地 `watchdog` 与撞错自愈，精准分派缓存刷新、监控整理唤醒（屏蔽自激/离线提交源）与增量 STRM/伴随/Emby 链路，`/api/diagnostics/status` 补全全部子系统实时遥测；
  - **22 项可靠性修复 + 12 项 UX 升级（M-01 ~ M-22 / UX-01 ~ UX-12）**：拦截本地 `../` 越界与 `BDMV` 绕过、统一 UTF-8 >240B 同 stem 截断槽位、声明式备份纳入 `dl302_settings`（脱敏/保留 `dl2_url_token`）与 `extra_config_json`/`monitor_mode` 校验、修复编辑监控整理任务清空 `video_exts` 的隐藏 Bug；前端落地伴随镜像完整操作卡与异步进度、Emby `strm_path_map` 实时预览与结构化刷新日志、115 生活事件回溯补同步/重置游标/骨架屏、监控源账号下拉与策略预览、TG 隐私护栏与内联测试检索及站内 `v2.50.0` 用户手册；
  - **Item 22 P0–P2 后端三大统一调度与前端可观测性**：新增 `services/post_ingest_pipeline.py`（6 阶段确定性防抖 DAG：`STRM → Sidecar → NFO → Emby/Media 单刷 → CAS → Prewarm`，收敛 9 处入口及旧 shim，暴露 `/api/diagnostics/status -> post_ingest`）；增强 `BackgroundJobManager`（`submit_ephemeral` 4 线程轻量池、嵌套死锁守卫、`on_cancel` 锁释放与 `BackgroundJobExecutorProxy` 兼容代理），完成 Tier 1/Tier 2/零散线程迁入使模块级 `ThreadPoolExecutor` 降至 `5` 个（`<= 5`）且业务层裸 `threading.Thread` 清零，同步刷新 `/api/system/overview` 缓存命中队列计数与 `DiagnosticsSection.vue`/`HomePage.vue` 队列卡；新增 `services/outbound_probe_coordinator.py`（8 线程有界探测池 + 域信号量、跨模块 Single-Flight 合并、TMDB 429 `Retry-After` / TG `FloodWait` / 搜源超时熔断冷却），接入 `resource_search`（含 `/api/resource-search/health?force=true`）、`drama_share_autoupdate`、`tmdb_cache`、`media_discovery`、`magnet_subscriptions`、`share_preview_batch` 并在 `ResourceSearchDialog.vue`/`ResourceSearchSection.vue`/`DiagnosticsSection.vue` 展示熔断冷却倒计时；
  - **Item 23 防和谐命名、`MMDD期` 与追剧脱壳重命名 + 线上热修**：`identify_normalizers.py` + `identify.py` + `guessit_fallback.py` 新增汉字间 `!@#$%^&*` 清洗、防和谐信号触发的拆字还原（`其月→期` 等）、括号混淆片名抢救（`H【后!@会!#友!&其月】`）与 4 位 `MMDD期` 综艺期号解析（排除 `19xx`/`20xx`）；`drama_executor.py`（`_sync_share_dir` TMDB 子目录重命名 + 单壳自动脱壳直存 `savepath`，保留 `Season 01` 与多目录）与 `task_share_preview.py`（标注「将自动递归转存（脱壳）」）联动生效；同步修复确认弹窗落出视口（`globals.css` + `AlertDialogContent.vue`）及移动云盘 139 同步转存 `_sync` 误调 `/hcy/task/get` 报错 `00010014`（`cloud139_adapter.py` + `drama_executor.py`，保持 `query_task()` Fail-Closed，并补齐夸克/UC `*_sync_` 合成 ID 前置短路双保险）。

- **v2.49.1 深度复审收口 + STRM「同步与巡检」方案 A 单页三层工作台 + 7 项人性化 UX 升级（零新迁移，Alembic Head `20261206_monitor_source_mode`，OpenAPI 461 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **STRM「同步与巡检」方案 A 单页平铺**：取消 4 项二级胶囊分栏，改为同页三层呈现——顶部「全量/增量同步」主卡（高级参数默认折叠）、中间「死链巡检 | 孤儿回收」双列并排、底部「目录预览与缓存」「三方差集对账」默认折叠按需懒加载（0 首屏重请求，保留深链定位）；
  - **复审 2 Blocker + 5 Major 清零**：修复 `flat` 布局 115 删/移目录误删他盘 `.strm`（B-1）、115 扁平二次扫抹除纯中间目录行（B-2）、全栈统一 `life_delete_sync_strm` 默认 `False` 与 `default_config` 补齐（M-1）、修复写锁 key 为 `normalize_account_key` 并补双开互斥（M-2）、协调 STRM 全量/增量锁与排除路径（M-3）、空目录 `children_count=0` 秒返缓存（M-4）、`/files/browse` 与 `/{id}/files` 短会话释放 DB 跨网盘 I/O（M-5）及 115 `20130827` 排序自适配（U-7）；
  - **7 项人性化体验升级（U-1 ~ U-6）**：`Cloud115LifeDialog` 对齐 `.modal-backdrop` + `Esc` + 一键跳编辑；`DriveAccountSheet` 拆出独立「115 生活事件与极速建库」折叠区；`Cloud115DirPickerDialog` 升级缓存秒开 + 搜索过滤 + 原地新建子目录 + 防乱序；未启用 115 补「前往启用 115 →」直达按钮；`FileManagerPage` 增超上限常驻提示与切目录柔和过渡；`SettingsSubRail` 补小屏横向吸顶。

- **v2.49.0 115 扁平全量极速建库 + 增量 O(1) 直写 `.strm` + 可选实时守护器 + 10 大网盘分盘目录浏览架构与风控阈值重构 + 交互打磨（零新迁移，Alembic Head `20261206_monitor_source_mode`，OpenAPI 461 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **115 性能三件套**：新增 `show_dir=0 & cur=0` 扁平全量极速建库（`lsdir_engine/cloud115_fast.py`，含 `**` 风控拦截与 Fail-Closed 回退 BFS）、生活事件增量 O(1) 直写/迁移/（可选）删除 `.strm`（`dl302_strm_parts/incremental_ops.py` + Emby 脏目录局部刷库）及可选高频实时守护器（`lsdir_engine/life_115_daemon.py`，`15–120s` 热唤醒、接入 `/api/diagnostics/status`）；
  - **10 大网盘分盘目录浏览速度与风控阈值重构**：消除 `_resolve_source()` 全表 `GROUP BY`、`_cache_rows_for_dir()` 整棵子树加载及 `_refresh_single_cloud_dir()` 逐级从 `/` 寻 `fid` 三大慢源，全面切至 `(account_id, parent_fid)` 复合索引 + 列投影 + 缓存 `fid` 复用；在 `profiles.py` 为 10 大网盘逐盘定制目录寻址模式（`id` / 百度 `path`）、根标识、风控等级、冷热软 TTL、刷新冷却与单页交互上限，接入 `PRIORITY_INTERACTIVE` 与 `account_health_gatekeeper` 冷却熔断保护并修复前端后台刷新双发；
  - **交互体验升级**：监控策略下拉框增加大白话说明、适用网盘与错选提醒；离线下载/磁力订阅/广告过滤 3 处新增居中毛玻璃 115 目录选择弹窗（未启用 115 提示先登录并一键跳转）；修复磁力订阅页下滑时顶栏切换条与左侧栏滚出视野的问题。

- **v2.48.1 115 生活事件完整协议与语义引擎（对标 `p115client` / `P115StrmHelper`）+ `tg_user` 探活与前端修复（零新迁移，Alembic Head `20261206_monitor_source_mode`，OpenAPI 461 路由〔新增 `GET /api/drive-accounts/{account_id}/115-life-status`、`POST /api/drive-accounts/{account_id}/115-life-check`〕，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **115 真实协议与 405 双向容灾**：修正生活事件端点为 ProAPI（`proapi.115.com/ios/behavior/detail`）为主、WebAPI（`webapi.115.com/behavior/detail`）兜底，支持 `from_id + begin_time` 双游标逆序分页、当天 `date` 加速、ProAPI 连续 3 次 405 自动切 24h WebAPI 兜底、`calendar/setoption` 自动开启「最近操作」及 `get_dir_path_by_cid()` O(1) 反查未知目录路径；
  - **全事件分类语义落库与一键体检弹窗**：按发生时间正序精准处理新增/接收分享/复制（完整元数据直接 O(1) 入库免 `ls_dir`）、目录/文件移动与改名（SQL 批量迁移后代路径）、精准删除（未知 `fid` Fail-Closed 不误删），落库后同时联动异步 STRM 重建与 115 监控整理源唤醒；115 账号卡片展示游标时间/通道状态并新增居中毛玻璃「生活事件」诊断与事件流水弹窗；
  - **`tg_user` 探活与周边 UI 修复**：补齐 `probe_resource_search_health` `tg_user` 专属分支防误报异常、修正「前往 TG 绑定 →」路由至 `/settings?section=notifications&channel=telegram`、展示已选监控频道数与在线复用状态，并同步磁力订阅源选项与站内文案。

- **v2.48.0 分网盘自适应监控整理引擎 `MonitorStrategy` + Telegram 个人号资源搜索源 `tg_user` + Phase 1–3 全量收官打磨（新增 1 迁移 `20261206_monitor_source_mode`，OpenAPI 459 路由，吞错基线 `0/0`，5 项架构门禁全 `0`，新增 `watchdog==6.0.0`）**：
  - **分网盘自适应监控整理引擎**：`monitor_sources` 新增 `monitor_mode`（默认 `auto` 自动择优、可手动切回 `full_poll`），落地 115 生活事件驱动（补全 `14` 分享转存/`18,23` 复制/`20` 改名，无变更 0 次列目录 + 6h 全量对账）、本地 `watchdog/inotify` 实时监听 + 防抖、天翼/移动/阿里目录 `mtime` 剪枝（阿里 OpenAPI 额外启用 `openFile/search` 短路）、百度非根目录 `listall` 时间倒序、以及全网盘通用「站内写后事件 8 秒防抖直推唤醒（防自触发死循环）」；
  - **已绑定 TG 个人号接入资源搜索源（`tg_user`）**：复用后台长驻 MTProto 连接防 `AuthKeyDuplicatedError` 踢号，支持「仅已选监控频道 / 全部对话」检索范围与 FloodWait 熔断退避，打通新建追剧搜源、自动搜源追更与资源搜索配置页；
  - **Phase 1–3 收官打磨（D-1 ~ D-6）**：115 `life_behavior` 定时增量轮询 Job + 路由短会话解耦 + 115 卡片「秒级增量」按钮；主扫盘循环目录级 `mtime` 剪枝（天翼/115/移动/阿里省 ≥70% 请求）；`:8001` `PlaybackStateWatcher` 边界加固与健康观测；网盘弹窗折叠 OpenAPI/实验开关；伴随元数据同主干名封面匹配 + 前端「预演镜像」摘要条；前端离线 OpenAPI 类型快照刷新至 `459` 路由。

- **v2.47.1 Phase 3 伴随元数据限速去重镜像 + Emby/Jellyfin 变动目录精准局部刷库（零新迁移，Alembic Head `20260915_lsdir_cache_pick_code_hash`，OpenAPI 459 路由〔新增 `POST /api/dl302/strm/mirror-sidecars`〕，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **伴随字幕 / NFO / 海报限速去重镜像**：新增 `dl302_strm_parts/sidecar_mirror.py` 与开关 `strm_mirror_sidecars`（默认关闭）及手动接口 `POST /api/dl302/strm/mirror-sidecars`，零额外列目录 API，仅对已有本地 `.strm` 目录限速（0.6s/项、单批 ≤200、体积 ≤20 MiB、同名同大小去重、SSRF 与路径安全校验）镜像 `.ass/.srt/.vtt/.sup`、`.nfo` 与标准影视海报；
  - **Emby / Jellyfin 变动目录精准局部刷新**：新增 `dl302_strm_parts/media_refresh.py` 与开关 `strm_auto_refresh_media`（默认关闭），在 STRM 增量落盘后按变动目录折叠去重（上限 30 目录）发送 `POST /emby/Library/Media/Updated`（Jellyfin 404 自动回退 `/Library/Media/Updated`，区分 `Created/Deleted`），绝不触发 PB 级全库扫描；前端「STRM 开关与配置」同步上线双开关与「立即镜像字幕/NFO」按钮。

- **v2.47.0 Phase 2 PB 级协议跃迁：115 官方 OpenAPI + 生活事件秒级增量、123 OpenAPI V2、阿里 OpenAPI 列目录、百度二级分治 `listall` 与 `.strm` 可选 `?fid=`/`?pc=` O(1) 秒播锚点（零新迁移，Alembic Head `20260915_lsdir_cache_pick_code_hash`，OpenAPI 458 路由〔新增 `POST /api/drive-accounts/{account_id}/115-life-delta`〕，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **115 官方 OpenAPI + `life_behavior` 秒级增量**：`cloud115_adapter` 支持可选 `open_access_token`/`open_refresh_token` 优先走 `proapi.115.com/open/ufile/{files,downurl}`（`limit=200` + 401 自动 `refreshToken` 续期落库 + 无缝回退 Web）；新增 `lsdir_engine/delta_115.py` 与 `POST /api/drive-accounts/{account_id}/115-life-delta`，通过生活事件时间线定向单层刷新变动目录并 Fail-Closed 推进游标；
  - **123 官方 OpenAPI V2**：`pan123_adapter` 支持可选 `open_client_id`/`open_client_secret` 走 `open-api.123pan.com/api/v2/file/list`（`lastFileId=-1` 终止、过滤 `trashed==1`）与 `/api/v1/file/download_info`（`accessToken` 5 分钟预过期复用），解锁 `/dl2/123/` 按 `fid` 直取加速并保留 Web 自动回退；
  - **阿里 OpenAPI 列目录 + 百度二级分治 `listall`**：`aliyun_adapter` 开放 `open_access_token` 配置并在 `ls_dir` 优先走 `openFile/list`（`limit=200`）；`baidu_adapter` + `lsdir_engine/baidu_fast.py` 支持可选 `fast_listall_enabled` 二级目录分治批量拉取（严禁根目录裸扫、超页 Fail-Closed 自动回退 BFS）；
  - **`.strm` 可选 `?fid=`/`?pc=` O(1) 秒播锚点**：新增配置开关 `strm_embed_fid_anchor`（默认关闭）与前端设置开关；开启后独立模式为 ID 型网盘 `.strm` 附带 `?fid=`（115 同步带 `&pc=`），`/dl2/` 在通过 `token` 鉴权后跳过 `lsdir_cache` 查表 O(1) 直取上游直链，锚点失效自动回退 DB 缓存/路径查找。

- **v2.46.3 全站弹窗 1:1 统一「手动整理」清透雪白质感 + SOCKS5 自动升级 `socks5h://` 远端 DNS + 离线磁力目录过滤不支持离线网盘（零新迁移，Alembic Head `20260915_lsdir_cache_pick_code_hash`，OpenAPI 457 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **全站弹窗视觉 1:1 对齐「手动整理」**：在 `globals.css` 全局下沉零模糊清透遮罩 `.modal-backdrop`、`.modal-surface::before` 顶部高光线、`.modal-header` / `.modal-footer` / `.modal-inset` / `.modal-btn` 以及弹窗内纯白 `#ffffff` + `#cbd5e1` `rounded-xl` 表单控件样式；重点精修「编辑追剧任务」「编辑监控与整理任务」「编辑同步任务」并全仓统一 38+ 弹窗遮罩；
  - **SOCKS5 代理自动远端 DNS 解析（`socks5h://`）**：`core/outbound.py` 与 `telegram_bot/client.py` 自动将 `socks5://` / `socks4://` 透明升级为 `socks5h://` / `socks4a://`，根治 Telegram 机器人及 TMDB 在国内网络下填写 `socks5://` 遭遇本地 DNS 污染报错；
  - **离线磁力目录网盘精准过滤**：`OrganizeTasksSection.vue` 切换「离线磁力目录」时自动过滤掉不支持离线下载的网盘（如夸克 / UC / 阿里 / 光鸭 / 移动 139），仅展示支持离线下载的网盘并自动修正默认选中项。

- **v2.46.2 PB 级大盘扫盘页面假死 / 误报断点 / 卡进程根因清零（零新迁移，Alembic Head `20260915_lsdir_cache_pick_code_hash`，OpenAPI 457 路由〔新增 `POST /api/dl302/strm/sync/accounts/{account_id}/pause`〕，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **DB 写锁与事务止血**：`upsert_drive_account_lsdir_items` 差集回收由全表扫描升级为 `(account_id, parent_fid)` 索引 + SQLite `(account_id, full_path)` B-tree 跳扫（`O(D log N)`，单次跳过十万级有效子树），收紧攒批为 `8–12 目录 / 400–600 条`；`run_strm_sync` 扫盘前抽离纯值快照并立即提交释放长事务；`get_dl302_strm_summary` 增加 `(mtime_ns, size)` Manifest 缓存；`pan123` 限流不双打备用路径并统一 `(10, 25)` 分离超时；
  - **活跃扫盘与断点彻底分离**：`get_active_strm_sync_job` 将 `_running_accounts` 中正在活跃扫盘的账号分离至 `running_scans`（带实时进度与一键安全暂停），不再误报为“未完成断点”，且点击继续遇运行中账号立即友好返回不卡 60 秒；
  - **前端防空白假死**：`SettingsPage.vue` 8 大懒加载分片补齐骨架屏、错误重试与升级后旧 Chunk 404 自动热刷兜底；`useDl302State.ts` / `Dl302Section.vue` 按页面 `mode` 精准按需加载（`播放与 302` 不再误发重型 STRM 审计/同步查询）。

- **v2.46.1 PB 级大盘内核换血 + DriveOp 统一运行时中间件 + 8 盘独立扫盘引擎 + 差量 STRM 防 Errno 36 + 302 双进程物理隔离（新增 1 迁移，Alembic Head `20260915_lsdir_cache_pick_code_hash`，OpenAPI 456 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **止血修复**：`dl302_strm` 超长文件名按 UTF-8 字节安全截断防 `[Errno 36]`（`.strm` 内容保留完整直链）、`PATCH /api/dl302/config` 异步单飞重建、`nfo.py:901` 传参修正、115 数值时间戳兼容；
  - **`DriveOp` 统一网盘内核**：消灭 115 三重叠睡与锁内 sleep 阻塞 302，落地非阻塞优先级 AIMD Pacer（遵守 `Retry-After`）、结构化错误分类 + 账号级风控熔断器、`SingleFlight` 请求合并、Emby `ffprobe` 扫库风暴护盾、115 `**` 风控目录硬锁禁删孤儿与全 10 盘 `pool_maxsize=32` 连接池加固；
  - **8 盘独立扫盘引擎 & 索引升级**：新增 `services/lsdir_engine/{profiles,pipeline}.py`（10 盘独立 QPS/并发/攒批事务 + 单账号进阶覆写 + `GET /api/drive-accounts/scan-profiles`）、天翼 `pageSize` 自适应与真实条数终止、百度 `limit=1000`、115 `limit=1150` + 去 `record_open_time=1` + 持久化 `pick_code`/`content_hash`（`/dl2/115/` 省 50% API）、目录改名 SQL 前缀迁移与 `IN` 分片；
  - **STRM 差量 Diff 与双进程物理隔离**：新增哈希快照跳过 5 万次 `read_text` + `os.scandir`；容器默认拆分为 `uvicorn-control (:8000)` 与 `uvicorn-playback (:8001)` 双进程（Nginx 分流 `/dl2/`、`/dl/`、`/dav/`、`/api/dl2/`，支持 `DUAL_PROCESS_PLAYBACK=0` 退回单进程），`/api/health/probes` 真实探测 `:8001` 存活。

- **v2.46.0 插件扩展中心二期：6 大业务分类 + `organize` 整理入库 / `schedule` 独立定时触发引擎 + 首页开播引导永久关闭（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 455 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - 新增 `services/plugin_triggers.py`，将插件展示统一收口为 6 大业务场景分类（整理与清洗 / 通知与播报 / 媒体库与挂载 / 账本与记录 / 定时与签到 / 联动与工具）与 4 种触发器（`cas` / `sync` / `organize` / `schedule`），接入监控/手动整理完成回调、APScheduler 独立 Cron 热重载与调度日历，并新增 `POST /api/plugins/{plugin_key}/run` 立即运行接口；
  - 扩展市场支持 `kind=all` 统一全览、新增 `organize_ledger_webhook` 与 `daily_http_checkin` 官方精选模板，AI 一句话生成支持 `auto` 智能识别触发时机与 4 类模板下载；`HomePage.vue`「4 步开播引导」新增 `×` 永久关闭（支持在「自定义首页」恢复）。

- **v2.45.9 内置插件极简精简 + 废弃依赖清理与镜像瘦身（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 454 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - 将 `emby` / `plex` / `fnv` / `fnv_refresh_v2` 四个外部媒体服务器驱动下沉至 `services/media_post/drivers/`（「媒体库与刮削补全」100% 无损），移除废弃的 `alist` / `aria2` 内置插件，内置插件精简收敛为仅保留 `auto_unarchive` 与 `openlist`（升级自动清理 DB 旧插件残留行）；
  - 从 `backend/requirements.txt` 移除已废弃的 `grpcio` / `protobuf` 与重复 `pymysql`，精简容器镜像体积与安装耗时。

- **v2.45.8-audit 全局代码与安全深度审计 Batch P0 + P1 + P2（含 P2-R1~R3 微收口）+ Batch UX 6 项打磨（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 454 路由，吞错基线 `0/0`，5 项架构门禁全 `0`，全量隔离 `pytest` 全绿）**：
  - **Batch P0（安全/防误删/SSRF）**：加固 `dl2_url_token` 鉴权、AI 高危强制 Web 审批、声明式导入白名单与嵌套密钥跨源防继承（含 `webdav_server_config.allowed_roots` 相对目录豁免）、`Path.resolve()` + `is_path_within()` 路径边界、百度路径型 `fid` 防误删与 DNS SSRF（云元数据/回环/`::ffff:`）防护；
  - **Batch P1（MySQL/并发/适配器）**：MySQL 8.0 `READ COMMITTED` + 读写超时 + Token 锁原子 CAS + 反射原样迁移；拆除 `/dl2/` 与 `/dav/` 嵌套连接池签出；补齐 `cache_freshness_coordinator`、PB 级 `visited_shards` 保序与分片 sha256 校验、5 处写锁闭环与十大网盘适配器（天翼/百度/123/115/夸克/移动 139/光鸭）可靠性加固；
  - **Batch P2 + P2-R1~R3（核心业务/前端/Nginx/Compose/全量测试与复审微收口）**：补齐 `/dl2/`、`/dav/`、流式续签与 `native_cas` 全链路防双重/三重 `unquote()`、流式代理/反代/WebDAV/STRM 缓存（含 `invalidate_strm_prefix_audit_cache` 加锁）与 O(1) 单文件预览、`123pan`/`aliyun` CAS 源/目标能力矩阵、`native_cas`/`cas_automation` 与追剧/整理/回滚/软删局部清缓存/观测无伪绿与 5,000 行主键游标及 `library_health` `_escape_sql_like`；修复前端 8 处路由/并发/轮询缺陷；Nginx 封堵 `/api/{dl302,notifications}/internal/` 并恢复 `python_backend` `keepalive 32`；Compose 端口统一对齐 `8097`、默认 `DRIVE_CREDENTIALS_ENCRYPT_ALL=1`；清理残留 `backend/Users/`、14 个遗留工作流测试与 `Dockerfile` 过时描述并恢复全量隔离 `pytest` 全绿；
  - **Batch UX（前端丝滑度与新手易用性 6 项打磨，纯前端零新依赖）**：`SettingsPage` 8 子区块按需懒加载、`HomePage` 可折叠「4 步开播引导卡」、网盘「进阶选项」折叠与 302/CAS/反代白话副标 + `SetupPage` 一键复制查日志命令、`OrganizeTasksSection` 3 张一键场景预设卡 + 实时样例目录树预览与恢复默认、3 大高频表单脏态防误关确认与报错一键修复跳转、`DocsPage` 补齐「3 分钟开播指南」与「5 大常见排障速查」、悬浮 AI 状态点绑定真实可用态及 `HeaderShortcutsPopover` 沙盒弹窗对齐 `.modal-surface`。

- **v2.45.8 后端三大核心引擎纯拆薄模块化重构 + 账号级 STRM 输出子目录版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 454 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - 拆薄 `dl302_strm.py`（4,266 → 2,391 行 + `dl302_strm_parts/{audit,preview,jobs}.py`）、`dl2_redirect.py`（2,826 → 1,194 行 + `dl2_redirect_parts/{primitives,router,prewarm}.py`）与 `library_repair/service.py`（2,690 → 1,440 行 + `library_repair/{jobs_store,helpers,rollback}.py`），原入口完整保留 façade 聚合导出与动态回调，100% 兼容外部调用与测试 monkeypatch；
  - 新增账号级可选「STRM 输出子目录（`strm_output_subdir`）」（10 盘全支持、零迁移、严格防路径穿越）：仅扫 `/video` 等子目录时可自定义本地输出子目录（如 `video` 或 `123/video`），全布局支持且不改变直链 URL，同步对齐 NFO 落盘路径与前端「一键复用扫描目录名」。

- **v2.45.7 静态大库父目录 mtime 低频轻探针 + PB 级后台全量前缀审计 + 静默吞错清零 `0/0` 版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 454 路由，吞错基线 `0/0`，5 项架构门禁全 `0`）**：
  - **静态大库父目录轻探针**：新增 `static_library_probe.py`（默认关闭、热加载调度、单层 `ls_dir` 0 递归探测、写锁互斥避让、命中变更防抖补刷与诊断指标），新增 `GET/PUT /api/dl302/static-probe` 与 `POST /api/dl302/static-probe/run`；
  - **PB 级异步全量前缀审计**：新增 `POST/GET /api/dl302/strm/prefix-audit/jobs` 与 `/cancel`（0 DB 长连接、流式 `O(1)` 内存、单飞防重入、完成后回填缓存），登记 `STATIC_PROBE_CONFIG_INVALID` 与 `STRM_PREFIX_AUDIT_JOB_NOT_FOUND`；
  - **全仓静默吞错彻底清零**：清零全仓 37 文件剩余 49 处历史静默 `except`，`swallow_baseline.json` 永久锁死在 `0/0`。

- **v2.45.6 PB 级连接池雪崩全链路止血 + 智能缓存新鲜度协调器全量接线 + 200 万分片断点/游标分批防 OOM + 液态玻璃 AI 胶囊版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 449 路由，吞错基线 `49/54`，5 项架构门禁全 `0`）**：
  - **PB 级 MySQL 连接池雪崩止血**：`/strm/preview` 与 `/strm/prefix-audit` 释放长 DB 会话并引入 O(当前层) 逐层浏览、Single-Flight、TTL 缓存、抽样上限、并发信号量（`429 STRM_PREVIEW_BUSY`）与 60s 游标媒体计数缓存；`drive_account_lsdir_scan.py` 将本地 DB 异常与上游网盘风控彻底隔离并支持失败目录队尾重排队；`http.ts` 拆除超时指数递归重试炸弹并给预览/审计加 `AbortController` 与互斥锁；
  - **PB 级异步刷新、200 万分片断点与游标防 OOM**：`POST /api/drive-accounts/lsdir-cache/refresh` 默认异步返回 `job_id` 并新增进度查询路由（线程调度下沉服务层）；`pending_queue` 与 `visited_keys` 双分片支持 200 万目录零截断；心跳放宽至 24h/12h 并支持中途 Auth 自动续签；`dl302_strm.py` 改为 5,000 行主键游标分页与流式孤儿对账；MySQL 开启 `pool_use_lifo=True`（默认池 `20+30`）；
  - **智能缓存新鲜度协调器全接通**：新增 `cache_freshness_coordinator.py` 并接入 10 个核心业务模块、4 个前端选目录弹窗（`intent: 'dir_picker'` 45s 自动单层快刷）、`/dl2/` 外部改盘撞错自愈及 `/api/diagnostics/status` 指标面板；
  - **自检清零与视觉打磨**：修复 `drive_accounts.py` 漏导 `Any` 并补齐本地 `check_static_f823.py` 局部注解检查；`FloatingAgentMascot.vue` 焕新为极简液态玻璃 AI 胶囊（线框小机器人 + `AI` 字标）。

- **v2.45.5 网盘目录 5→2 自动动静分离推导 + 10 盘路径入口补齐 + 监控弹窗可视化选目录版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 448 路由，吞错基线 `50/54`，5 项架构门禁全部通过）**：
  - **网盘账号目录减法与自动推导**：`dl302_settings.py` 支持下方 3 个高级路径留空时自动由上方 `default_transfer_dir` / `default_library_root` 推导动静分离与 STRM 扫描路径；`DriveAccountSheet.vue` 展示实时生效路径预览条、默认折叠高级路径面板、提供新版路径说明卡与「一键套用动静分离 / 恢复自动推导」按钮；
  - **10 盘路径入口全齐与 302 驱动覆盖**：为 `123pan` / `aliyun` / `baidu` / `xunlei` 4 个适配器补齐缓存与 STRM 路径字段，并将 `123pan` / `aliyun` 纳入 `list_supported_dl302_drivers()` 概览（`supports_302=True, supports_cas=False`），顺手消除 `pan123_adapter.py` 2 处静默吞错（基线降至 `50/54`）；
  - **监控任务弹窗可视化选目录**：`OrganizeTasksSection.vue` 为「监控源目录」与「目标根目录」增加选目录图标与居中毛玻璃目录树选择器（支持云盘与本地双端浏览及云端实时刷新）。

- **v2.45.4 全站居中毛玻璃大圆角弹窗统一版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 448 路由，吞错基线 `52/54`，5 项架构门禁全部通过）**：
  - **底层弹窗基座与确认框统一**：`globals.css` 升级 `.modal-surface`（`rounded-[24px] sm:rounded-[28px]` 毛玻璃高光卡片 + `.fade-*` 全局淡入缩放动效），同步对齐 `AlertDialogContent.vue` 与 `MonitorModal.vue`，自动带动全站 30+ 弹窗统一为「手动整理」视觉风格；
  - **9 处业务右侧抽屉全部改为居中宽弹窗**：涵盖目录页「整理冗余区」/「整理历史回滚」、追剧/同步新建、网盘诊断、插件配置、TMDB 缓存详情、操作日志详情、媒体刷新日志、监控运行与人工识别纠正（移除最后 1 处业务 `<Sheet>`）；
  - **5 处 `Teleport` 修复与 17 处独立弹窗对齐**：修复 5 处弹窗被顶栏截断问题，并统一其余 17 处高频独立弹窗的 `.modal-surface`、遮罩模糊与 `z-index` 层级（业务侧滑抽屉与未 `Teleport` 业务弹窗全部清零）。

- **v2.45.3 后端结构加固 + 首号巨石 `telegram_bot/handlers.py` 拆薄 + 文件管理单面板与 WebDAV 弹窗修复版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 448 路由，吞错基线 `52/54`，5 项架构门禁含 `NO_CORE_IMPORT_SERVICE=0`）**：
  - **6 处云盘写入口闭环**：`drive_trash` / `library_delete` / `renumber` / `library_migrate` / `sync_executor*` / `native_cas` 全面接入 `account_write_coordinator` 分阶段短锁与写代际推进，流式传输/算哈希绝不占锁，CAS 单备源超时跳过不中断全局；
  - **优雅停机与线程池懒重建**：`dl2_reverse_proxy.stop_reverse_proxy()` + `native_cas` / `tmdb_cache` / `media_discovery` / `custom_plugins` / `telegram_capture` 全部支持锁内置 `None` 幂等停机与提交懒重建，统一挂入 `main.py` lifespan shutdown；
  - **分层解耦与有界内存**：清零全部 6 处 `core -> services` 反向依赖并锁死 `NO_CORE_IMPORT_SERVICE=0` 硬门禁；收紧 `dl2_redirect._ADAPTER_INIT_LOCKS`（512）与 `webdav_accounts` 鉴权缓存（1024）/失败限流（4096）；
  - **巨石拆薄与前端收口**：`telegram_bot/handlers.py` 由 4,036 行纯拆薄至 447 行核心 + 6 领域 Mixin + `handlers_helpers.py`（87 方法 0 遗漏，吞错降至 `52/54`）；`FileManagerPage.vue` 收敛为全宽单面板 + 工具栏「整理冗余区」抽屉；`Dl302WebDavPanel.vue` 子账号弹窗改为 `<Teleport to="body">` `z-[90]` 修复顶栏遮挡，`webdav_service.py` 过滤根目录 `.` / `_` 内部备份目录。

- **v2.45.2 MySQL 8.0 迁移脚本与外键清理热修版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 448 路由，吞错基线 `53/54`）**：
  - 修复 `migrate-to-mysql.sh` 残留已删除 Go `/app/dl302` 校验导致的 `[FATAL] 未找到 dl302 二进制` 报错，收敛为 `[1/2] alembic upgrade head` + `[2/2] app.db -> MySQL` 并保留纯 Python CAS 本地 WAL `data/dl302.db`；
  - 统一 `20260904_fk_orphan_cleanup.py` 与 `20260905_audit_actor_orphan.py` 全阶段方言标识符引用，并将自引用外键派生表升级为 `SELECT DISTINCT` 强制物化（彻底规避 MySQL 8.0 `derived_merge` Error 1093）。

- **v2.45.1 内置 `:8097` Emby/Jellyfin 302 反代 `PlaybackInfo` 外网改写 + `strm_path_map` + Lucky 真实 IP 识别 + 站内用户手册「外网播放三大方案」保姆级教程（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 448 路由，吞错基线 `53/54`）**：
  - **`:8097` Emby/Jellyfin 反代闭环**：支持外网 `PlaybackInfo` 自动改写（关闭 `.strm` 的 `SupportsDirectPlay`、脱敏内网 IP/Token、引导走 `/Videos/{id}/stream` 触发 307 直连网盘 CDN）、`strm_path_map` 容器路径前缀映射（最长前缀优先 + `StrmRootDir` 自动回退）、多版本 `MediaSourceId` 匹配与 Lucky/Nginx/FRP 前置反代 `X-Forwarded-For` / `X-Real-IP` 真实外网 IP 识别（公网直连防伪造），实现 `.strm` 保持内网 IP 一字不改也能外网 Emby 302 秒播；
  - **面板与用户手册全面升级**：`Dl302ReverseProxyPanel.vue` 展示实时监听状态、热重载按钮、`rewrite_playback_info`、`strm_path_map` 与 Lucky 速查卡；`DocsPage.vue` 新增「外网播放三大方案保姆级教程（`#external-playback`）」并补全 CAS 自动化与 `:8097` 反代参数详解。

- **v2.45.0 CAS 自动化增量 + 内置只读 WebDAV（`/dav/`）外网免反代 302 直连 + 全站左侧轻竖栏收官版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 448 路由，吞错基线 `53/54`）**：
  - **CAS 自动化（默认关闭）**：新增 `cas_automation.py` + `Dl302CasAutoCard.vue`，支持入库 60s 防抖增量（追剧/监控整理/跨盘同步自动聚合触发）与夜间低峰定时补漏（接入调度日历），配备 `fast_compute_only` 零流量、单轮文件/GB 预算上限、低峰时间窗、写协调锁互斥 4 道护栏，并支持限定秒传备源盘（189/139）；
  - **内置只读 WebDAV（`/dav/`）**：新增 `webdav_service.py` + `webdav_accounts.py` + `Dl302WebDavPanel.vue` + Nginx `/dav` 反代，仅暴露 `StrmRootDir` 融合媒体库（隐藏 `.strm` 映射真实视频名与缓存体积 + 本地 NFO/海报/字幕直出，扫库 0 网盘 API 请求）；支持多套独立只读子账号（目录白名单 + IP 限流防爆破 + 保护 FRP/家宽上行的「仅真 302 直连」开关 + `.cas` 302 备源自动提权），专项兼容 Infuse / VidHub / SenPlayer / Fileball / AfuseKt / Kodi / PotPlayer / RaiDrive，内置 Lucky / FRP 最小权限模板与一键自检；
  - **全站左侧轻竖栏收官**：合并全站 8 大主功能页（文件管理、运维与日志、订阅中心、追剧任务、监控整理、媒体目标、Telegram、STRM 运维）统一采用 `SettingsSubRail`。

- **v2.44.3 系统设置左侧轻竖栏边框与全高分割线补齐版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `54/54`）**：
  - 补齐 `SettingsSubRail.vue` 选中项 1px 边框 + 浅灰/深曜石柔底卡片、顶部横向分隔线与全高右侧竖向分隔线（`lg:items-stretch`），加宽左栏至 `216px` 消除标题截断，并清理「识别与命名中心」底部多余的「TMDB 密钥 / 二级分类规则」遗留跳转。

- **v2.44.2 系统设置统一左侧轻竖栏（`SettingsSubRail`）三级导航版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `54/54`）**：
  - 新增通用组件 `SettingsSubRail.vue`：桌面端（`lg:`）在 `PageFrame` 左侧提供 `196px` 无底色轻竖栏（`1px` 右分隔线 + 香槟金选中竖条 + 标题 + 一句短说明 + 状态点），移动端（`< lg`）自动退化为单行横滑底线 Tab（隐藏副标题），完整兼容明暗双主题；
  - 统一接入全部 7 个含子分区的系统设置模块（媒体库与刮削补全、播放与 302、识别与命名、通知与交互、搜索与 AI 引擎、插件扩展、网络与外观）。

- **v2.44.1 登录页 PageFrame 样式常驻与海报磨砂热修复版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `54/54`）**：
  - 将 `.page-workspace-frame*` 与 `.page-pane-*` 样式由 `PageFrame.vue` 迁至全局 `globals.css`（编译进入口 `index-*.css`），根治 `/login` 未登录直达时漏载异步 CSS 导致的直角无边框异常；
  - `LoginPage.vue` 改用 `<PageFrame padding="none">`，新增海报背景专用磨砂玻璃覆盖 `.login-card--backdrop`（非 `scoped` `html.dark` 兼容）并移除底注多余横线；同步恢复 `SettingsPage.vue`「系统设置」页眉副标题。

- **v2.44.0 文件管理缓存并发一致性 + 302 新手体验 + 全站 PageFrame 补齐版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `54/54`）**：
  - **缓存并发一致性与文件管理实时性**：`account_write_coordinator` 新增单调写代际与 `wait_until_writes_clear / find_overlapping_active_writes`；`drive_account_lsdir_scan` 定向扫盘前等待重叠写锁并拦截 ABA 旧快照脏覆写（自动入队补刷）；`file_manager` `mkdir/rename/delete` 接入 5s 写协调锁并实现 Write-Through 原地缓存写入/迁树；`manual_organize_ops` 云盘文件夹默认 12 次请求内有界实时展开回写缓存（超阈值回退缓存）；
  - **文件管理体验升级**：`browse_storage_dir` 返回重叠 `active_writes` 与分区差异化软 TTL（高频区 120s / 冷区 1800s / 常规 600s）；`FileManagerPage.vue` 上线写锁防撞横幅与自动释放刷新、缓存新鲜度与分区徽标、顶部「实时浏览」开关、超软 TTL 后台静默单层刷新及空搜索防呆聚焦引导；
  - **302 默认全开 + 新装随机 Token + 一键更新存量 `.strm`**：`parse_dl2_strm_drives` 未配置默认全 8 盘；全新初始化自动生成 24 位随机 `Dl2UrlToken`（老用户升级不强开，随时可清空关闭）；`Dl302RoutingPanel.vue` 保存网盘集合或 Token 变更后提供一键零风控后台更新存量 `.strm`（实时进度条 + 暂停 + 刷新续接）；
  - **界面统一收官**：补齐 6+1 管理运维页接入 `PageFrame`，并同步美化 `LoginPage.vue` 与 `SetupPage.vue`。

- **v2.43.4 全站统一主工作舱边框与暗黑模式根治版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `54/54`）**：
  - **全站统一功能页主工作舱（`PageFrame.vue`）+ 细节特效**：新建 `PageFrame.vue`（24px 纯净纸面/深曜石主工作舱 + 顶部 1px 镜面高光线 + 指针漫游 1.5px 边沿暖金/香槟金柔光跟随 + 分区切换微浮过渡），统一套用至全站 12 个核心功能页，并收紧 `MediaLibrarySettingsSection.vue` 二级胶囊与标题同行对齐；
  - **暗黑模式全仓根治**：修复 `AgentFloatingDrawer.vue`、`ManualOrganizeDrawer.vue`、`HomePage.vue` 三处 Vue scoped `:global(.dark)` 编译失效问题，全部迁至 `html.dark .xxx` 非 scoped `<style>` 并验证产物命中；
  - **细节打磨**：移除「系统设置」标题下方冗余副标题；手动整理「指定分类子目录」补齐清晰标题、一键清空按钮 `×` 与去套娃说明。

- **v2.43.3 交互体验与信息架构打磨版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `54/54`）**：
  - **手动整理清透雪白悬浮（方案 A）+ 文案优化**：`ManualOrganizeDrawer.vue` 改用零模糊极轻透明遮罩与纯净冷白/深曜石高对比悬浮卡，背景文件列表清晰可读；优化「按类型分类」「按类别分类」「后台异步执行（建议大文件/整目录勾选）」3 项勾选说明与悬浮提示；
  - **AI 快捷窗升级为跨页悬浮气泡岛（方案 2）**：`AgentFloatingDrawer.vue` 改为右下角四边悬空圆角气泡岛（`440px ⇄ 720px` 一键切换、顶部可自由拖拽并记住位置、零遮罩背景可点、切页不关闭保留对话与草稿）；
  - **理顺「系统设置」与「运维与日志」边界**：设置第 8 分区更名「网络与外观」（仅留网络代理与登录页外观）；「诊断模式与写锁」与「缓存与数据库维护」迁入「运维与日志」（`/logs?tab=diagnostics`、`/logs?tab=cache`），保留旧书签自动重定向并同步更新首页写锁胶囊、命令面板、设置搜索、快捷工具箱、顶栏捷径与 `ACCOUNT_WRITE_BUSY` 提示。

- **v2.43.2 后端收口清零 + 审计 Minor 闭环 + 实时写协调锁前端可视化版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线下锁至 `54`）**：
  - **后端收口清零**：剩余 8 个跨模块私有符号公开化并保留旧 `_xxx` 别名（11 处调用方切换）；剩余 12 个单键 `SystemConfig` 直连模块统一收敛至 `system_config_store`（`core/outbound.py` 函数内延迟导入防循环依赖，`backup_restore.py`/`system_settings.py` 原样保留）；清理 10 个核心尾部文件共 36 处静默 `except`，`swallow_baseline.json` 由 `90` 永久下锁至 **`54/54`**；
  - **审计 2 项 Minor 闭环**：`auto_unarchive.py` 占位目录改名严格后置至 `account.delete()` 成功之后，避免与同名原压缩包冲突；`diagnostics.py` 增补独立 `Bearer`/`Basic` 脱敏正则、30s `_BUNDLE_LOCK` 并发打包防重入（超时 `409 DIAGNOSTIC_BUNDLE_BUSY` 登记至 `error_catalog.py`）与 `get_diagnostic_status()` 返回 `active_writes`；
  - **实时写协调锁前端可视化**：新增 `ActiveWriteLease` 类型；`HomePage.vue` 顶栏在 `active_writes.length > 0` 时渲染实时写入胶囊（空闲零噪音，点击直达诊断页）；`DiagnosticsSection.vue` 新增「实时写入协调锁」卡片零新路由展示当前占锁 `owner`/`account_key`/`paths`/`held_seconds`；`ACCOUNT_WRITE_BUSY` 提示引导用户直达诊断页定位占锁任务。

- **v2.43.1 结构优化与工程收紧版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线下锁至 `90`）**：
  - **后端工程快赢收紧**：削减头部 6 文件 66 处静默 `except` 并将 `swallow_baseline.json` 由 `159` 下锁至 **`90`**；6 组 17 个跨模块私有 helper 公开化（保留旧 `_xxx` 别名防断链）并全仓替换 9 个调用方；`diagnostics`/`plugin_hub`/`wecom_agent`/`telegram_capture`/`ai_agent/config` 统一收敛至 `system_config_store`（同步修复 `plugin_hub` 误读不存在列 `config_value`/`description`）；`account_write_coordinator.snapshot_active_writes()` 接入 `/api/system/overview` 与诊断包 `system_info.json`；
  - **审计 2 Blocker + 1 Major 全闭环**：修复 `mediainfo_sync.py` `read_text`/`write_text` 回归；加固 `auto_unarchive.py`（空/失败 `ls_dir` 禁删原包、`concurrent` 12 次有界退避防死循环、`delete` 严格校验 `code==0`、去共享实例属性防串态）；加固 `diagnostics`（补全 6 类真实凭据与 `enc:v1:` 密文脱敏、`/bundle` 升格 `USER_WRITE` + 64 KiB 分块流式临时文件下载防高内存峰值、按 `propagate` 去重杜绝日志双写）；
  - **前端两大巨石组件纯拆薄**：`CreateTaskSheet.vue`（3,469 → **162 行**，拆出 `createTask/` 5 模块）与 `Dl302Section.vue`（3,443 → **216 行**，拆出 `dl302/` 6 模块），零样式与交互变更。

- **v2.43.0 TMDB 全季匹配 + 追剧自动云解压 + 诊断模式与一键诊断包 + 手动整理毛玻璃重构版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 442 路由，吞错基线 `156/159`）**：
  - **TMDB 全季与特别篇绝对集号智能匹配**：新增 `tmdb_season_matcher.py` 并将 `variety_mode="tmdb_season"` 并入手动整理与库内重整，支持全季+`Season 0` 多信号打分、模糊待确认标红与置信度/依据回显；
  - **追剧压缩包识别 + 原生自动云解压（zip/rar/7z）**：`CreateTaskSheet.vue` 独立「自动解压」卡，分享预览与 `drama_executor` 全链路放行根目录/子目录压缩包（含 TMDB 绑定场景），`task_executor` 原生幂等云解压（支持夸克/UC SVIP，单视频产物自动 TMDB 重命名 + 定向刷 `lsdir` / STRM，其他盘显式 WARN 保留原包）；
  - **诊断模式 + 一键收集并下载脱敏诊断包（ZIP）**：新增 `/api/diagnostics/*` 4 接口与「设置 → 系统与维护 → 诊断模式」，支持重启持久化 DEBUG 镜像采集（16 MB × 4，终端保持 INFO 防刷屏）、全链路凭据脱敏打包与安全清理；
  - **前端体验重构与细节打磨**：手动整理弹窗重构为悬浮居中毛玻璃面板（明暗双主题 + 手机端适配 + 极简路径输入 + 修复 `cloud:8` 选目录报错）；设置顶栏重排（「媒体库与刮削补全」首位、「播放与 302」次位）；STRM 页收敛为双主组；TMDB 区支持自定义多模板与三端共享同步；追剧命名单卡片精简；补齐 3 项审计非阻塞打磨（嵌套本地根保护、`nosniff`、过期图失败缓存）。

- **v2.42.1 线上审计紧急热更版（零新迁移，Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 438 路由，吞错基线 `159/159`）**：
  - **Blocker-1 清零**：修复 `adapter_credential_store` 前置刷新锁 `refresh:` 与 `persist_adapter_runtime_config` `cred:` 自死锁（线程局部锁集合同线程重入不重锁、不提前释放），超时阻断并发重复刷新，`xunlei_adapter._token_lock` 升为 `RLock`；
  - **4 Major 全清零**：`scanner.py` 仅驱逐非 `applied` 消失源记录并在回流源目录时自动重置 `pending`；`organize_records` 手动整理空目录清理统一绑定受保护根边界（云盘生效 + 本地永不误删授权根）；`media_post/nfo` 补 `if not account_seg:` 防多账号串写并补本地路径安全校验；AI 多模态图片改为落盘 `data/agent_uploads/` + 鉴权路由 `GET /api/ai-agent/sessions/{id}/uploads/{filename}` 与保留期清理，彻底规避 MySQL 64KB `TEXT` 爆列；
  - **3 Minor 收口**：全局 `AccountWriteBusyError → 409 ACCOUNT_WRITE_BUSY`；`task_executor` / `library_repair` 空账号先解析真实默认账号名对齐写锁；`organize_records` 写锁源目录不再截断于 20 条；`move_companion_sidecars_local` 跳过软链；`strm_scrape` `missing_by_fid` 补账号前缀隔离；修复 2 条过期单测并新增 `test_v2421_hotfix.py`。

- **v2.42.0 后端四大架构加固支柱 + Agent 抽屉防重叠 + 多套自定义命名模板与一键还原版（Alembic Head `20260914_strm_scrape_source_fid`，OpenAPI 437 路由，吞错基线收紧至 `159`）**：
  - **并发写协调 / Token 锁 / 定向刷缓存排队**：新增 `account_write_coordinator.py` 接入追剧转存、监控整理、手动整理、库内重整四条写入管线；阿里/迅雷 OAuth 刷新前移 `drive_account_token_locks` 跨进程锁并双重检查；定向 `lsdir` 刷新遇忙自动排队出队不丢弃；
  - **NFO 对齐 / Emby 双路径 / 伴随字幕**：修复 `account` 布局 + 非根 `target_root` 与本地源 NFO 落盘；监控整理/库内重整/手动整理统一通知 Emby 旧+新双路径刷库，并联动搬移 `.srt/.ass` 等伴随字幕及空目录清理；
  - **全链路心跳 / 优雅停机 / 作业持久化**：补齐监控整理 Stage 1–4、STRM 刮削、lsdir 扫描、账号探活、孤儿对账、离线轮询、健康周报全链路心跳；`library_repair` 作业状态落库 `SystemConfig` 防重启 404；`main.py` 优雅关闭全部后台线程池；
  - **全表数据一致性 & `source_fid`**：`delete_drive_account` 补齐 `MonitorOrganizeTask` / `SyncTask` / `StrmSyncState` / `DriveAccountTokenLock` 级联清理停用；`delete_task` 同步清除求片/豆瓣/MP 悬空 `linked_task_id`；`MonitorFileRecord` 干净扫描后驱逐消失文件；`StrmScrapeItem` 新增 `source_fid` 列支持改名原地迁移保留锁定；
  - **前端体验优化**：Agent 快捷抽屉与悬浮机器人接入全局弹窗/抽屉互斥感知，彻底消除与「编辑追剧任务」等右侧抽屉的重叠；「输出命名风格」支持保存多套自定义模板、随时切换/重命名/删除，并新增内置模板一键还原默认按钮。

- **v2.41.7 彻底移除工作流编排前后端全栈 + 幂等迁移清表版（Alembic Head `20260913_drop_workflows_tables`，OpenAPI 437 路由）**：
  - 彻底移除后端工作流路由/模型/引擎/锁/调度/AI 工具/模板/备份/日程/总览/凭据审计等全链路代码，静默吞错基线同步收紧至 `160`（减少 14 处）；
  - 新增幂等 Alembic 迁移 `20260913_drop_workflows_tables` 清理 `workflows` / `workflow_runs` / `workflow_run_steps` / `workflow_task_locks` 4 张表（支持完整升降级，与 `Base.metadata` 零差异）；
  - 同步清理前端新手引导 `OnboardingTour.vue`、模板实例化表与 OpenAPI 生成类型（`437 paths`）。

- **v2.41.6 下线工作流编排前端 +「监控与整理目录」移入顶栏整理 +「分类规则」置入设置首位版（零新迁移，OpenAPI 448 路由）**：
  - 下线前端「工作流编排」页面与入口（删除 `WorkflowsPage.vue` / `api/workflows.ts`，`/workflows` 平滑重定向至 `/organize/directories`），保持 3/3/3/3 导航对称；
  - 新增独立页 `OrganizeDirectoriesPage.vue`（`/organize/directories`），将「监控与整理目录」迁入顶栏「整理」组（Header / Sidebar / MobileNav / 命令面板 / 快捷捷径 / 整理记录全同步）；
  - 「系统设置」首位原「目录与监控」替换为直接展示 **「分类规则」**（`section=category_rules`），旧书签 `/settings?section=monitor_tasks` 自动平滑分流。

- **v2.41.5 STRM 必选总开关引导与跨页联动 + 追剧左下角执行日志弹窗 + 综艺槽位进度条优化 + 追剧单一命名入口版（零新迁移，OpenAPI 448 路由）**：
  - **STRM 必选总开关引导**：`Dl302Section.vue` 将「设置与地址迁移」改名为「STRM 开关与配置」（未开启带 `未开启` 徽标且自动默认落在该 Tab），顶部「生成状态」瓷砖可点击直达、「开启生成 STRM」加注 `必选项` 高亮，并新增顶部琥珀色引导横幅与「一键开启 STRM」按钮；`DriveAccountsSection.vue` 与 `MonitorTasksSettingsSection.vue` 同步增加全局 STRM 未开启跨页提醒；
  - **追剧任务左下角执行日志弹窗**：新增 `GET /api/tasks/{task_id}/executions` 与前端 `TaskExecutionLogDialog.vue`，追剧卡片与列表左下角执行状态均改为可点击 `日志` 按钮，直查最近 20 次执行时间线、跳过/失败原因、逐文件转存明细（支持状态筛选）与分阶段步骤日志（支持仅看警告/错误与一键复制）；
  - **综艺进度条与单入口命名优化**：`TaskCard.vue` / `TaskListRow.vue` 自动把综艺 `MMDDXX`/`YYYYMMDD` 槽位与日期集号格式化为人类可读期号（如 `S01 · 12-04期`）；`CreateTaskSheet.vue` 彻底合并「命名与过滤预设」「🎭 综艺命名策略」与「忽略扩展名」为唯一「命名方式」下拉框按需展开。

- **v2.41.4 P0 稳定性/防误删全闭环 + 移动云盘 60s 假卡死根治 + 通知全链路与每日订阅日报 + Season 00 反查 TMDB + 追剧命名预览对齐 + 19 处前端说明补齐版（零新迁移，OpenAPI 447 路由）**：
  - **P0 稳定性与防误删**：`operation_logs._safe_json()` 改结构化合法 JSON 裁剪（≤ 60000 UTF-8 字节）+ `library_repair` 仅落库变更项并安全解析根治 500；`cloud139_adapter.save_file()` 修正 `before_items` 快照顺序消除 60 秒假卡死与丢 `saved_fids`（附 SSE 10s 心跳）；`dl302_strm.rebuild_dl302_strm` 补齐跨账号/空缓存孤儿保护与 `skip_async_nfo_backfill` 隔离；`applier` 前置 `supports_move` 防 `replace` 先删丢片并补齐改名失败回滚；修复 `manual_organize_ops._expand_cloud_dir_live` 字典解包、云端移动/回滚先刷缓存再建 STRM 及离线源误判本地；消除监控定时双倍全扫与工作流 600s 无视心跳误杀；`strm_scrape` 短事务提交 + `tmdb_cache` `with_db_retry` + 夸克/百度/阿里适配器与本地 BDMV 原盘保护 + `AdapterFactory.clear_cache` 精准失效；
  - **通知全链路与每日订阅日报**：修复手动「运行一次」漏发 `drama_saved` 富文本通知，接通 `sub_added` 与 `sub_completed`，自动平滑升级存量旧精简默认模板，统一走 `get_runtime_notification_config(db)`；新增「每日订阅与入库汇总日报」（默认每晚 `21:30`、支持热改时与立即试发）及 2 个增量路由（`POST /api/notifications/templates/reset`、`POST /api/notifications/daily-digest/send`）；
  - **识别/追剧/前端体验**：`identify.py` 新增特别篇 Season 00 三级反查 TMDB Season 0 官方集号；追剧预览消费单任务 `variety_episode_mode`/`variety_extra_policy`、弹窗合并消除 `$VARIETY_SLOT` 上下打架；补齐全站 19 处子标签页与功能卡片小字体用途说明。

- **v2.41.3 P0 监控整理 SQLite 写锁根治 + 账号独立默认业务目录 + 追剧提取码隔离与双胶囊路径 + AI 多模态看图与全屏定位条修复版（零新迁移，OpenAPI 445 路由）**：
  - **P0 稳定性**：`monitor_organize/runner.py` 改为短事务逐项 `db.commit()`（建 `run`/任务锁、扫描落库、生成 `plan_items`、每处理 1 个文件及结束发通知前均立即释放写锁），`organize_records.py` 沉淀规则与清缓存后立即提交，`/auth/login` 与 `/auth/refresh` 补齐 `with_db_retry` 与防重 `Set-Cookie`，根治大批量追更整理期间全站 `503 DB_BUSY` 无法登录；
  - **账号默认目录解耦 & 追剧弹窗修复**：网盘账号新增 `default_transfer_dir` / `default_library_root`（`config_json` 零迁移、零风控选目录、改目录不触发 `lsdir_cache` 重建），手动整理下拉、追剧路径双胶囊推荐（默认 `📥 落转存目录` + `🎬 直达媒体库`）与新建监控卡全站统一复用；修复 `SharePreviewDialog` 提取码全局串台与 `CreateTaskSheet` 历史任务套娃叠加及切任务残留状态；
  - **AI 助手与前端体验**：Agent 全屏页与悬浮机器人支持上传 / `Ctrl+V` 粘贴 / 拖拽图片（最多 3 张、≤ 4 MB 白名单、打通 OpenAI Chat/Responses 与 Anthropic Messages 三协议、`vision_model` 路由、历史防 Token 膨胀）并修复全屏页高度撑爆恢复右侧快速定位滑条；片名纠正新增防填反标签、5 种规则速查表与内嵌 TMDB 搜片并补齐站内 `DocsPage.vue` 文档；移除前端冗余「任务模板 / 底层监控源管理」入口（后端 100% 兼容）。

- **v2.41.2 手动整理目的路径同账号强绑定与防误填本地路径热更版（零新迁移，OpenAPI 445 路由）**：
  - `ManualOrganizeDrawer.vue` 严格按当前云盘 `account_id` / `account_name` 过滤目的路径预设（彻底移除跨账号兜底串台），留空正确显示「自动（原地）」，目录树「选目录」遇无效路径自动回落根目录；云盘整理下检测到疑似宿主机/本地路径时前后端双向防呆告警并拦截 Windows 盘符路径。

- **v2.41.1 MP v2 文件夹一键整理/刮削 + 手动整理选目录/模板/综艺覆写 + 文件管理 2 Tab 精简与双端回滚进度 + 综艺重整/手机端/审计 Minor 闭环版（零新迁移，OpenAPI 445 路由）**：
  - **MP v2 风格文件夹整理与手动刮削 + 文件管理 2 Tab 精简**：新增 `manual_organize_ops.py` 与 7 个增量接口（`/api/organize-hub/manual-organize/options|state|jobs/{id}|cancel|batches|{id}/rollback`、`/api/organize-hub/manual-scrape`）；`ManualOrganizeDrawer` 升级为「自动 + 已配置目标库下拉 + 内嵌零风控可视化目录树 + 手动微调」，支持按次覆写命名模板（全局/标准/MP 多版本/`$魔法正则`/自定义）、综艺编集（`date_seq`/`slot`/`keep_name` + 加更去向）、最小体积过滤与按类型/类别自动去套娃分类；`FileManagerPage` 收敛为 `目录浏览与整理` | `整理冗余区` 2 Tab，放开文件夹行与多选栏一键 `整理` / `刮削`（新增 `ManualScrapeDialog` 支持 TMDB 搜片强绑定，覆盖云盘 STRM / 本地 STRM / 本地实盘视频），大目录自动顶栏 `LongJobProgressBar` 实时进度与「安全停止」，右上角 `整理历史 / 回滚` 抽屉支持云盘、本地及旧版 `library_repair` 批次一键回滚；
  - **综艺库内重整/重编 4 项实机修复**：解除 `library_repair` 综艺禁改名限制并支持 `date_seq`/`slot`/`keep_name`、修复先导片 `S00E131` 误配与 `/影视/综艺/电视剧/综艺/` 双重套娃、自定义 `target_dir` 自动补 `Season XX`；`renumber.py` / `episode_seq.py` / `identify.py` 原生兼容无 `SxxExx` 原始日期散文件并补齐 `还有加更`/`超前彩蛋`/`先导片上/下` 识别；
  - **手机端与 4 项审计 Minor 闭环**：修复 `NotifyAndChannelsSection.vue` 手机端长模板标题撑爆横滑与免打扰布局；收紧 `custom_plugins.py` `urllib` 白名单至仅 `urllib.parse`；修正 `sync_executor_dl302.py` 缓存 `size=0` + 洗码体积计算；`cloud139_upload.py` 与 `net_safety.py` 加强 `Bearer/Basic` 与创建接口报错体脱敏并准确回传覆盖改名结果；`error_catalog.py` 补齐移动 139 提示与新增错误码。

- **v2.41.0 安全审计 4 Blocker + 6 Major 全面闭环 + 移动 139 原生流式上传器 + 跨盘同步互通矩阵/OpenList 收拢 + 顶栏精简版（零新迁移，OpenAPI 438 路由）**：
  - **4 Blocker 清零**：AI 生插件取消主进程自动执行并改用 AST 模块白名单（拦截 `builtins`/`os`/`sys`/`app.*`/`asyncio`/双下划线/反射内建/死循环）；插件市场 `/market/preview` 升为 `PLUGIN_WRITE` + 超管 + 频控并封装 `_safe_fetch_text()`（禁 302 内网/回环跳转 SSRF、流式硬限 256 KB 防 OOM、非 UTF-8 返 400）；修复 `media_sync_hooks` `max_concurrency=1` 死代码伪绿并将所有触发后置至 `db.commit()` 之后；三档删剧与 Emby Webhook 废除裸 `stem` `rglob` 与 `LIKE %stem%` 全表删，改用多级相对路径/URL 精确匹配与歧义保护；
  - **6 Major 清零**：修复全 8 盘视频头 512KB 嗅探与 AI 看图识片（查 `DriveAccount` + 读 `upstream_headers` + `ffmpeg -protocol_whitelist` + `--` + 异常脱敏）；文件管理与整理记录改读 `trashed_count` 杜绝删盘伪绿、补齐 `organize_hub` 审计日志与真实用户名、拦截本地重命名根目录/覆盖与软链穿透、单层刷新递归清消失目录子孙缓存；通知模板废除 `str.format` 堵死属性遍历与超宽填充 DoS；8097 反代同步夸克 `quark_play_mode` 与 `tv_streaming`；补齐 `library_episode_dedup` 倒序与跨账号台账保护；同步删源补齐同源同路径防自毁护栏与真实计数；`swallow_baseline.json` 下锁至 `174`；
  - **移动 139 原生流式上传器 + 同步页体验、顶栏精简与系统设置全宽分栏合理化**：新增 `cloud139_upload.py` 对齐 OpenList `139` `personal_new` 协议，原生跨盘直传与库搬迁目标盘扩展至 **天翼 189 / 115 / 移动 139**（免 OpenList、支持删源/假后缀/洗码），`local ↔ netdisk` 返回清晰 `400 SYNC_BACKEND_UNAVAILABLE`；`SyncPage` 新增折叠互通矩阵白卡与右上角 `OpenList 配置` 弹窗（同步从设置页迁出并平滑重定向），`CreateSyncSheet` 默认 `netdisk → netdisk` 并补齐实时组合防呆；顶栏移除冗余 `⌘ ⌘K` 图标收进 `⊞ 快捷捷径` 底部；全面清理设置页遗留窄列并升级全宽 12 栅格/双列分栏（`播放与 302` 4 分区左右两栏、`资源搜索` 双列网格、`TMDB / AI / 出站代理 / 登录页外观` 左右并排），消除宽屏大留白与超长下滑并让进阶引擎顶部 1 键直达。

- **v2.40.2 进阶引擎（CAS / 播放器反代）折叠展开位置修复版（零新迁移，OpenAPI 438 路由）**：
  - 修复 `Dl302Section.vue` 中「进阶引擎（CAS 秒传 / 播放器反代）」展开后内容误渲染在页面顶部 1000px 之外导致底部看起来空白的问题，将 `CAS 管理` 与 `反代设置` 面板移至折叠栏正下方并收敛至仅 `dl302` 子 Tab 下显示。

- **v2.40.1 同步报告结构化摘要 + 白卡边框/暖金自定义按钮/顶栏精简热更版（零新迁移，OpenAPI 438 路由）**：
  - 跨盘同步弹窗 `SyncLogDialog.vue` 新增结构化运行摘要条（实时/历史耗时、已传体积/总量、平均吞吐 MB/s、已删源文件数、失败原因 Top 3 归因直筛胶囊及一键复制失败清单）；
  - 片名纠正 `IdentifyWordsSection.vue` 左侧分类栏补齐 `glass-panel` 圆角白卡边框；首页 `HomePage.vue` 右下角自定义按钮展开态改暖金渐变（告别浅色主题黑圆按钮与黑胶囊）并抬升面板 `z-[60]` 防悬浮 AI 机器人遮挡；`Header.vue` 移除与「捷径」重复的独立日志图标。

- **v2.40.0 四层媒体双向同步 + 扩展中心与 AI 生插件 + 追剧多盘优先队列/139密码/TMDB自动路径 + 跨盘同步增强 + MP v2 捷径与悬浮 AI 小机器人版（零新迁移，OpenAPI 438 路由）**：
  - **四层媒体双向同步与 Emby 漂移自愈**：新增 `media_sync_hooks.py`（修复 `output_dir` → `strm_root_dir` 恢复本地 STRM 目录显示与精准清理），文件管理改名/删除、整理记录手动重整/三档删除与追剧直转自动异步联动 STRM / 刮削索引 / Emby 刷新；Emby Webhook 支持 `clean_cache_only`（安全默认仅清本地与台账）与 `trash_drive` 双模式，新增 `POST /api/library-admin/emby-drift/reconcile` 与前端可视化配置/漂移对账卡片；
  - **追剧任务 4 项实用升级**：修复移动 139 带密码链接预览后回写提取码与裸查询 `&pwd=` 解析（消除 `get_stoken: 提取码非法`）；绑定 TMDB 或切盘后自动按历史任务/分类规则/监控目标库填充保存路径（含一键「推荐路径」）；支持多账号优先级队列（`extra.preferred_accounts` 搜源加权/按顺位落盘/跨号联合判重/改名级联）与可选「AI 识别兜底」（默认关闭，3 次失败自动熔断）；
  - **卡片化「扩展中心」+ GitHub 插件源 + AI 一句话生成插件**：新增 `/api/plugins/market/*` 与 `/api/plugins/ai-generate`，提供官方精选配方、自定义 GitHub 源（含国内代理前缀与 SSRF 校验）、安装前 5 层 AST 权限审计预览与 AI 一句话生成插件（AST + 沙箱实例化干跑 + 自动自修复 1 轮）；
  - **跨盘/本地同步增强与深色控制台美化**：支持单向同步「完成后安全删除源文件」、视频防和谐假后缀（`.iso` 等）、强制洗码（尾部 +32B 改写 MD5/SHA1）、卡片实时进度条、历史 20 次运行报告下拉切换、「仅失败」筛选与复制、一键重试失败文件（`retry_execution_id`），并修复 `SyncLogDialog`/`StreamLogDialog` 深色模式终端反白刺眼问题；
  - **MP v2 交互细节与设置页白卡视觉强化**：移除首页工具箱大横条改为顶栏「捷径」2×4 小图标浮层，顶栏静态 AI 图标升级为全局可拖拽卡通小机器人 `FloatingAgentMascot.vue`，修复首页右下角「自定义首页」按钮点中心失灵与隐形 `×`；设置页 8 Tab 升级悬浮白卡胶囊、「存储与网盘」落地 A+B 融合（仅显已启用 + 彩色 `<DriveIcon :code>` + 原地零风控目录浏览一键建监控 + 按盘筛选 + `/organize-hub` 重定向），并统一补齐缓存面板与「文件管理 → 目录浏览与整理」白卡边框与顶部定位说明条（静默异常净降 `188 → 174`，`new=0`）。

- **v2.39.14 追剧按集判重与已入库状态实时核验修复版（零新迁移，OpenAPI 432 路由）**：
  - 修复历史 `MonitorFileRecord`（`applied`）台账未与 `DriveAccountLsdirCache` / 本地磁盘存在性交叉核验，导致用户在网盘或 Emby 手动删除作品后追剧预演/转存仍永久幽灵跳过（「目标媒体库已存在」）；同步升级 `build_library_status_index()` 剔除已删作品虚假「✓ 已入库」徽标，并在整理记录三档删除时联动清理对应 `MonitorFileRecord`（静默异常净降 `189 → 188`，`new=0`）。

- **v2.39.13 极简 3/3/3/3 导航 + MP v2 顶部 8 Tab 全宽设置 + 整理记录紧凑卡 + 追剧批管换链 + 发现页直搜云盘 + 通知静默与富模板 + P4/P7-A 版（零新迁移，OpenAPI 432 路由）**：
  - **极简 3/3/3/3 导航与 MP v2 顶部 8 Tab 全宽设置**：侧栏最终收敛为「首页 + 3/3/3/3」（追剧：`追剧与离线 / 影视发现 / 自动订阅`，`/telegram` 并入设置「通知与交互」并保持旧 URL 跳转，移除顶栏重复 GitHub 图标）；设置页改版为顶部横排 8 Tab + 右侧直达搜索 + 100% 全宽（无内嵌竖栏），「目录与监控」升级为顶部存储状态方卡 + 多列可折叠目录卡（删卡自动清理未共享监控源），Agent 设置去除重复企微表单，Telegram 状态卡修复红字溢出；
  - **整理记录 / 追剧与离线 / 影视发现 / 仪表盘全面提效**：整理记录升级 74px 紧凑 2 行长条卡；新增 `POST /api/tasks/batch` 支撑追剧批量管理（`Esc`/Shift 多选/快捷选完结与失效）、卡片底部 3px 进度细条、默认最近更新优先排序、失效一键重搜换链及新建弹窗规则中文说明卡；新增 `GET /api/organize-hub/library-index` 支撑影视发现绿色 `✓ 已入库` 徽标、`☐ 隐藏已入库` 及详情弹窗内直搜云盘一键建追剧；仪表盘新增 6 格高频工具箱（含内嵌片名试认与一键刷库）及「近期整理与入库」异常置顶直开手动整理抽屉；
  - **通知空变动静默与 MP 风格富模板 + 实机 Bug 修复 + P4/P7-A**：0 变动整理/转存自动静默根治每 10 分钟 `成功 0 / 跳过 0 / 冗余 0` 刷屏，补齐 `drama_saved` / `organize_done` / `sub_added` / `sub_completed` 条件块富模板与弹窗变量预览编辑器；修复 `/organize-hub/files/browse` 向 `resolve_write_adapter` 误传 ORM 对象的线上 400 Bug，修复中文 `一` 行首短集号（`25一老猎.iso` → `S01E25`）与无集号剧集进 `needs_confirm`；完成 P4 第 1 梯队裸线程迁入 `background_job_manager` 与 P7-A 10 盘共享契约测试网（静默异常净降 `190 → 189`，`new=0`）。

- **v2.39.12 整理记录总账 + 统一文件管理中心 + 三档防复活清理 + 极简 5 导航与播放 302 三路归位 + 夸克 3 板块场景优缺点版（零新迁移，OpenAPI 430 路由）**：
  - **整理记录总账 + 全站手动整理抽屉 + 三档防复活清理**：新增 `/api/organize-hub/*`（13 个增量路由，零新表），统一聚合监控整理与追剧转存明细，支持通配符搜索、云盘/本地分栏、按作品聚合、Shift 多选、一键转交 AI 助手、手动整理（内嵌 TMDB 搜片/AI 看图/集号偏移 `EP*2` 与 `-10`/规则沉淀）与三档防复活清理（自动识别并可暂停关联追剧任务、即刻清缓存）；
  - **统一文件管理中心（零风控两层搜索 + 防幽灵缓存）**：统一浏览管理 8 大网盘与授权本地目录（白名单防护）、默认读本地 `lsdir_cache` 零请求秒开、单层 1 请求刷新自动剔除幽灵项、两层搜索（当前目录瞬滤 + 缓存全盘 0 风控搜 + 带 5 秒冷却云端实时搜），无缝融合批量重整/综艺重编与冗余区；
  - **极简 5 导航与「播放与 302」三路归位 + 夸克 3 板块场景优缺点与实机修复**：整理侧栏精简为 `整理记录 / 文件管理 / 工作流编排`，撤销「播放与 302」一级侧栏三路归位（`STRM 同步` → 网盘、`播放记录` → 运维日志、`播放与 302 策略` → 系统设置，旧路由 100% 平滑重定向）；夸克播放策略补齐 3 大板块适用场景与优缺点卡片、三模式完整对比表、3 场景一键预设与实时组合体检；同步修复 `厚毁/油期-` 多段谐音目录截断与空白 `S01E.` 预览、手机端片名纠正横向胶囊+自动滚屏，以及后端 P2 `ai_agent/tools.py` 按域拆分（32 项 Schema 100% 一致）。

- **v2.39.11 全站统一识别与命名引擎 + 识别与命名中心收口 + 视频头 512KB 嗅探 & 按需 AI 看图识片 + 架构棘轮清零版（零新迁移，OpenAPI 417 路由，内置 `ffmpeg`）**：
  - **全站统一识别与命名引擎（追剧与整理同源）**：支持父目录中文季号+纯数字集号、紧凑季集、`SHARED_VARIETY_VERSION_TAGS` 综艺共享版本词（含 `剧透版`/`陪看版`）、追剧共享全站「片名纠正」规则、电视剧/动漫独立特别篇（`OVA`/`SP`/`番外`/`前传`/`半集`/`S01E00` 归 `Season 00`）与同集剪辑版本（导演剪辑版/未删减版）、8 大盲区补强（`[ANi]`、罗马/英文季、`1923` 年份片名、`>999` 跨季折算、双向综艺日期+上下+抢鲜/剧透版、繁简归一、平台前缀、BDMV/VIDEO_TS 原盘整目录跳过、`220` 字节安全截断、合集免投票与 `>=2/3` 投票、本地 `tvshow.nfo` 复用、3D/双语/伪装 `.iso`/DV-HDR 共存、谐音反推与 AI 单轮 3 次失败熔断）；
  - **视频头 512KB 嗅探 & 按需 AI 看图识片（五重防护，支持本地与全 8 网盘）**：新增 `POST /api/monitor-organize/items/{id}/probe-header`（0 Token 读取内嵌标题与伪装 ISO）与 `POST /api/monitor-organize/items/{id}/vision-identify`（仅手动触发，含独立 `vision_model`、纯文本模型前置/运行期阻断 `AI_VISION_NOT_SUPPORTED` 与自动回写 `vision_capable` 徽章）；
  - **前端「识别与命名中心」与弹窗精简 + 后端架构棘轮 12→0 清零**：设置页整合为 3 步「识别与命名中心」（片名纠正&试认 / 输出命名风格+3 条中文预览 / 分版与特别篇+折叠旧正则）；待确认抽屉新增探测文件头、AI 看图识片、「同时存为片名纠正」与「TMDB 未收录原名归档」；追剧与整理弹窗默认收起单任务高级覆写；后端完成 P1 架构棘轮全部清零（`totals=0`）与 P5 `TypedConfigStore`，静默 `except` 净降至 `190`（基线 `218`，新增 `0`）。

- **v2.39.10 夸克全场景转码 302 + 综艺/短集号识别增强与自定义识别词 + 分享预览勾选转存 + 追剧列表视图 + AI 聊天定位与拖拽快跳 + 监控源与整理任务一体化合并版（零新迁移，OpenAPI 414 路由，零新依赖）**：
  - **夸克全场景转码 302**：新增 `quark_play_mode`（`all_streaming`/`wan_streaming`/`download`）、内外网独立默认画质（`4k`/`super`）与无转码降级策略（`fallback_raw` / `strict` 返 `503 DL2_QUARK_STREAMING_UNAVAILABLE`），确保 TV 4K MP4 直链始终走真 307 不被拉回下载反代；
  - **综艺与不规范文件名 3 层增强 + 全局自定义识别词**：支持 `{tmdb-ID}` 目录/文件强锁定、`GET/PUT /api/monitor-organize/identify-words` 5 类可视化全局识别词（屏蔽/替换/正则/直绑 TMDB+季号/集号偏移）、行首短集号（如 `26—老猫.iso`）与父目录 `(年份)/Season N` 继承、同目录多数投票继承及 AI 兄弟文件名参考；
  - **高频效率与一体化交互**：分享预览支持文件多选「仅转存选中 (N)」与「从第 X 集起追」；追剧页新增 `卡片 | 列表` 双视图；AI 聊天修复切回重置顶部 Bug、持久化会话与滚动位置并新增右侧可上下拖动快速定位轨道（带实时消息预览气泡与提问节点快跳）；监控源与整理任务界面合二为一（一站式新建/编辑与行内扫码扫描，高级「监控源管理」收于「规则与工具」）；静默 `except` 净降至 `206`（基线 `218`，新增 `0`）。
- **v2.39.9 追剧自动搜源策略闭环与冷却间隔 + 库健康目录净化 + 全站功能定位与用户手册完善版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **追剧搜源语义闭环与冷却间隔**：`drama_share_autoupdate.py` 真正落地 `when_outdated`（对比快照/媒体库缓存进度与 TMDB 最新已播集，已追平且链接正常跳过搜源）与任务级巡检冷却 `min_interval_minutes`（默认 3 小时，缺源/封禁豁免冷却立即补救）；`library_health.py` `available_roots` 仅保留 `/` 与真正含子文件的顶层目录（过滤根下宣传单文件与空目录）；
  - **易懂化交互去重与站内用户手册同步**：追剧「同步快照」改名「刷新进度快照」并加提示，编辑抽屉新增巡检间隔与动态策略说明；移除「整理任务」顶部重复「存量综艺重编」按钮；「整理看板」更名为「计划校对」（兼容 `?tab=board` 与旧关键词）；为「计划校对 / 任务模板 / 冗余区 / 识别测试 / 整理任务 / 库内重整 / NFO 刮削 / 死链巡检 vs 三方对账」全量补齐清晰使用说明与定位边界；站内手册 `DocsPage.vue` 同步至 `v2.39.9`。
- **v2.39.8 上线前全量审计收口 + 命名/综艺规则跨模块同源同步 + HDR/SDR/杜比多版本识别版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **线上库健康 404 与 4 Major + 7 Minor 审计全面闭环**：库健康默认扫描根统一改为 `/` 并通过 `/latest` 返回 `available_roots`（前端新增目录选择器，保留非法路径 404）；播放 Token 冷启动读库异常 Fail-Closed 返 `503 DL2_CONFIG_UNAVAILABLE`；STRM 同步锁改为规范化 `root_dir` 单一互斥并在临界区内原子预占消除 TOCTOU；库内重整将 STRM/缓存/Emby 失败纳入 `ok`/`status` 消除伪绿并重构定向重刮削为按文件名 SQL 精确匹配；AI 智能体落库全量脱敏 `tool_calls_json`、`pending` 态加密 `arguments_json` 并支持启动幂等清洗存量表，凭据修改类工具升为 `high` 风险且禁止 IM 端批准（`403 AI_AGENT_HIGH_RISK_IM_FORBIDDEN`）；消除综艺重编号/`BackgroundJobManager`/`migrate-legacy` 全失败伪绿；Nginx 日志移除 `$sent_http_location`、`/dl2/` 仅 `DL2_DEBUG_HEADERS=1` 输出 `X-DL2-Account-Id`；`runner.py` 异常分支先 `rollback` 防卡死；前端补齐 `dl2_url_token` 配置与双栏说明、`swallow_baseline` 收紧至 `218/218` 并清理 `backend/Users/` 测试残留；
  - **命名规则跨模块打通、HDR/SDR/杜比多版本自动识别与手机端首页重构**：新增共享 `media_tags.py`（精准分离 `DV.HDR`/`DV`/`HDR10+`/`HDR10`/`HDR`/`HLG`/`HDRVivid`/`SDR`、`60fps`、分辨率、片源、音视频编码与制作组，兼容标准与 MoviePilot 驼峰变量，`_SafeFormatDict` 宽容渲染防整条模板失效）；新增内置 `$AUTO_MEDIA_TAGS` 与 `$VARIETY_SLOT` 规则；监控整理全面支持 `$XXX` 自定义规则与一键 MP 多版本模板；追剧任务同步继承/覆写监控整理综艺 `slot`/衍生版策略并与设置页规则实时同步；手机端首页 Hero 状态指标改为 2 列等宽卡片网格。
- **v2.39.7 增量审计 4 项 Major + 4 项 Minor 收口版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **并行流式预取 3 项 Major 加固（`dl2_stream_proxy.py`）**：`_open_segment()` 纳入 `try ... except BaseException:` 确保取消刷链时零连接泄漏；刷链无论成败均推进 `refresh_attempt_epoch` 防止 N 路惊群与 N 倍冷却误扣；`_fetch_window()` 补齐有限次窗内短读续拉、`Content-Range` 起始偏移校验与单窗字节上限，先释放 `view`/`data` 再 `_refill()`，且单窗覆盖 `target_end` 时不输出 `X-DL2-Parallel` 头；明确 `DL2_PROXY_PARALLEL` 默认 `1` 兼容串行、`>1` 为可选并行预取且对全部反代驱动（夸克/UC/光鸭）生效；
  - **旧 CAS 迁移缓存直达与防伪空（`native_cas.py` Major-4）**：`migrate_legacy_casx_files()` 直传已知 `(account_id, fid, full_path)` 避免剥离 `cas/` 后二次查缓存失配，`_download_small_cloud_cas_bytes()` 补齐 `/{cas_root_dir}/{norm}` 兜底，严格区分 `not_found` 与 `download_failed`（透出真实 HTTP 状态码/异常）；
  - **反代、探针、影视发现与手机端设置收口（Minor-1/2/4 + 豆瓣电影榜恢复 + 手机端二级分组）**：`dl2_reverse_proxy.py` 仅在压缩/分块响应剥离 `Content-Length`（未压缩 `HEAD`/`206` 保留 `Content-Length`）、`_STATE_LOCK` 升级 `RLock` 防并发读写竞态并校验 `server_obj` 防旧线程覆写状态；`validate_proxy_targets()` 兼容旧 `url`/`listen_port` 并在保存期拦截越界与保留端口 `5115`/`8000`；`/api/health/probes` `dl302` 探针统计真实 `listening=True` 端口数并在 `last_error` 非空时如实降级；`douban_client.py` 修复豆瓣 `recent_hot/movie` 返回空列表致影视发现仅显 3 条无海报占位卡，自动回退官方 `movie/recommend` 与 `subject_collection` 恢复完整 20 条海报墙与登录页豆瓣背景（静默 `except` 净降 `220 → 219`）；手机端 `SettingsPage.vue` 升级与桌面一致的 3 大分组分段栏 + 二级子项横向胶囊。
- **v2.39.6 后端架构重构 Batch C3+C1 + 反代 8097/流式并行预取/移动 139 秒传修复提速 + 前端「方案 A」归位版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **Batch C3+C1 核心拆薄与审计 Minor 收口**：`monitor_organize/runner.py` 1,008 行 `run_task()` 拆为 4 阶段（缩至 127 行）并新增无 DB 依赖纯规划器 `planner.py`，顺手修复 `variety_extra_policy="exclude"` 准确计入 `skipped`/`dest_path=None` 并统一 LF；`api/routes/tasks.py` 由 2,584 行瘦身至 506 行，下沉为 `task_share_preview` / `task_stream_runner` / `task_drama_ops` 三服务并消除 `telegram_bot → routes.tasks` 反向依赖，架构棘轮基线进一步向下锁死（`NO_SERVICE_IMPORT_API: 4→3`、`NO_ROUTE_RAW_THREAD: 5→1`、`NO_ROUTE_RAW_SESSION: 26→8`）；
  - **播放与 139 CAS 秒传 3 项修复提速**：可选反代 8097 剥离 `content-encoding` 修复 gzip 响应客户端解压报错、加固 `reload_reverse_proxy()` 端口释放幂等并统一 `target_url + listen_addr` 字段；`dl2_stream_proxy.py` 新增 `DL2_PROXY_PARALLEL`（默认 `1` 兼容串行、`>1` 为可选多路并行有界 Range 预取，对夸克/UC/光鸭反代驱动均生效）+ `/api/dl2/stats` 暴露 `parallel_windows` / `prefetch_bytes`；`cas_rapid_upload.py` 严格对齐 OpenList `drivers/139` 修正 `contentType="application/octet-stream"`、`parallelUpload=False` 并移除 `partInfos` 多余 `start`/`end`；
  - **前端「方案 A」归位与电影卡降噪**：系统设置精简为「重命名正则规则」（旧 `?section=transfer` 兼容跳转并删除孤儿 `TransferSection.vue`），「跳过已转存历史」并入追剧任务全局策略栏、「CAS 复制下载模式」并入 302 进阶 CAS 设置；电影类型追剧卡片隐藏「未关联剧集」提示条。

- **v2.39.5 后端架构重构 Batch A+B 底座与统一后台作业引擎 + 审计二轮收口 + 前端工作流编排归位版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **Batch A 底座升级与第 5 道架构边界门禁**：`session_scope` / `session_from_db` 支持独立 `bind` 与写锁追踪并迁入 `drive_accounts`/`workflows/engine`（步骤提交位于 `heavy_write_slot` 保护内，静默 `except` 基线净降 `221 → 220`）；4 大网盘适配器（阿里/夸克/UC/迅雷）收拢到基类 `_request_with_retry`（仅重试瞬时网络故障、UC/迅雷非幂等写请求跳过 HTTP 500 重试）；全仓消除顶层 `import grpc`（保留 `DL302_GRPC_ADDR` 惰性兼容）；新增 `check_architecture_bounds.py` 棘轮门禁（`NO_EAGER_GRPC_IMPORT=0` 硬零上限 + 3 条棘轮规则 + 别名追踪）；
  - **Batch B 统一 `BackgroundJobManager` 与双试点迁移**：全局有界线程池 + 按 namespace `deque` 待调度队列（排队不占全局线程防饥饿）、锁内原子复检防 `cancel/start` TOCTOU、原子 409 冲突保护、`task_heartbeat` 联动、取消态运行日志准确记为 `stopped`、lifespan 优雅停机及 `/api/system/overview` `queue.background_jobs` 观测暴露；完成 `selfcheck` 与 `monitor_organize/renumber` 双试点迁移并同步前端 `SelfcheckCard.vue` `'cancelled'` 终态停止轮询；
  - **前端导航调整**：「工作流编排」从「系统」分组归位回「整理」分组（侧栏、手机端胶囊底栏及 `Ctrl+K` 快捷面板同步）。
- **v2.39.4 手动重刮削内置 TMDB 快捷搜索版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - 「媒体库与刮削 → 手动重匹配并刮削」弹窗新增 **快捷搜索 TMDB** 输入框，自动预填片名/剧名，支持多类型检索展示海报/评分/TMDB ID，点选一键回填媒体类型、TMDB ID、标题与年份。
- **v2.39.3 手机端快捷搜索防 iOS 自动放大与紧凑化修复版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - 移动端 `<768px` 全站输入框强制 `16px` + `viewport-fit=cover`，彻底消除 iOS Safari 聚焦搜索框后整页分辨率被强行放大的问题；`CommandPalette.vue` 移动端改用 `max-h-[46dvh]` 紧凑高度、取消打开即强弹键盘、新增显式 `✕` 关闭按钮并隐藏桌面快捷键底栏。
- **v2.39.2 系统设置二级子分类精简（3 组 9 项 + 通知/缓存内部降噪）版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **设置侧栏 4 组 11 项 → 3 组 9 项**：重组为「识别与规则 / 通知与搜索 / 网络与系统」，移除与运维中心重复的「安全与凭据」（旧 `?section=security` 自动跳转 `/logs?tab=backup`），合并「出站代理 + OpenList」为「网络与连接」（旧 `?section=openlist` 自动落位）；
  - **通知与缓存内部降噪**：「通知与企微应用」拆为 `推送渠道与企微 | 事件模板与浏览器推送` 2 子 Tab；「缓存与维护」4 Tab 收敛为 `缓存总览与清理（图片/分享/TMDB 同屏） | 数据库维护` 2 子 Tab；`CommandPalette.vue` 同步更新深链。
- **v2.39.1 手机端玻璃拟态 UI + 6 项二级功能区合并降噪 + 3 项轻量联动体验版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **手机端通透玻璃 UI & 弹性胶囊底栏**：双主题玻璃 Token（深色 `44%`/浅色 `56%` + `22px` 模糊 + `1px` 内描边 + `15%` 顶部高光），底部悬浮弹性展宽胶囊底栏 + 同材质二级弹出抽屉（含 `⌘ 直达`）+ 统一 `Ctrl+K` 玻璃浮层，首页/发现页海报升级底图透色磨砂条与实色高对比主按钮；
  - **6 项二级功能区收敛**：STRM 运维三级子页 6 → 3（同步与预览 / 巡检与对账 / 设置与地址迁移）；运维与日志中心 6 → 4（日志中心 / 调度管理 / 系统探针 / 备份与安全）；115 磁力离线与订阅统一归入「追剧任务」；HDHive 账号迁入「设置 → 资源搜索与 HDHive」，订阅中心瘦身为 2 组 6 Tab；Telegram 监控 4 → 3；系统设置合并「转存与命名规则」（全设置 12 → 11 项）；全部旧链接自动兼容跳转；
  - **3 项轻量联动优化**：「工作流编排」归位「系统」区让「整理」聚焦高频两项；「规则与识别」跨页互挂快捷直达条；网盘文件浏览器新增一键「重整此目录」自动携带账号与路径直达「监控整理 → 库内重整」。
- **v2.39.0 前端信息架构全面重组 + AI 智能体 P0/OpenCode/Anthropic 协议修复 + 全仓 F821 静态门禁版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **导航瘦身 & 全局 `Ctrl+K` 直达**：主导航由 17 项精简至 12 项（「说明文档」移至用户菜单），新增顶栏 `⌘K` / 全局 `Ctrl+K` 快捷命令面板（46 项功能与设置深链 + 关键词别名 + 搜片兜底）；
  - **复合页合并与高频页签降噪**：合并「NFO 刮削 + 库健康周报 + 媒体库目标」为单一「媒体库与刮削」页；合并「运行日志 + 调度日历 + 调度配额 + 系统探针 + 备份安全 + 审计日志」为统一「运维与日志中心」；监控整理收敛为 4 主 Tab +「规则与工具」收纳菜单；播放与 302 精简为 4 主 Tab（`STRM 运维` 置顶、`播放分析` 合一、`进阶工具` 收纳 CAS/反代）；订阅中心归类为 3 大场景组；系统设置重构为 4 大语义分组 + 实时关键词过滤；
  - **P0 修复 + 4 处 F821 地雷清零 + OpenCode/Anthropic 协议与 F821 门禁**：修复 `ai_agent/runtime.py` `session.id → int(sess.id)` 导致的对话 500 崩溃；补齐 `telegram_capture.py`（`Task`）、`aliyun_adapter.py`（`random`）、`drive_accounts.py`/`task_heartbeat.py`（`logger`）4 处 F821 缺失符号；收窄 OpenCode 请求头仅对 `_is_opencode_url` 主动注入，补齐 `/responses` 400 `MissingSessionID` 自愈重试、Anthropic `/messages` 并行 `tool_result` 合并与去空文本块、及 `test_agent_connection()` 文案；`check_static_f823.py` 新增基于 `symtable` 的全仓 F821 未定义名称扫描门禁。
- **v2.38.4 指定文件夹「重命名 / 移动位置 / 定向重刮削」三开关 + Issue #4 综艺加更版 Season 00 / 排除策略版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **媒体库指定文件夹三开关一站式重整**：库内重整（`/api/library-repair/preview` & `/apply` + 异步进度 + AI 智能体工具 + 前端 `LibraryRepairSection.vue`）新增 `do_rename`（可选重命名）、`do_move` + 可选自定义 `target_dir`（可选移动至标准媒体库或指定目录，拦截 `/` 与 `..` 穿越）、`do_scrape` + `scrape_overwrite`（可选定向重刮削 NFO + 海报，仅精准匹配本批次选中 `.strm`，不扫全库且无匹配时诚实返回失败），并真正接通 `refresh_emby=True` 调用外部媒体库刷新；三开关全关时明确返回 `400 LIBRARY_REPAIR_NO_ACTION`；
  - **Issue #4 综艺加更/衍生版策略闭环**：新增 `variety_extra_policy`（`same_season` 同季保留 / `season00` 归入 `Season 00` 特别篇 / `exclude` 排除跳过不入库）及自定义 `variety_extra_keywords`，零迁移持久化于 `SystemConfig`，全链路打通全局默认（`GET/PUT /api/monitor-organize/episode-mode`）、单整理任务覆写、实时整理（`runner.py` + `nfo.py` Season 00 回退查 TMDB 原季简介）、存量综艺重编号（`renumber.py` 支持改名并移入 `Season 00` + 落地校验）与 AI 工具 `renumber_variety_library`。
- **v2.38.3 夸克 TV 真 302/内外网多码率 + `/dl/` Token 鉴权 + 旧版 CASX 139 秒传迁移 + STRM 目录预览与 80T 后台异步断点续扫 + Telegram 统一代理 + 22 项审计收口版（零新迁移，OpenAPI 413 路由，零新依赖）**：
  - **夸克实战 & `/dl/` Token 闭环**：空 `static_lsdir_cache_path` 自动首扫 + 空缓存账号告警；`QuarkAdapter` 新增 TV API 真 302（`method=download`）与多码率转码流（`method=streaming`，外网无转码/纯 Cookie 自动平滑降级 `fallback-raw`，`.m3u8` HEAD 禁回填原片体积），新增 `_tv_refresh_lock` 并发续期去重与中文/errno 自动续期；`is_ip_intranet` 解包 IPv4-mapped IPv6（`::ffff:192.168.x.x`）；新增 `dl2_url_token` 全链路闭环（预热/反代剥离 query、跨盘搬迁注 `X-DL2-Token`、`/api/dl2/resolve` 补 Token、Nginx 播放日志改 `$uri` 脱敏、DB 瞬时异常保旧缓存防 Fail-Open 及备份脱敏清理 `Dl2UrlToken`）；
  - **旧版 CASX 迁移与防并发副本**：独立解析旧版 `.cas` 侧车并优先源账号（移动 139 `_personal_kd_post("/hcy/file/create")`）本盘 SHA256 秒传，统一剥离媒体前缀与大小写不敏感 `cas/` 前缀消除双前缀死循环；`/dl2/cas` 接入 `dl2_single_flight` + 按路径互斥锁 + 原子写盘；新增 `POST /api/dl302/cas/migrate-legacy`（`dry_run` + 适配器复用 + 仅扫启用号），STRM 自动跳过未纳管 `.cas` 及 `_legacy_casx`；
  - **STRM 目录预览 & Telegram 代理收敛 & OpenCode Zen 兼容 & 综艺 Emby 槽位编号与 NFO 改造 & 追剧详情选链 & 通知页重构/AI 工具/renumber/D-53/O-4**：新增 `GET /api/dl302/strm/preview` 与 `/file-preview`（限字节读、防软链与隐藏目录）；Telegram 统一复用出站代理（修复带认证代理测试掩码还原、区分 `outbound_proxy`/`env_proxy`/`direct` 及业务 vs 网络报错，前后端统一「出站代理 / 启用出站代理」文案）；AI 识别与智能体新增 `OpenCode Zen` 预设并自动兼容 `/responses`、`max_completion_tokens`、去 `temperature` 与透出 HTTP 400 明细（Issue #3）；AI 智能体工具扩展至 **32 项**（新增通知与企微双向 6 项工具，含审批全量脱敏，新增 `query_drive_account_logs` / `manage_drive_account` 网盘账号日志查询与运维管理工具，`renumber_variety_library` 支持 `strategy='slot'`）；补齐网盘账号专属运行日志全链路埋点（签到/探测/配置变更/缓存刷新/302 冷却）、账号页右侧日志抽屉+日志中心快捷板块联动；通知配置页重构为 6 常用置顶 + 12 折叠、补全企微机器人 vs 企微应用对比并直出 `/api/inbound/wecom` 回调卡片；追剧任务支持在搜索详情弹窗直接「替换主链接 / 添加到备用链接」（含子目录定位与 `刚看过` 高亮）；TMDB 兜底重命名升级综艺播出日期 `air_date`（±2 天）精确匹配、期数标题反查、先导片 `S00` 及 Emby 原生多版本防覆盖后缀；监控整理与刮削新增 **`variety_episode_mode='slot'` Emby 槽位编号**（`期号×100+档位`，`S01E0301/0310/0330/0340`，先导片 `S01E0001`，纯月日 `S01E112601`，普通剧集零影响）、NFO/STRM 刮削双链路用真实期号查 TMDB 并写 `<lockdata>true</lockdata>` 防覆盖、修复 `runner` `per_file` 覆盖 Bug 与 `renumber_variety` 传 `account_name` 崩溃，并在前端补齐全局/任务级策略与一键重编预览弹窗；聚影 `X-App-Id` 清空/签到 401 暂停与指数退避/全路径 SSRF；企微/飞书裸 Key 与脱敏；D-53/O-4 收口；移动云盘签到升级 2026 新版 `POST /ycloud/auth-service/auth/tyrzLogin`（含时间戳与 MD5 签名）彻底修复旧网关 502 缺上下文问题；`Dockerfile` 两阶段统一清华优先三源自动回退。
- **v2.38.2 全量复审 20 项缺陷清零收口版（零新迁移，OpenAPI 401 路由，全量 pytest 零失败，零新依赖）**：
  - **P1（5 项）**：`/dl2/` Failover 按实际解析账号写缓存键 + SWRR/Smart 热直链缓存亲和（消除单次播放 `HEAD`+多段 `Range` 放大 N 倍冷解析与快缓击穿）；`dl2_stream_proxy.py` 刷链重连先建新流再关旧流防 `StreamClosed`；`is_workflow_running()` 绑定调用方 `db.get_bind()` 隔离会话；通知设置防 `HTTP://` 大小写绕过与 8 个自定义 URL 渠道发信期 SSRF + `allow_redirects=False` 加固；
  - **P2（7 项）**：`net_safety` 放行真实域名透明代理 Fake-IP (`198.18.0.0/15`)，Web Push 强制 `https://` + 禁重定向 + 继承 `notify` 代理；`_scrub_sqlite_snapshot_secrets` 补全 `authorization` 脱敏；`outbound.py` 脱敏内嵌 `user:pass@`、探测加 `resolve_dns=True`/`allow_redirects=False`；移除 `routes/tasks.py` 残留 `db.close()`；`AgentSettingsPanel.vue` 企微白名单 UI 对齐默认拒绝并补 `allow_all_users` 开关；更新 2 条旧测试 mock；全站 21 个路由文件 119 处审计 IP 统一 `get_client_ip(request)`；
  - **P3（8 项）**：修正工作流冲突检测多步/plan 边界、移除 `/dl2/` 过宽 `"vip"` 关键词、139/光鸭刷新锁与落库、图片代理禁 SVG + `nosniff`、登录背景读路径去同步 DNS、`PUT /api/backup/schedule` 含凭据需 `USER_WRITE`、`library_migrate` 失败透出原因与 `subreq` 验签前置。
- **v2.38.1 `/dl2/` 多账号权重负载均衡与智能最优选路 + 工作流防冲突方案 A + 跨盘/本地同步导航重组版（零新迁移，OpenAPI 401 路由，零新依赖）**：
  - **`/dl2/` 多账号播放负载均衡与智能选路**：新增 `dl2_route_strategy`（`priority`/`weighted_rr`/`smart`）、`dl2_prefer_cached_account`（`lsdir` 缓存精准命中优先）与单账号 `dl2_weight`（`0..100`，`0`=故障备胎）；实现 SWRR 平滑加权轮询、基于 EWMA 耗时/错误率/401-429 冷却/非会员大文件限速的智能最优选路、无缝 Failover 与 `GET /api/dl2/stats` 路由遥测，配套 302 选路设置与账号权重 UI；
  - **工作流防冲突方案 A**：`monitor_organize/runner.py` 支持 `skip_post_actions` 接管跳过任务自带 STRM/NFO/刷库/通知；新增 `detect_workflow_conflicts()`、`WorkflowOut.conflicts` 与 `POST /api/workflows/check-conflicts` 检测定时轮询重叠、后置动作重复及 `apply` 绕过 `dry_run` 保护；前端新增定位横幅、实时冲突预警与一键开启工作流接管；
  - **导航精简**：将「同步」重命名为「跨盘/本地同步」并移入新建的一级「网盘」分组（与「网盘账号」同组，保留 `/sync` 路由零破坏兼容）。
- **v2.38.0 全量代码与安全审计 28 项缺陷清零版（新增幂等迁移 `20260912_schema_align_bigint`，OpenAPI 400 路由，零新依赖）**：
  - **P0（3 项）**：企微 AI Agent 白名单默认拒绝 + IM 审批按 `(channel, peer_id)` 校验会话归属；修复 `telegram_capture`/`offline_downloads`/`ai_agent` 4 处必崩签名/字段；`config-export?include_secrets=true` 要求 `user:write`，递归脱敏 `system_configs` 并补齐 SQLite 快照全凭据表清理；
  - **P1（9 项）**：移除 AI Agent 空权限 Fail-Open；`/api/dl2/health` 补齐 `TASK_READ` 鉴权；`/api/media/proxy-image` 禁用自动跳转防 SSRF + `413`/`415` 流控与 128 分片锁；WebPush/通知出站校验与路径/代理脱敏；`Cloud115Adapter.supports_recycle_clean = True`；`/dl2/` 流式反代先刷链再单键逐出/续传严格 206/`.cas` UA 分桶/快缓加 `account_id`；`monitor_file_records.size` 升 `BigInteger`；`guessit_fallback` 默认正则零告警全加载；登录页中文报错与搜索外链协议过滤 + `noreferrer`；
  - **P2 / P3（16 项）**：适配器缓存/初始化加锁、光鸭/139 刷新落库、`aliyun` 路径反转修正；CAS 目录 `data.fid` 兼容/流式限字节防 OOM/惰性取源直链；`write_gate` 移出远端扫盘、`is_workflow_running` 独立短事务、`tasks.py` 去提前关库；`emby_drift` 去伪绿、`emby_webhook` 过滤 `library_ids` 与 `LIKE` 转义；`/api/subreq/*` 切齐 `SUBREQ_READ/WRITE`；Alembic `compare_metadata` **0 差异**；OpenAPI & `api.gen.ts` 刷新至 400 路由；前端异常/筛选空态/库健康初载续接轮询及 CSV 防公式注入、审计 IP 代理头收口。
- **v2.37.19 登录页 1600px 豆瓣高清横版剧照与登录卡视觉精修版（零新迁移，OpenAPI 400 路由，零新依赖）**：
  - 登录页豆瓣背景由 270px 缩略图升级为优先拉取 1600px 级横版高清剧照（`view/photo/l`，无横版剧照时升级 `l_ratio_poster`），默认模糊度降为 `0 px`（默认清晰直出，可在「设置 → 登录页外观」自行调模糊）；
  - 移除登录卡片「欢迎回来」上方多余的顶部 `h-1` 装饰细线。
- **v2.37.18 登录页豆瓣全局背景 + D-52 面板补齐 + 脆性测试根治版（零新迁移，OpenAPI 400 路由，零新依赖）**：
  - 登录页支持全局自定义背景（默认豆瓣热门电影海报，经站内 `/api/media/proxy-image` 缓存代理，支持豆瓣分类切换 / 自定义图片 URL / 纯色光晕，及模糊度/遮罩/轮播配置），新增 `GET /api/auth/login-background` 与「设置 → 登录页外观」实时预览面板；
  - 媒体库健康页补齐 D-52 「强制覆盖」开关与「预演补齐（dry_run）」入口及 `planned_samples` 样例展示；
  - 根治 `test_a3_r284_preview_parallel_timeout_budget_and_cache` 单账号 `acc_lock` 竞态假失败（连续 5/5 稳定通过）；补齐 F-042 通知模板 `{applied}` `{skipped}` `{redundant}` 变量提示。
- **v2.37.17 光鸭云盘官方直链接口修复版（零新迁移，OpenAPI 397 路由，零新依赖）**：
  - 修复 `GuangyaAdapter.get_download_info_by_fid()` 错传 `json_body`/`auth` 参数与旧猜测路径 `/file/download`，切换至实测官方接口 `POST /nd.bizuserres.s/v1/get_res_download_url`（`{"fileId": fid}`），透传 `size` 兼容 `/dl2/` 0ms `HEAD` 直出，并在非会员大文件限制（`code=254`）时清晰透出上游中文原因；空盘 `usedSpaceSize` 缺失时自动补零显示。
- **v2.37.16 D-52 MediaInfo 按字段补全 + dry_run 预演 + probe_missing 解耦版（零新迁移，OpenAPI 397 路由，零新依赖）**：
  - `POST /api/library-health/sync-mediainfo` 复查已有侧车是否具备有效 `bit_rate`：完整则跳过，缺失则按字段合并补全并保留原自定义字段（返回 `created` / `merged` / `incomplete_existing`）；
  - 新增 `dry_run: bool = False` 严格只读预演模式（返回 `would_create` / `would_merge` / `would_overwrite` / `planned_samples`）；
  - `probe_missing` 与 `overwrite` 彻底解耦，无需开启 `overwrite` 即可对缺码率的既有侧车执行低频 Emby 探测补齐。
- **v2.37.15 Telegram 机器人自然上下文聊天回复与直连 AI 对话版（零新迁移，OpenAPI 397 路由，零新依赖）**：
  - 修复 Telegram Bot 收到 `/menu`、`/ai`、`/settings`、`/accounts` 等新命令或用户输入时仍静默编辑顶部旧控制台消息的问题，改为一律在聊天底部发送新消息回复（仅点击内联按钮时原地刷新卡片）；
  - 空闲态直接发送自然语言文字（已配置 AI 智能体时）无需先输 `/ai`，直接多轮上下文对话并支持内联审批。
- **v2.37.14 8 盘实机联测修复版（零新迁移，OpenAPI 397 路由，零新依赖）**：
  - 修复 `QuarkAdapter.resolve_download_by_path()` 缺少模块级 `import re` 导致 `/dl2/quark/` 报 `NameError` 的缺陷；
  - 修复 `dl2_stream_proxy.py` 在 UC 等流式反代通道收到 `HEAD` 时直接转发上游 CDN 触发 `502` 的缺陷：已知文件大小时 0 ms 直出 `200 OK + Content-Length`，未知大小遇 CDN 拒绝 `HEAD` 自动回退 1 字节 `GET Range: bytes=0-0` 探测总大小，不误逐账号缓存。
- **v2.37.13 Emby 一键补齐 MediaInfo + Telegram/企微 AI 智能体与诊断日志 + MTProto 保活 + UC 官方网页扫码得 Cookie 版（零新迁移，OpenAPI 397 路由，零新依赖）**：
  - 新增 `POST /api/library-health/sync-mediainfo` 与媒体库健康页「补齐 MediaInfo / 低频探测缺失项」入口：直接读取 Emby 已有 `MediaSources` 原子写入 `*-mediainfo.json`（零网盘流量），并支持限额低频触发 Emby 探测后自动重扫健康报告；
  - Telegram Bot 接入全局出站代理回退、Token 脱敏、保存即唤醒 `reload()`、`getMe` + `sendMessage` 双步诊断与 Tab 4「运行与诊断日志」（`GET /api/telegram/logs`）；主菜单升级 10 键 5 行控制台，新增 `/ai` / `/agent` 多轮智能体对话与 inline 审批按钮；新增企业微信自建应用双向回调 `GET/POST /api/inbound/wecom`（纯 Python 官方 `WXBizMsgCrypt` 加解密）与 `GET/PUT /api/ai-agent/wecom`、`POST /api/ai-agent/wecom/test`；
  - 修复 MTProto 个人账号保存监控配置时丢失 `session_string` 导致预演按钮变灰和刷新显示未登录的问题；补全资源搜索 / OpenList / 重命名规则刷新按钮旋转与 toast 反馈；
  - UC 网盘升级对接官方 `api.open.uc.cn` + `su.uc.cn/1_n0ZCv` 网页扫码登录，扫码确认后自动核销并换取完整网页 Cookie（`__puus/__pus`）；移除 123 云盘受滑块限制失效的短信登录入口，美化网盘缓存刷新报错中文提示。
- **v2.37.12 主开关签到联动 + GitHub 零限额版本检查 + D-51 天翼原生回收站查看版（零新迁移，OpenAPI 392 路由，零新依赖）**：
  - 聚影（`jying.top`）/ RE0（`re0.me`）主开关关闭时前后端与每日定时签到三层联动停用（`run_due_site_checkins` 跳过未启用站点，前端联动置关并提示）；
  - `GET /api/health/version-check` 支持可选 `GITHUB_TOKEN`/`GH_TOKEN`，且在 `api.github.com` 遇到共享代理 IP 限流（`403`/`429`）或异常时自动回退至零配额限制的 `github.com/{repo}/releases/latest` 302 重定向与 `tags.atom`；
  - D-51 收口：保留天翼 `/_回收/` 软删保护不变，`GET /api/drive-accounts/{id}/trash` 支持 `?scope=native` 切换查看官方原生回收站，新增 `POST /api/drive-accounts/{id}/trash/native-clean`（显式 `confirm=true` + 审计日志）并在面板与配置页明示不可恢复风险。
- **v2.37.11 聚影个人 Key 抗风控收紧 + GitHub 图标与版本检查版（零新迁移，OpenAPI 391 路由，零新依赖）**：
  - 聚影个人 API Key 模式全局单并发串行（并发 `1`），单次详情扇出上限由 `3/5` 压低至 `1`（普通）/ `2`（深度，支持环境变量覆盖），请求间隔拉大至 `2.5–4.0s`，默认小时软配额降至 `40` 次/小时；
  - 顶栏右侧新增 GitHub 图标直达 `https://github.com/hufangchao123/cloudautostrm`（有新版本时亮绿色更新圆点），新增 `GET /api/health/version-check`（10 分钟缓存、Release/Tag 自动回退、支持出站代理与 `APP_GITHUB_REPO` 覆盖），用户菜单新增「检查版本更新」与「查看新版本」入口。
- **v2.37.10 Alpine 线程栈 SIGSEGV 修复 + 追剧表单防误关 + 天翼原生回收站定时清空版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - `app/main.py` 提升新线程栈至 `2 MiB` 并开启 `faulthandler`，`share_preview_batch.py` 加单账号适配器调用锁，根治 `POST /api/tasks/suggestions/verify` 在 Alpine musl 下并发触发 `SIGSEGV → 502`；
  - `CreateTaskSheet.vue` 遮罩防穿透与未保存表单防误关，`ResourceSearchDialog.vue` 校验失败不再误标全量不可选，`JuyingProvider` 区分 `401` Key 无效与 `403` 防爬盾/风控；
  - 新增天翼云盘官方原生回收站定时自动清空（`listRecycleBinFiles.action` + `CLEAR_RECYCLE`，零迁移开关 `recycle_auto_clean_enabled` + `recycle_keep_days`，复用每日 `03:15` 清理任务）。
- **v2.37.9 Telegram/订阅中心排版统一 + 用户手册全面更新版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - 修复 `TelegramPage.vue` `PageHeader` 缺图标/副标题、页签样式不统一以及主体铺满全屏无左右边距的问题，并同步为 `SubscriptionsHubPage.vue` 补齐 `mx-auto max-w-7xl` 居中容器；
  - 用户手册（`DocsPage.vue`）全面同步至 `v2.37.9`：新增追剧与 115 离线（含 HTTP 直链/广告过滤/磁力订阅）、Telegram Bot/MTProto 监控、监控整理与媒体库健康分档巡检 3 大章节，并清除旧 Go `dl302 :9000` 口径、补全纯 Python `/dl2/` & CAS、STRM 全量防护、115 回收站定时清空与聚影/Re0/CloudSaver 说明；
  - 顺手补齐 `offline_downloads._is_blocked_direct_host()` 私有内网网段（`ip.is_private` / `is_reserved` / `is_multicast`）与 `.local` 拦截，与全站 `net_safety` 口径统一。
- **v2.37.8 115 离线下载 HTTP(S)/ed2k/FTP 直链放开版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - D-39 放开 115 离线下载直链：按目标网盘 `offline_supported_schemes` 区分协议——115 支持 `magnet:?` / `http://` / `https://` / `ed2k://` / `ftp://`（拦截空主机、空白及 `localhost`/回环地址返 `400 OFFLINE_URL_INVALID`），磁力专属网盘保持 `400 OFFLINE_MAGNET_REQUIRED`，不支持离线网盘返 `400 OFFLINE_UNSUPPORTED`；前端 `OfflineTasksSection.vue` 动态放开校验与表单提示。
- **v2.37.7 追剧已完结精准口径 + CloudSaver 25s 超时/60s 短熔断 + 默认日韩剧规则版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - 追剧任务新增 `subscription_completed` 精准口径：未实际转存/未追平的任务不再误进「已完结」分组（电影显示「已上映」、剧集显示「全集已出」留在「进行中」），`POST /api/tasks/drama/stop-completed` 经 `evaluate_drama_task_completed()` 把关绝不误停待搜源任务；
  - `CLOUDSAVER_TIMEOUT` 读超时由 `8s` 放宽至 `25s`（支持 `CLOUDSAVER_READ_TIMEOUT_SECONDS` 覆盖，超时提示精确显示秒数），自建源 `cloudsaver`/`pansou` 熔断窗口由 10 分钟缩短至 `60s`；
  - 新用户默认分类规则第 7 条统一改为 `日韩剧`（`电视剧/日韩剧`），不覆盖老用户配置。
- **v2.37.6 D-12 媒体库健康方案 B + TMDB 多类型搜索 + 115 回收站定时清空版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - **D-12（方案 B）**：媒体库健康巡检新增分辨率分档阈值（UHD/FHD 电影 8 / 剧集 4 Mbps，SD/<1000p 电影 3 / 剧集 2 Mbps，均支持 `LIBRARY_HEALTH_*` 环境变量覆盖）、两级忽略清单（`LIBRARY_HEALTH_IGNORE_GLOBS` 默认 `**/综艺/**,**/预告/**,**/花絮/**` + 库根 `.healthignore` 高优先级）、缺 mediainfo 独立入 `quality_unknown`（info 级），每条明细输出 `severity: severe|info`，`selfcheck` 仅当 `severe > 0` 报 WARN 并输出两段文案与 `severe_counts`；前端新增「质量未知」卡片与 `需处理`/`仅提示` 徽标。
  - **TMDB 搜索改搜全部**：追剧任务编辑/新建抽屉 TMDB 搜索改用 `type="multi"` 同时返回电影与剧集并带类型徽章，点选自动同步切换类型。
  - **115 回收站查看/还原/定时清空**：`Cloud115Adapter` 实现 `recycle_list`/`recycle_restore`/`recycle_clean`（`/rb`、`/rb/revert`、`/rb/secret_del`），账号设置新增 `recycle_auto_clean_enabled`（默认关）、`recycle_keep_days`（默认 30 天，`0`=清空全部）与可选 6 位 `recycle_password`，接入每日 `03:15` 定时清理与手动清理接口。
- **v2.37.5 追剧完结自删全入口闭环版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - 补齐卡片「▶ 运行」（`POST /api/tasks/run/stream`）及批量执行（`POST /api/tasks/run-all`、`/run-all/stream`）的完结自动删除挂接，SSE `done` 返回 `task_deleted` 并由前端 `StreamLogDialog` 弹窗提示与刷新列表；
  - `POST /api/tasks/drama/stop-completed` 同步覆盖已上映电影（`movie` + `Released`）与已完结剧集（`tv` + `Ended`/`Canceled`），编辑已完结任务开启自删保存时给出引导提示。
- **v2.37.4 彻底根治 D-46 & D-47 跨盘 115 原生上传/秒传版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - **D-46（P1）**：`cloud115_upload.init_upload()` 改为按 key 字典序编码 `urlencode(sorted(form.items()))`（使 `userid` 恒在末尾，根治 115 服务端未剥离 AES-CBC PKCS#7 填充污染末尾 `token` / `sign_val` 导致的 `statuscode=400 msg=token invalid`）；`status=7` 缺失 `sign_range_reader` 或区间长度异常明确抛错；报错带脱敏诊断上下文；`upload_stream()` 校验上游流完整性。
  - **D-47（P2）**：修复 `sync_executor_dl302.py` 调用 `native_cas.lookup_cached_hashes()` 误传 `SessionLocal` 首参导致缓存恒失效的问题，命中缓存的大文件跨盘 115 直接 0 字节下载判秒传。
- **v2.37.3 追剧任务「订阅完成自动删除」开关版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - 追剧任务新增 `extra.auto_delete_on_complete` 开关（默认关闭）：当剧集已完结（TMDB `Ended`/`Canceled`）且追至最新集，或电影已完成转存，并在通知、联动同步与工作流钩子结束后，自动删除追剧任务本身（保留网盘文件与 STRM）并记录操作日志；支持定时调度、手动/流式运行与「一键停止已完结」入口；前端新建/编辑抽屉新增开关、任务卡片展示 `完结自删` 标签。
- **v2.37.2 D-46 / D-47 / D-48 / D-49 修复版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - **D-46（P1）**：`cloud115_upload.py` 恢复 10 位秒级 UNIX 时间戳（修复 13 位毫秒溢出 `k_ec` 4 字节 `uint32` 导致的 `token invalid`），升级 `_APP_VER = "36.2.28"` 与对应 UA，保持 `fileid` 大写并新增 `userkey` 缓存失效自动重刷重试（不打明文凭据）。
  - **D-47（P2）**：大文件传 115 在打开源流前先做 `get_upload_info` / `size_limit` / `get_oss_token` 预检并强制 `64 MiB` spool 上限；`sync_executor_dl302` 与 `library_migrate` 改为延迟打开源流并优先查 `cas_hash_cache` 零下载判秒传。
  - **D-48（P3） & D-49（P3）**：`library-repair/apply` 同步/异步入口提交前整体校验路径越界并直接返回 `400 LIBRARY_REPAIR_PATH_OUT_OF_ROOT`；`library_migrate.py` 显式传 `timeout=(15, 180)` 修复 `test_r2_55_no_requests_without_timeout` 假阳性。
- **v2.37.1 D-45 跨盘同步修复 + 库内重整异步引擎 + 全仓限流防封号加固版（零新迁移，OpenAPI 390 路由，零新依赖）**：
  - **D-45（P1）& 115 协议加固**：跨盘 native 同步与迁移在退出 Session/commit 前完成 `DriveAccount` 纯内存快照并翻译 `NATIVE_SOURCE_ROW_DETACHED`；115 4.0 `initupload` 修正为 13 位毫秒时间戳，统一 `/dl/` 与直链 UA，接入单调不减字节进度与事件明细。
  - **库内重整异步引擎与平滑进度条**：修复双心跳覆盖死锁 `35%`；新增有界线程池（`max_workers=2`）、`async_mode` 异步作业 + `GET/POST /api/library-repair/jobs/{job_id}[/cancel]`、分盘写节流、429 退避、连续失败熔断、优雅安全停止与前端切页刷新自动接管回显。
  - **全仓 5 项限流防封号加固**：`BaseCloudDriveAdapter` 升级进程级账号指纹共享节流锁并提高各盘安全间隔；`juying`/`re0` 增加站点级节流 + 小时软配额 + 429/CF 立即中止扇出 + 追番多词休眠；Telegram 捕获转存改 `max_workers=1` 有界队列 + 去重 + 抖动；`share_preview_batch` 降并发至 `2`（115 强制 `1`）+ 分盘节流；`/dl2/` 预热默认跳过 115（`ua_bound`）并加单飞锁；监控整理与重整回滚补齐退避、写节流、熔断与有界线程池。
- **v2.37.0 115 整理/上传与 STRM 安全加固版（D-37 / D-38 / D-40 / D-41 / D-42 / D-43 / D-44，零新迁移，OpenAPI 388 路由，零新依赖）**：
  - **D-43（P0）**：115（`POST /files/move`）与阿里云盘（`/file/move`）真实实现 `move_files`，并在 `applier` 与 `library_repair` 增加 `supports_move` 校验与移动后 `verify_move_landed()` 目标目录 `ls_dir` 核验，杜绝假成功。
  - **D-41（P1） & D-42（P3）**：`/strm/sync` 按 `account_ids` 子集执行 `prune_orphans` 时按独占路由/账号目录严格隔离并保护其他账号 `.strm` 与 manifest；清理孤儿 `.strm` 时联动清理同名及空剧目录的 `.nfo`/`poster.jpg`/`fanart.jpg`/`-thumb.jpg` 等 sidecar。
  - **D-37（P1） & D-38（P2）**：新增纯 Python 115 原生上传器 `cloud115_upload.py`（ECDH P-224 4.0 `initupload` 秒传 + 阿里云 OSS 单传/顺序分片直传 + 回调入库），跨盘搬运/同步原生支持 `cloud189` 与 `115`（及同账号快移）；不可用后端统一返回 `400 MIGRATE_BACKEND_UNAVAILABLE` / `SYNC_BACKEND_UNAVAILABLE`。
  - **D-40（P2） & D-44（P3）**：路径先验跳过 `match={}` 兜底规则与「未分类」目录名（`library_repair` 新增 `ignore_path_prior`）；`trash/purge-expired` 返回 `skipped_accounts` 与中文提示；`/api/system/overview` 补齐 `dl2`（含 `p50_ms`）统计。
- **v2.36.7 扫码登录全链路加固版（D-32 / D-33 / D-34，零新迁移，OpenAPI 388 路由，零新依赖）**：
  - **D-32（P1）**：`DriveAccountSheet.vue` / `DriveAccountAuthDialog.vue` 改为串行 `setTimeout` 轮询（同源并发恒为 1）+ 瞬态异常 `2s→4s→8s` 退避重试（中文提示「网络不稳，正在重试…」，屏蔽 `Network Error`）；115 上游读超时降至 `3.5s`（保留 `SCANED` 状态，消除 `slow >5000ms`），两条 poll 路由支持 `?wait=0`（2s 缓存复用 + 会话锁）。
  - **D-33（P3）**：新建支持扫码网盘账号未扫码且未填凭据点击保存时，前端直接拦截提示中文引导，不发 400 请求。
  - **D-34（P2）**：UC / 夸克 TV `_tv_api_request()` 先解析 JSON 业务错误再兜底 `raise_for_status()`，将 UC `HTTP 400 errno=11003`（「用户未确认授权」）正确映射为 `WAITING / 等待扫码确认`。

- **v2.36.6 D-31 全量测试 0 失败纯绿收口版（零新迁移，OpenAPI 388 路由，零新依赖）**：
  - 修复 D-31（`execute_re0_checkin_request` 防御性读取 `resp.text`/`resp.content`/`status_code` + 补齐 2 个测试桩）及 `test_v2210_dl2_perf.py` 并发单测漏桩 `_select_accounts` 竞态；新增 `scan_is_complete()` 全 5 分支、`rapid-dry-run` `hash_confidence` 三态与 `force` 缓存隔离直接单测；全量 pytest **649 条测试 0 failed**（641 passed / 8 skipped）。

- **v2.36.5 核验包 6 条缺陷 D-25~D-30 全面闭环版（零新迁移，OpenAPI 388 路由，零新依赖）**：
  - **D-28（P1）& D-29（P2）CAS 哈希与副本去重数据正确性加固**：彻底删除仅凭末级文件名+同体积跨账号复用；写 `.cas` 与真实秒传仅在 `expected_md5`/`expected_pre_md5` 一致时允许跨账号复用；只读试算新增 `hash_confidence` 与前 128 KiB `pre_md5` 抽样核验；`dedupe` 默认 `dedupe_strict=True`（上游无 MD5 不按体积盲目复用）；内置只读体检脚本 `backend/scripts/check-cas-hash-consistency.py`。
  - **D-25（P2）& D-26（P3）扫盘与 STRM 完整性收口**：统一 `scan_is_complete()` 判据并将禁删保护移出 `refresh_first` 分支（`refresh_first=False` + `full` + `prune_orphans=True` 强制降级 `stale_cache_without_refresh`）；Checkpoint `visited_keys` 超过 10,000 条自动分片落盘（最多 50 片 / 50 万目录，超限或分片缺失明确标记 `truncated=true` 与 `resume_partial=true`，绝不静默丢记录）。
  - **D-27（P3）& D-30（P3）搜索源作用域可观测与强制旁路**：新增 `drive_scopes_source`（`default`/`explicit`）、`default_drive_scopes`、`reset_drive_scopes` 及前端红色风控警示 +「恢复默认」；`GET /api/tasks/suggestions` 新增 `force=true` 旁路与前端「仍要强制尝试」按钮。

- **v2.36.4 搜索源网盘作用域短路 + 大盘首扫与 STRM 四项防护版（零新迁移，OpenAPI 388 路由，零新依赖）**：
  - **搜索源按网盘作用域请求前短路**：搜索源新增 `drive_scopes` 配置（聚影/RE0/Torznab/磁力 RSS 默认 `["115", "magnet"]`）；未启用 115 或夸克/天翼追番时在发起 HTTP 前直接短路跳过（零请求、不耗频次/Cookie）；前端设置页 5 张搜索源卡片均可自定义网盘芯片，115 磁力订阅支持勾选 `juying`/`re0`。
  - **大盘首扫与 STRM 四项生产防护**：① 跨账号全局扫盘并发闸门（`DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY`，默认 2）+ 分盘保守速率（115 默认 `0.5 req/s`）与 `±25%` 抖动；② 目录级限流 3 级退避重试（`3s→10s→25s`）+ 速率自适应减半 + 偶发坏目录跳过；③ 每 20 目录原子落盘 Checkpoint，重启/中断后直接断点续扫不重扫；④ 前置扫盘未完全成功时自动强制关闭 `prune_orphans`（只增不删），杜绝误删存量 `.strm`。

- **v2.36.3 RE0 (`re0.me`) 资源站 + 聚影/RE0 每日自动签到 + 出站代理作用域 + D-19~D-24 全面修复版（零新迁移，OpenAPI 388 路由，零新依赖）**：
  - **RE0 (`re0.me`) 资源站 & 双站每日自动签到**：新增 `re0` 搜索源（支持 Cookie 详情页直链提取与 OpenAPI 网关双模式、遇 Cloudflare 403 明确提示）、`POST /api/resource-search/sources/juying/checkin`、`GET /api/resource-search/sources/juying/checkin-stats`、`POST /api/resource-search/sources/re0/checkin` 及每日 `08:17` 自动签到调度（聚影 + RE0 + HDHive）；首填凭据自动启用；出站代理新增 `juying` 与 `re0` 独立作用域开关。
  - **D-19~D-24 & D-17 容错闭环**：**D-19** 拆分 `rapid_hit_drives` 与 `rapid_ready_drives` 并增 `confidence:"protocol"|"precheck"`；**D-20** `cas_hash_cache` 跨账号同文件指纹复用（`cross_account_cache`）；**D-21** CAS 落副本前 `dedupe=True` 幂等复用同体积已有文件消除 `(1)(2)` 冗余；**D-22** `migrate` `switch_strm=false` 不建 `.strm` 不刷库；**D-23** `GET /api/library-admin/migrate` 补全 `done_items`/`total_items`/`done_bytes`/`total_bytes`/`progress`/`current_file`；**D-24** 前端 401 失效去重弹提示并跳登录页；**D-17 容错** `/dl2/cas/媒体库/...` 自动剥离首段媒体根前缀。

- **v2.36.2 修复 D-17 `/dl2/cas/` 播放与 D-18 `purge` 清理 `done` + CAS 可观测性与只读秒传试算 + 搜索源凭据脱敏 + 聚影（jying.top）115 资源站版（零新迁移，OpenAPI 385 路由，零新依赖）**：
  - **D-17 & D-18 修复**：`dl2_redirect.py` 与 `native_cas.py` 全面支持 `/dl2/cas/<rel_path>[.cas]`、`/dl2/cas/<drive>/<rel_path>[.cas]` 及 `/dl2/<drive>/cas/<rel_path>[.cas]` 多源故障转移播放（缺清单返 404 而非 501）；`POST /api/dl302/cas/tasks/purge` 默认清理全部终态（`failed`/`done`/`success`/`cancelled`）而不触碰运行中任务。
  - **CAS 可观测性与只读秒传试算**：`GET /api/dl302/cas/tasks/{task_id}` 与 `/items` 返回截断展示的 `hashes`，并将 `rapid_hit_drives`（真正命中的盘）与 `rapid_probed_drives`（探测过的盘）严格分离；新增只读接口 **`POST /api/dl302/cas/accounts/{account_id}/rapid-dry-run`**（天翼只读探查 `initMultiUpload` 不落文件、其余原子落盘驱动如实做哈希与凭据只读预检，`file_created=false`）。
  - **资源搜索源凭据脱敏**：修复 `GET /api/resource-search/sources` 返出 CloudSaver 明文 JWT 的安全问题，统一将 `token`/`password` 脱敏为 `"***"` 并补全 `configured` / `token_configured` / `password_configured`，`PATCH` 自动忽略脱敏占位符防误覆盖。
  - **新增聚影（`https://www.jying.top/`）115 及多网盘资源站**：新增 `juying` 搜索源（支持个人 `X-API-Key` 与开发者 `X-App-Id + X-App-Key`、自动识别 115/夸克等多盘并拼接提取码）与前端配置卡片。

- **v2.36.1 D-16 自研 CAS 终态 `done` 对齐与历史 `success` 兼容修复版（零新迁移，OpenAPI 384 路由，零新依赖）**：
  - **D-16 P1 彻底闭环**：`native_cas.py` 完工终态统一写 `done` 并新增 `_normalize_cas_status()` 透明兼容映射历史 `success`/`partial`/`completed`/`finished` → `done`、`canceled` → `cancelled`，修复 CAS 完工后 `GET /api/dl302/cas/tasks/{id}`、`/items`、`/api/dl302/drivers` 与自检 `api.openapi_get_smoke` 报 500 的问题；`DL302CASTaskItemOut` 补全 `created_at`/`updated_at`；`dl302_cas.py` 终态批量清理补全 `done` ↔ `success` 对称映射并新增 D-16 回归测试。

- **v2.36.0 115 磁力搜索订阅源与广告过滤 + Telegram 机器人/MTProto 账号群组监控 + D-14 修复版（零新迁移，OpenAPI 384 路由）**：
  - **D-14 P1 根治 + D-9/D-13 收口**：修复 `native_cas.py` 裸 sqlite3 插入 `dl302_cas_task_items` 缺少 `created_at/updated_at` 导致生产库提交 CAS 必 500 的故障，对齐真实生产表结构；`classify.py` 将日剧（`ja`/`JP`）归入 `电视剧/韩剧` 避免落入未分类；新增 D-13 短信错码 HTTP 400 单测。
  - **115 磁力搜索订阅源与智能广告过滤**：新增 `torznab`（Prowlarr/Jackett）与 `magnet_rss`（DMHY/Nyaa/AcgnX/自定义 RSS）磁力搜索源、`magnet_subscriptions.py`（正则/体积筛选 + `info_hash` 去重 + 每 30 分钟自动提交 115 离线）及 `offline_ad_filter.py`（115 离线完成后、整理前自动清理推广扩展名/广告关键词/小体积广告视频/小型 `.txt`/空广告目录，绝不误删字幕与 NFO，支持 `dry_run` 预览）。
  - **Telegram 机器人自动捕获 & MTProto 个人号群组监控**：Bot 支持 `channel_post`、白名单群组捕获及私聊直丢磁力/8 盘链接自动执行；新增 `telegram_user_monitor.py`（`telethon==1.38.1`，Web 验证码/2FA 登录 + Fernet 加密会话 + 群组频道可视化勾选监听 + 最近消息扫描）与独立前端页 **`/telegram`**。

- **v2.35.1 D-8 解密精准定位清理 + 红队体检 6 项核心加固版（零新迁移，OpenAPI 365 路由，零新依赖）**：
  - **D-8 可观测性与坏密文清理**：`crypto.py` + `base.py` 补全解密失败日志上下文（精准打印 `table.field id=<row_id> label=<name> key_hint=<前6位...(len=N)>`）；新增 `POST /api/credentials/cleanup-undecryptable`（支持 `dry_run`、指定目标/全量清理、默认强制前置含密钥备份）及前端「一键清理异常密文」按钮。
  - **红队体检 6 项加固**：① 自研 CAS 对夸克/UC/光鸭拉流算哈希改为 **8 MiB 有界 Range 窗口 + 中途 401/403 续链**，避开 100 KB/s 限速；② 修复 `native_cas.py` 两处 `AdapterFactory.create_adapter` 参数错位导致跨盘秒传与天翼 `.cas` 上传静默失败的 P1 真 Bug；③ `/dl2/` 同步换链、`HEAD` 探测与流式续链全部 `asyncio.to_thread` 下沉不阻塞多路播放；④ 自定义插件 `/test` 补齐超管校验与 20 次/分钟频控；⑤ `drive_account_token_locks.refresh_token` 升级 `EncryptedText` 并纳入 12 表加密审计；⑥ 可选反代插件增加 50 MiB 请求体上限（413）与热重载线程 `join` 收尾。

- **v2.35.0 D-7 P0 夸克/UC/光鸭播放满速窗口 + 路线 B 体验闭环版（零新迁移，OpenAPI 364 路由，零新依赖）**：
  - **D-7 P0 彻底解决夸克/UC/光鸭开放式 Range 播放卡死**：`dl2_stream_proxy.py` 将无 Range、开放式 `bytes=N-` 与超大有界 Range 改写为上游 **8 MiB 有界窗口连续流式循环**（`DL2_PROXY_WINDOW_MB=8`，零缓冲、零 sleep、支持长片中途 401/403 无感续链），保留片头 2 MiB / 片尾 1 MiB 快缓与精确 `200`/`206`/`416` 语义。
  - **路线 B 体验闭环**：`/dl2/` 支持同盘备用账号自动故障切换与连续 3 次 401/403 异步去重告警（6 小时冷却）；自定义插件新增在线安全「干跑测试」与最近 20 条运行日志/熔断原因查看（`POST /api/(sync-)plugins/{key}/test`、`GET /api/(sync-)plugins/{key}/logs`）；CAS 页面新增「单作品 CAS」范围提交弹窗。

- **v2.34.0 路线 A · 工程基建、死代码收口、依赖探针修复与一键明文凭据加密版（零新迁移，OpenAPI 360 路由，零新依赖）**：
  - **第四道静态门禁**：新增 `check_cross_module_calls.py`（AST 校验全仓 401 文件跨模块 import/属性/调用签名，接入 `run_tests.sh` 与 `pytest`），捕获并修复 `http.py` 与 `backup_restore.py` 2 处隐藏参数缺陷。
  - **依赖连通性探针修复 & 死 gRPC 收口**：`/api/health/probes` 移除对已删除 Go `:9000/:9001` 的 TCP 探测，改探纯 Python 自研 `/dl2/` 与 CAS 引擎；修复存在报错仍显示「全部健康」的汇总逻辑并精确提示 TMDB 密文主密钥不匹配；`dl302_grpc_client.py` 去除默认 `127.0.0.1:9001` 拨号。
  - **一键安全加密存量明文凭据 + 静默异常压降 + OpenAPI 360 同步**：新增 `GET /api/credentials/encryption-audit`、`POST /api/credentials/encrypt-plaintext` 与前端凭据健康页「静态加密体检 & 一键加密存量明文」卡片（先强制含密钥备份、幂等加密且列出异常密文）；核心模块压降 41 处静默 `except`（`346` → `305`）；消除 2 条 Pydantic v2 告警并同步 360 路径 `frontend/openapi.json`。

- **v2.33.0 100% 纯 Python 架构里程碑版（零新迁移，OpenAPI 358 路由，零新依赖）**：
  - **彻底移除 84 MB Go `dl302`**：删除 `dl302-master-linux-amd64`/`arm64` 及 `[program:dl302]`，容器仅保留 `uvicorn` + `nginx` 双进程，镜像体积大幅下降；Nginx 新增 `upstream python_backend (keepalive 32)` 将 `/dl2/` 与 `/dl/`（含 `/dl/auto/`）统一路由至 Python FastAPI，历史 `.strm` 零修改无缝播放。
  - **可选纯 Python 反代 302 插件**：新增 `dl2_reverse_proxy.py` 与 `GET /api/dl2/reverse-proxy/status`、`POST /api/dl2/reverse-proxy/reload`，默认 `REVERSE_PROXY_302_ENABLED=0`（零开销不监听端口），按需开启后复用「反代设置」支持 Emby/Jellyfin 302 劫持与 CIDR 内网旁路。
  - **全站 10 盘默认 Fernet 加密 + 单作品 CAS 范围提交 + 全局审计清零**：`DRIVE_CREDENTIALS_ENCRYPT_ALL` 默认 `1`（全 10 盘凭据落密文、透明兼容读旧明文）；`POST /api/dl302/cas/accounts/{id}/tasks` 支持 `base_path`/`dir_paths`/`file_paths` 单作品/单文件粒度提交；完成全局前后端功能与安全代码审计（全量后端 620+ 测试 100% 通过、前端 `pnpm build` 0 错、`v-html=0`、358 路由权限矩阵全校验）。

- **v2.32.0 自研 Python CAS 秒传引擎 + 全仓跨模块调用体检清零 + 用户手册完善版（零新迁移，OpenAPI 356 路由，零新依赖）**：
  - **纯 Python 自研 CAS 引擎**：全面接管 `/api/dl302/cas/*`（默认 `CAS_BACKEND=native`），支持 8 盘单遍流式多哈希（MD5/SHA1/SHA256/115 `pre_sha1`/天翼 10 MiB `slice_md5`）、`fast_compute` WAL 哈希缓存复用、7 盘零流量原生秒传（189/115/139/123/quark/uc/aliyun）、`.cas` 多源自动故障转移 `/dl2/` 播放，以及跨盘搬运至天翼的 CAS 缓存秒传优先与 `GET /api/dl302/cas/engine` 监控接口。
  - **全仓跨模块调用体检清零 + D-5 修复**：修复 AI 智能体 13 处工具调用/签名/解包缺陷（`check_strm_and_emby_health`、`query_operation_logs`、`run_system_selfcheck`、`sync_strm_files` 等全部恢复正常）、工作流 CAS 节点（`submit_dl302_cas_task`）及 3 处遗留失效引用，全仓跨模块审计 0 问题；自动清理已移除内置插件（`alist_strm*`/`smartstrm`）残留 DB 幽灵行（D-5）。
  - **站内用户手册（`/docs`）全面完善**：补齐自研 `/dl2/` 8 盘播放、自研 CAS 秒传、扫码/短信登录与天翼软删隔离区、AI 智能体助手与自定义插件 5 层安全护栏完整指南。
- **v2.31.1 自定义插件安全上传（5 层防瘫痪/防爆破护栏）+ `/dl2/` D-3/D-4 修复版（零新迁移，OpenAPI 355 路由，零新依赖）**：
  - **自定义插件安全上传与 5 层护栏**：支持超管上传自定义转存/同步 `.py` 插件（持久化至 `<APP_DATA_DIR>/custom_plugins/{cas|sync}/`，升级镜像不丢失；提供标准模板下载与自定义插件删除）；内置 5 层防容器瘫痪与防网络爆破护栏（仅超管 + `ALLOW_CUSTOM_PLUGIN_UPLOAD` 开关 + 默认禁用 + 禁覆盖内置；AST 静态扫描拦截 `subprocess`/`os.system`/`eval`/`exec`/`shutil.rmtree`/顶层死循环；单次钩子 30s 超时与 4 线程池隔离；单插件 30 次/分钟频控 + 外联 URL 校验；连续失败 5 次自动熔断禁用并落库 `circuit_open`）。
  - **`/dl2/` P3 缺陷闭环（D-3 / D-4）**：`HEAD /dl2/<redirect_drive>/...` 改服务端直出 `200 OK` + `Accept-Ranges: bytes` + 精确 `Content-Length`（优先 `lsdir` 缓存 0 ms，兜底 `GET Range: bytes=0-0`），消除跟随 307 触发 S3 GET-only 403；`POST /api/dl2/resolve` 默认脱敏 `account_name`（`?include_account=1` 可选）并补全 `account_id` / `expires_in` / `expires_at`（UTC `Z`）；`/dl2/*` 响应头去 `X-DL2-Account` 改 `X-DL2-Account-Id`。
- **v2.31.0 全 8 盘自研 `/dl2/` + 3 项播放提速 + D-1/D-2 修复与抽屉短信登录版（零新迁移，OpenAPI 350 路由，零新依赖）**：
  - **P2 缺陷闭环**：修复 D-1（`library_migrate._dst_exists` 改三态 `True/False/None` + 逐级实时 fid 解析，杜绝把列举失败误判成目标不存在）与 D-2（夸克/UC 回收站还原改真实端点 `/1/clouddrive/file/recycle/recover` + 异步 `task_id` 短轮询与 `pending` 留痕）。
  - **自研 `/dl2/` 8 盘全原生覆盖 + 3 项提速**：新增夸克/UC/光鸭 Range 流式反代（长连接池 + 片头 2 MiB/片尾 1 MiB 内存快缓）、播放时自动异步预热下一集、天翼 >950 MiB 文件短路直调 `getFileInfo.action`；新增外部反代标准解析接口 `POST /api/dl2/resolve` 与 Python 原生天翼家庭云列表。
  - **添加/编辑账号短信体验 + 仓内清理**：在「添加/编辑网盘账号」抽屉内嵌手机短信登录卡片（预创建 `/api/drive-accounts/auth/sms/start` + `submit`）及编辑保存自动触发二次短信弹窗；清理 `frontend-old/` 等死文件与 6 个外部旧 STRM 冗余插件（注：Go `/app/dl302` 暂留用于兜底 CAS，下一版 `v2.32.0` 自研 Python CAS 后于 `v2.33.0` 彻底移除）。
- **v2.30.0 全网盘手机短信登录 + 自研 `/dl2/` 5 网盘真 302 引擎版（零新迁移，OpenAPI 347 路由，零新依赖）**：
  - **多网盘手机短信验证码登录**：新增统一入口 `POST /api/drive-accounts/{account_id}/auth/sms/start`，打通 **天翼云盘 (`cloud189`)** 直接手机号短信登录（`sendSmsCode.do` + `loginSubmit.do dynamicCheck=TRUE`）、**中国移动云盘 (`cloud139`)** `mail.10086.cn` RSA+XML 短信验证自动换取 `Authorization`（免抓包）、**123 云盘 (`123pan`)** 手机号短信登录（风控触发滑块时清晰中文提示），前端补齐「短信登录」快捷按钮与 60 秒倒计时弹窗。
  - **自研 `/dl2/` 多网盘真 302 引擎**：由仅天翼单盘扩展至 **5 大直链网盘**——`/dl2/189/`（天翼）、`/dl2/115/`（115 内置纯 Python `m115` 加解密 + 按播放器 UA 分桶缓存防 403）、`/dl2/139/`（移动 139）、`/dl2/123/`（123 云盘 `signPath`+`params` 解包）、`/dl2/aliyun/`（阿里云盘）；支持在「302 代理 → 302 设置与加速」中按网盘一键勾选将 `.strm` 切至自研 `/dl2/`（默认保持仅天翼开启零回归）并实时查看命中/耗时与预热适配器（注：夸克因 CDN 绑定登录 Cookie 仍走内置 Go `/app/dl302` 的 `/dl/quark/` 代理与 CAS）。
  - **线上排查修复**：修复 `strm_layout=flat` 多账号同名冲突时在根目录生成 `<账号名>/`（如 `夸克/`）幽灵重复目录的问题（改为高优先级保留唯一 `.strm` 并自动清掉旧幽灵文件）；`POST /api/library-admin/migrate` 预检 `allowed=false` 且 `dst_exists=true` 时补充清晰中文 `reason` 说明。
- **v2.29.0 内置 AI 智能体助手版（新增 1 个单一双库迁移 `20260911_ai_agent`，OpenAPI 346 路由，零新依赖）**：
  - **新增表**：`agent_sessions`、`agent_messages`、`agent_action_approvals`（SQLite / MySQL 8.0 幂等迁移，容器启动自动升级）。
  - **大模型 API 接入（复用 + 独立覆写）**：`GET/PUT /api/ai-agent/settings` 与 `POST /api/ai-agent/settings/test`，默认复用「设置 → AI 识别配置」（支持单覆写模型名），也可独立配置 OpenAI 兼容网关（内置 8 套常见厂商预设，Fernet 透明加密存 Key）。
  - **24 项全站业务工具 + 三档安全分级审批**：覆盖媒体库刮削 NFO、库内重命名/重整、监控整理、综艺重编号、STRM 同步巡检、Emby 刷库、跨盘搬运、追剧任务、资源搜索、工作流、订阅求片、网盘浏览、日志排障、系统自检与安全删除；只读/预演自动执行、常规写入可配自动或确认、删除类高危操作强制弹出审批卡片须人工点击「批准执行」（含审计留痕）。
  - **前端双入口**：新增独立页面 `/agent`（`AgentPage.vue`）+ 顶栏一键唤起全局悬浮抽屉（`AgentFloatingDrawer.vue`），支持多会话、快捷指令、可折叠工具调用日志与审批确认卡片。

- **v2.28.4 天翼 >1GB 大文件 `/dl2/189` 302 播放回退 + 跨盘搬运递归刷缓存与 `.strm` 切换修复版（零迁移 / 零新依赖，Head `20260910_task_variety_mode`，OpenAPI 338 路由）**：
  - **天翼 >1 GB 大文件真 302 播放修复**：`cloud189_adapter.py::get_download_url_by_fid()` 在 `/api/open/file/getFileDownloadUrl.action` 遇到 HTTP 400 `FileTooLarge` 或失败时自动回退 `/api/open/file/getFileInfo.action` 获取大文件 `fileDownloadUrl`，打通电影与 1 GB+ 剧集 `/dl2/189/` 307→206 播放。
  - **跨盘搬运后置钩子完善**：`library_migrate.py::_run_hooks()` 改为 `savepath=dst_path, recursive_savepath=True` 递归刷新目标作品全子树缓存；`_rewrite_dl2_prefix()` 同步支持将未删源保留的 `/dl/<src_drive>/` 切换为 `/dl2/189/`。

- **v2.28.3 P0 天翼自研上传协议对齐 OpenList + 同步 v2.28.2 修复 + 短信校验 400 版（零迁移 / 零新依赖，Head `20260910_task_variety_mode`，OpenAPI 338 路由）**：
  - **新增环境变量**：`STRM_CLOUD189_VIA_DL2`（默认 `true`，天翼 `.strm` 默认写自研旁路 `/dl2/189`，设 `0`/`false` 可回退 `/dl/189`）。
  - **P0 修复（F-152 天翼上传 `decrypt encryptionText failed` / `analysis params failed`）**：`app/services/cloud189_upload.py` 全面对齐 OpenList `drivers/189` 真实协议——`EncryptionText` 改为标准 Base64（原误用大写 hex）、`params` 密文与 `Signature` 改为小写 hex（随机密钥 `l` 长度 16..31，AES 用 `l[:16]`，HMAC/RSA 用完整 `l`）、`partInfo` 不再二次 URL 转义、`requestHeader` 先 `unquote()` 再解析、`commitMultiUploadFile` 的 `fileMd5`/`sliceMd5` 输出小写 hex、补齐 `_request_with_retry` 参数顺序及 403 公钥过期自动刷新重试。
  - **同步 v2.28.2 线上修复**：`dl302_strm.py` 新增 `_drive_route_for()` 支持 `STRM_CLOUD189_VIA_DL2`；`library_delete.py` 修复 R2-161 单集删除按 `stem.`/`stem-` 清理 `-poster.jpg`/`-thumb.jpg`/`-mediainfo.json` 及 `.strm` 计数。
  - **P2 修复（§6.3 短信二次校验）**：`drive_accounts.py` 短信发送/提交捕获异常并返回 `400 DRIVE_ACCOUNT_AUTH_SMS_FAILED`（不再 500），错码不销毁会话支持重输；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.28.3`（定向回归 44 + 32 全过，三道静态门禁全绿，前端 `pnpm build` 零错误通过）。

- **v2.28.0 F-152 自研天翼搬运 + 失败 CAS 任务清理 + 订阅请求设置页版（零迁移 / 零新依赖，Head `20260910_task_variety_mode`，OpenAPI 338 路由）**：
  - **新增环境变量**：`MIGRATE_DL_BASE_URL`（默认 `http://127.0.0.1:9000`，native 自研搬运读取 `/dl/<drive>/` 源流地址）、`MIGRATE_DEFAULT_BACKEND`（默认 `native`）、`DL302_DB_PATH`（可选覆盖 `dl302.db` 路径）。
  - **F-152 自研搬运（`transfer_backend=native`）**：新建 `app/services/cloud189_upload.py::upload_stream()` 实现天翼网页端 10 MiB 分片流式上传（`initMultiUpload → getMultiUploadUrls → PUT(重试) → commitMultiUploadFile`，含 AES-128-ECB + RSA-PKCS1v15 + HMAC-SHA1 参数加密）；`library_migrate` 默认 `transfer_backend="native"` 读 `/dl/<drive>/` 源流直传天翼并自动执行刷缓存/重建 `.strm`/切 `/dl2/189/`/刷 Emby/可选软删源全套钩子（兼容 `transfer_backend="dl302"`）。
  - **失败 CAS 任务可清理**：新增 `DELETE /api/dl302/cas/tasks/{task_id}` 与 `POST /api/dl302/cas/tasks/purge`（SQLite `dl302.db` / MySQL 双库支持，严格仅限终态，运行中返回 `400 DL302_CAS_TASK_NOT_TERMINAL`）；前端 `Dl302CasTaskDialog.vue` 新增「清理失败任务」批量按钮与单条终态删除按钮。
  - **订阅请求管理界面（subreq）**：新增 `GET/PUT /api/subreq/settings` 零迁移总开关；「设置 → 订阅请求」新增 `SubreqSection.vue`（总开关、web/telegram/webhook/emby 4 通道卡片含启用/自动审批/默认账号/脱敏密钥、手动新建求片及待审/已通过/已拒绝筛选审批删除）；同步修正 `CHANGELOG.md` 尾注验证基线；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.28.0`（全量 `pytest` 573 passed / 8 skipped / 0 failed，三道静态门禁通过，前端 `pnpm build` 零错误通过）。

- **v2.26.0 ~ v2.27.1（运维直改基线：作品/单集删除管线、Emby 反向对账与 Webhook、综艺集号策略 `20260910_task_variety_mode`、F-152 入库搬迁 API 与同步任务修复）**：
  - 已完整合入 `v2.28.0` 代码基线，详见同目录 `CHANGELOG.md`。

- **v2.25.0 多网盘可靠性加固 + 删除语义分级 + 天翼软删除隔离区版（交付 7 项，新增 1 个单一迁移 `20260909_soft_delete_items`，OpenAPI 327 路由，零新依赖）**：
  - **新增环境变量**：`SOFT_DELETE_KEEP_DAYS`（默认 `30`，控制天翼等永久删除网盘软删除隔离区 `/_回收/` 保留天数）。
  - **A 块（R2-146 / R2-147 / R2-150 / R2-148）**：123 网盘 `ls_dir` 跟随 `Next`/`next` 游标翻页（200 页死循环防护 + `max_items` 截断 + `metadata._total` 累计）；光鸭 `GuangyaClientLite` 接入基类 `_throttle_request()` 节流；天翼 `delete()` 动态轮询上限 `max(120, len(task_infos)*2)` + 超时前最终复核与含 `taskId` 报错；`BaseCloudDriveAdapter._request_with_retry()` 统一 3 次退避重试（`429/5xx`/超时，脱敏 warning 日志，零静默吞错）并接入 123/光鸭/天翼/百度/115/移动 6 个适配器。
  - **B 块（R2-151 / R2-149）**：适配器新增 `delete_semantics`（`recycle` / `permanent` / `unknown`）与 `supports_recycle` 能力位；永久删除统一返回 `stage="permanent_delete"` 与红框强警告+默认未勾选确认，严禁误导写「移入回收站」；不支持回收站的网盘返回 `supported=false` 及官方端引导，前端禁用回收站 Tab 并隐藏恢复按钮。
  - **C 块（R2-152 天翼软删除闭环）**：新增 `soft_delete_items` 表与迁移 `20260909_soft_delete_items`；天翼默认删除移入 `/_回收/<YYYY-MM-DD>[/<父目录末段>]/<原名>`（重名自动加 `__<fid[:8]>`）并落库（支持传 `permanent: true` 跳过隔离区）；回收站列表返回 `source="soft_delete"` 与剩余天数、支持一键反向移回原路径并标记 `restored_at`；到期自动彻底清理由每日保留清理任务（`run_daily_retention_cleanup`）执行并暴露手动接口 `POST /api/drive-accounts/trash/purge-expired`；夸克/UC/115 保持原生 `source="native"` 不变。
  - **延期说明**：`F-148`（夸克转码直链旁路）按需求单前置门禁需先在 NAS 生产容器执行 Step 0 实机探测验证可播 `.m3u8`，本机无 Docker 且不连外部现网，故明确延后至 `v2.26.0`；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.25.0`（全量 `pytest` 501 passed / 8 skipped / 0 failed，三道静态门禁通过，前端 `pnpm build` 零错误通过）。

- **v2.24.0 R2-144 启动扫描抢锁降级 + R2-145 监控源账号不存在/停用区分版（纯后端 2 项，零迁移 / 零新表 / 零新依赖 / 零前端改动，Head `20260908_identify_cache`，OpenAPI 326 路由）**：
  - **新增环境变量**：`WORKFLOW_LSDIR_WAIT_MAX_SECONDS`（可选，覆盖工作流「刷新 lsdir 缓存」步骤的扫描锁等待上限，秒；未设则动态 180~600s / 默认 600s）。
  - **R2-144（P2 · 工作流与启动恢复扫描抢锁修复）**：`workflows/modules.py:_run_refresh_cache` 等待上限对齐 `600s` 并按 `pending_dirs` 动态计算，`workflows/engine.py` 同步将 `refresh_cache` 默认步骤超时升至 `660s`；`drive_account_lsdir_scan.py` 新增 `DriveAccountLsdirScanBusyError` 输出带 `pending_dirs` 与已等待秒数的中文上下文；锁超时后步骤降级为 `status="partial"`（`缓存刷新跳过（扫描进行中：account=X pending_dirs=N），STRM 使用现有缓存`），不再触发 `on_failure=stop`，后续 STRM 步骤照常执行且整轮工作流保持 `success`。
  - **R2-145（P3 · 监控源账号不存在/停用区分提示）**：`error_catalog.py` 注册 `MONITOR_ACCOUNT_NOT_FOUND`（`retryable=False`）；`monitor_organize/runner.py:get_source_adapter()` 先按名称查 `drive_accounts`，不存在返回 `400 MONITOR_ACCOUNT_NOT_FOUND`（「网盘账号不存在或已被删除」），已停用返回 `400 DRIVE_ACCOUNT_INACTIVE`（「网盘账号已停用」）；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.24.0`（全量 `pytest` 全绿、三道静态门禁全部通过）。

- **v2.23.0 R2-143 重启监控链修复 + F-145 识别测试缓存 + F-146 dl2 冷样本 + F-147 防错部署版（纯后端 4 项，零迁移 / 零新表 / 零新依赖 / 零前端改动，Head `20260908_identify_cache`，OpenAPI 326 路由）**：
  - **R2-143（P1 · 监控源重启哑火修复）**：`runner.get_source_adapter()` 在 `get_adapter_for_task()` 前先执行 `mgr.init_for_tasks([task_spec])` 主动登录初始化适配器，彻底消除重启后因适配器 `is_active=False` 导致的 scan/workflow 秒失败；若 init 失败存在具体错误（如 Cookie 失效）直接抛 `MonitorOrganizeError` 透出底层原因，仅在无登录报错时按 `allow_inactive=True` 兜底继续。
  - **F-145（P3 · `identify/test` 走缓存并落库）**：`identify_cache` 升级为内存（1024 条）+ DB 双层缓存，`POST /api/monitor-organize/identify/test` 统一走 `identify_with_cache()` 并在识别后执行 `db.commit()` 持久化缓存写入与命中计数，响应新增 `cache: {hit, source: "memory"|"db"|null}`。
  - **F-146（P3 · `/api/dl2/stats` 冷未命中样本）**：`_Dl2StatsCollector` 新增环形保留 20 条的 `cold_miss_samples: [{path, resolve_ms, hop_ms, at}]`，仅在新文件冷 miss 时追加，热命中不新增。
  - **F-147（P2 · 一键防错部署脚本）**：新增 `deploy/scripts/deploy.sh`（同步内置 `fork-full/scripts/deploy.sh`），串联构建指定版本、`grep APP_VERSION` 硬断言防旧包误部署、`compose up -d --force-recreate` 与 120s `/api/health` `build_tag` 轮询校验；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.23.0`（全量 `pytest` 全绿、三道静态门禁全部通过）。

- **v2.22.0 库内重整页 + AI 识别缓存与人工纠正 + 7 项修复 + 顶栏真自适应版（新增 1 个单一迁移 `20260908_identify_cache`，OpenAPI 326 路由）**：
  - **新增环境变量**：`IDENTIFY_CACHE_DAYS`（默认 `90`，`0` 关闭识别缓存）、`DRAMA_INITIAL_SEARCH_MIN_FILES`（默认 `10`）、`DRAMA_INITIAL_SEARCH_MIN_BYTES`（默认 `5368709120` 即 5 GiB）。
  - **A 块（F-062-UI 库内重整页）**：新增 `/tools/library-repair` 独立页（`LibraryRepairPage.vue` + `components/business/tools/LibraryRepairSection.vue`）并注册到导航「整理」分组（顶栏/侧边栏/移动端统一同步），支持 `GET /state` 互斥锁禁用、6 Tab 计数、安全全选禁选 `conflict`/`needs_confirm`、二次确认弹窗、历史批次详情与一键回滚及 390px 表格横滑；后端 `library_repair/service.py` 放宽返回截断至 `max(200, max_items)` 并新增 `item_total`。
  - **B 块（F-046 识别缓存 + 人工纠正）**：新增 `identify_cache` 表与可逆迁移 `20260908_identify_cache`（仅缓存 `stage=="tmdb"` 且有 `tmdb_id` 的结果，保留 `details` 保证命中前后 `target_dir` 一致，不缓存 AI/规则兜底）；新增 `GET /api/monitor-organize/identify/cache/stats`、`POST /api/monitor-organize/identify/cache/purge`（幂等）与 `POST /api/monitor-organize/items/{item_id}/identify-override`（写 `identify_stage="manual"`、重算目标路径、清 `needs_confirm` 并落 `operation_logs`）；扩展 `Sheet.vue` 支持 `side="right"` + 480px，新增 `IdentifyOverrideDrawer.vue` 支持 `needs_confirm` 行一键「纠正」与 TMDB 重新检索选候选。
  - **C 块（7 项小缺陷批）**：`R2-142` 修复 `_HOP_SESSION.get` 移除 `stream=True` 真正复用 keep-alive 连接池；`R2-119` 返回 `tmdb_unmatched` 并统一前端「TMDB 未命中」；`R2-120` 适配器失败拼接 `last_init_error`；`R2-121` 零链接首次搜源低于绝对质量下限转 `needs_manual`；`R2-123` 首页 24h 异常下钻 `/logs?status=failed&hours=24` 并剔除 probe/4xx 预期失败；`R2-124` 任务卡 8 图标按钮补齐 `aria-label`/`title` 与移动端 10px 中文短标签；`R2-137` 复核 `SYNC_BROWSE_REQUIRES_SHARE` 提示准确指向 `/api/drive-accounts/{id}/files`。
  - **D 块（F-144 顶栏三档真自适应）**：`.cinema-topbar` 启用 `@container topbar` 三档容器查询（`>1023px` full / `<=1023px` compact / `<=819px` icons 仅图标 + `title`，附 `@supports not` 降级），导航下拉边缘对齐，用户名 `min-[1120px]:inline`；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.22.0`（全量 `pytest` 全绿、三道静态门禁全绿、前端 `pnpm build` 零报错零告警）。

- **v2.21.0 R2-141 错误码门禁 + R2-136 旁路 302 首播慢深度优化版（纯后端 2 项，零迁移 / 零新表 / 零新依赖 / 零前端改动，Head `20260907_push_subscriptions`，OpenAPI 323 路由）**：
  - **R2-141（错误码补齐 + 门禁）**：在 `error_catalog.py` 补齐 `MEDIA_TARGET_NOT_FOUND` 与 `MEDIA_TARGET_KIND_INVALID` 消除 `unknown_error_code` 告警；新增 `backend/scripts/check_error_catalog.py`（AST 扫描全仓业务错误码，实测 `ERROR_CATALOG_OK used=265, catalog=278, missing=0`）并接入 `scripts/run_tests.sh` 与 `tests/test_error_catalog.py`。
  - **R2-136（旁路 302 首播优化）**：`_resolve_189_final_cdn_url()` 切换至模块级 `_HOP_SESSION` 连接池（`pool_connections=8, pool_maxsize=16`，`finally: resp.close()` 回池），消除每次裸连接 ~150ms TCP+TLS 握手开销；最终 CDN 直链缓存升级为 **TTL 1800s + maxsize 4096**（key=`(account_id, clean_path, size)`，403/412 自动驱逐重解析）；引入 `_SingleFlight` 同文件并发去重（5 路并发仅 1 次上游解析）；`.strm` 生成/同步完成后自动异步限速预热 `/dl2/` 缓存（并发 2、间隔 200ms，支持 `DL2_PREWARM_ENABLED` / `DL2_PREWARM_LIMIT`）；响应头新增 `X-DL2-Resolve-Ms`、`X-DL2-Hop-Ms`、`X-DL2-Cache: hit|miss|prewarm`，`/api/dl2/stats` 新增 `by_stage` 与 `warm_hit_ratio`；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.21.0`（全量 `pytest` 全绿，三道静态门禁全部通过）。

- **v2.20.0 夸克可靠性 Q1~Q6 + S1 冷启动优化 + API/重整/统计修复 + 前端交互版（12 项代码改动，零迁移 / 零新表 / 零新依赖，Head `20260907_push_subscriptions`，OpenAPI 323 路由）**：
  - **阶段 A（Q1 / Q2 / Q4 / Q6）**：`QuarkAdapter._send_request()` 引入 3 次指数退避重试（覆盖网络超时、`429/5xx` 与 `410013` 风控码；确定性错误 `410031`/`31001` 不重试；耗尽后原样抛真实异常，彻底移除伪造 `request error`）；支持 TV 凭据 401 自动 `refresh_token` 续期重放一次；新增 `QUARK_HTTP_TIMEOUT`（默认 `15`）与 `QUARK_HTTP_TIMEOUT_LS`（默认 `30`，供 `ls_dir`/`query_task`）并在日志打印 `timeout=<值>`；落地 6 个高频夸克业务码中文映射与 `quark_code=<code>` 兜底。
  - **阶段 B（Q3 / Q5）**：`plan-transfer` 预演增加剩余空间 5% 余量前置校验（超限时返 `ok: false, reason: "insufficient_space"`），执行阶段命中 `31001`/配额错误立即停止重试、保留已转存文件并将任务置 `partial`（`reason="quota_exhausted"` + `missing_episodes`）；`ls_dir`/`get_detail` 解析 `risk_file_name` 输出 `risk_file_count`，命中时追加 reason 并写入 `module=monitor_organize, status=partial` 操作日志。
  - **阶段 C（R2-139 / R2-131 / R2-137 / R2-138）**：`POST /api/credentials/cleanup-legacy` 真正支持 `dry_run: true` 只读预检不改库；`library-repair/apply` `dry_run` 单列 `planned` / `unchanged` / `skipped`；`POST /api/sync-tasks/netdisk/browse` 无 `shareurl` 时返 `400 SYNC_BROWSE_REQUIRES_SHARE`（前端同步路径选择器同步切换至 `GET /api/drive-accounts/{id}/files`）；`/api/dl2/stats` 延迟样本改为 200 条成功请求环形浮点统计，0 样本返 `null`、单样本取自身。
  - **阶段 D（R2-136 & Q7 文档）**：S1 `/dl2/189/` 新增二跳最终 CDN `Location` 预解析、按 `account_id` 缓存适配器实例（`TTLCache(8, 300s)`，401/init 失败驱逐）、默认 `DL2_CACHE_TTL` 升至 `300` 并新增 `GET /api/dl2/health` 预热探针；明确 Q7 架构边界（夸克直链绑定会话不可纯 302，保留走 `/dl/quark/` 代理）。
  - **阶段 E（F-140 / F-141）**：`OperationLogsPage.vue` 日志明细升级为右侧滑出抽屉（遮罩/ESC 关闭、上下条切换、一键复制 JSON）；`DocsPage.vue` 左列目录增加视口限高独立滚动；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.20.0`（定向回归 74/74 通过，F823 通过，swallow 基线收紧至 `352`，`new=0`）。

- **v2.19.1 实测 4 条补丁 + 需求-032 S1 修订二收口版（R2-133 / R2-134 / R2-129 / R2-135，零迁移 / 零新表 / 零新依赖，Head `20260907_push_subscriptions`，OpenAPI 322 路由）**：
  - **R2-133（S1 天翼 189 恒 502 修复）**：修复 `cloud189_adapter.py` 中 `int(listed.get("code", 1) or 1) != 0` 在 `code=0` 时恒抛 `"success"` 与 `errorCode="0"` 被当真值的两处缺陷；抽出 `get_download_url_by_fid()`，`_resolve_189_link()` 优先只读复用 `lsdir` 缓存 `fid` 快速换链并完整遍历全部候选路径后再定 404/502，异常 `detail` 透出 `type(exc).__name__`（仍剥离 URL）。
  - **R2-134（需求-032 修订二：S1 仅保留真 302 驱动）**：`DL2_SUPPORTED` 收紧为 `{"189": "cloud189"}`；夸克直接返回 **501 `DL2_DRIVE_NOT_REDIRECTABLE`** 并附 `/dl/quark/` 指引（与未实现驱动 `501 DL2_DRIVE_UNSUPPORTED` 区分）；`/api/dl2/stats` 新增 `supported_drives` 与 `non_redirectable`；`audit/04-dl2-ab.py` 支持 `--drives 189` 并将 `quark` 标为 `SKIP(not_redirectable)`。
  - **R2-129（改 `savepath` 后重跑彻底修复）**：`services/tasks.py:update_task()` 在 `savepath` 变更时真正清空 `Task.transferred_history_json` 列；`library_episode_dedup.py` 查 `lsdir` 缓存时自动排除 `/转存目录` 等暂存目录；`drama_executor.py` 执行前全清 `adapter.savepath_fid`，`tree.size() <= 1` 且 `plan` 非空时文案改为「落点目录不可写/未创建」。
  - **R2-135（历史 `backup_schedule.include_secrets=true` 自动收敛）**：新增无 schema 迁移 `migrate_legacy_backup_schedule_secrets()`（在启动生命周期与 `GET /api/backup/schedule` 自动执行），将历史默认遗留的 `include_secrets: true` 收敛为 `false` 并输出 warning；用户手工显式 `PUT true` 则保留并持续打 warning；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.19.1`（定向回归 64/64 通过，F823 通过，swallow 基线 `353`，`new=0`）。

- **v2.19.0 25 条全阶段闭环发版（A~G 七阶段，零迁移 / 零新表 / 零新依赖，Head `20260907_push_subscriptions`，OpenAPI 322 路由）**：
  - **阶段 A（R2-106 / R2-125 / R2-108）**：全角括号分片判重补齐并修复 `MonitorFileRecord` 查表列名；新增电影三级退化判重（`.nfo` tmdbid → 标题+年份 → 大小 ±1%，预演与执行共用）；转存过滤升级为视频+字幕扩展名白名单。
  - **阶段 B（R2-128）**：`BaseCloudDriveAdapter.move_files` 改抛 `NotImplementedError` 并新增 `supports_move` 能力位；实装 `Cloud189Adapter.move_files()`（`MOVE` 批处理 + `moveFile.action` 兜底）；`applier.py` 先拦截为 `unsupported` 且创建整理任务时直接拒绝不支持移动的驱动（400 `DRIVE_MOVE_UNSUPPORTED`）。
  - **阶段 C（R2-130 / F-110）**：`lsdir` 扫描升级为全子树差集回收并新增 `POST /api/drive-accounts/lsdir-cache/refresh`；`strm sync --prune` 刷新后立即 `db.expire_all()` 并合并磁盘 `.strm` 彻底清除死链；支持每账号多同步根目录（零迁移，禁父子重叠、默认 `include_staging=False` 排除 `/转存目录`、变更根目录全量清空重建缓存，前端改为多行输入）。
  - **阶段 D（R2-126 / R2-129）**：`SharePreviewIn` 与预览弹窗新增 `passcode`/`pwd`；`PATCH savepath` 自动清旧 `transferred_history` 与目录快照，执行前清 `savepath_fid` 缓存实时解析。
  - **阶段 E（13 条口径/默认值/文案）**：修复 `static.f823` 与 `static.swallow` 文案互串、通知模板未知变量告警（F-093）、plan `tmdb_unmatched` 口径、适配器 `last_init_error` 透传、零链接首次搜源质量下限与全集优先排序、全仓 0 个未登记错误码、首页「24h 异常」直达下钻、任务卡 8 按钮中文标签、天翼失效分享文案、`library-repair` `dry_run` 单列 `planned`，以及分享失效/子目录全失败快速熔断必落执行记录。
  - **阶段 F（需求-032 S1 旁路 302）**：新增纯 Python 旁路通道 `GET|HEAD /dl2/{drive}/{path}`（S1 仅支持 `quark`/`189` 返回 307 + 进程内 60s `TTLCache`，其余 501，`DL2_ENABLED=0` 立即 503）+ `GET /api/dl2/stats` + `audit/04-dl2-ab.py` + Nginx 独立 `location ^~ /dl2/`；现有 `/dl/` 与 `.strm` 生成链路一字未改。
  - **阶段 G（凭据硬化 22/23/24）**：新增 `docker-entrypoint.sh`（`umask 077` + `data/` `700` + `*.db`/`secrets.json`/`backups/*.zip` `600`）；备份默认 `include_secrets=False` 且对快照副本执行敏感字段脱敏与 `VACUUM`；新增 `POST /api/credentials/cleanup-legacy` 清理历史明文密码与掩码残渣并落 oplog；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.19.0`（461 passed / 8 skipped / 0 failed，F823 通过，swallow 基线收紧至 `353`，`new=0`）。

- **v2.18.1 T5 一键自检四处缺陷 + 时区语义补丁版（R2-113 ~ R2-117，零迁移 / 零新表，Head `20260907_push_subscriptions`，OpenAPI 319 路由）**：
  - **依赖变动**：将 `httpx==0.28.1` 从 `requirements-dev.txt` 提升至生产 `requirements.txt`（镜像增量约 1.5 MB），保证运行容器内 `api.openapi_get_smoke` 可完整跑通。
  - **R2-113（自检三方对账崩在 5/9）**：保持 `build_three_way_reconcile()` 原签名不变，自检走同步快速路径（`sample_limit=200`）且绝不触发实时网盘列举；`include_drive_scan=True` 仅合并最近缓存并输出 `drive_scan_source`（`cached` / `skipped_no_cache` / `not_requested`）；同步修正库健康与 DB 完整性检查实现。
  - **R2-114（全量 GET 冒烟可跑且 0 个 5xx）**：运行容器内置 `httpx`，`evidence` 暴露 `tested/skipped/server_errors`；顺带修复 `/api/auth/me` 冒烟虚拟用户缺 `email`、`/api/media/{media_type}/{tmdb_id}` 非法类型返回 500 改为 400、以及 `dl302_cas` gRPC `NOT_FOUND` 映射 404。
  - **R2-115（自检异常状态与报告自洽）**：异常中断补入 `runner.error`（`fail`）并重算 `summary`（`fail >= 1`），`stage` 设为 `aborted`，Markdown 报告明确标注「**自检未完成**」，杜绝「失败但 0 个 fail / 全部健康」矛盾。
  - **R2-116 / R2-117**：`POST /api/push/test` 在 0 订阅时返回 HTTP 200 + `ok: false` + 中文引导文案；`GET/PUT /api/backup/schedule` 显式返回 `"timezone": "Asia/Shanghai"`；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.18.1`（452 passed / 8 skipped / 0 failed，F823 通过，swallow 基线 `current=355 <= 358, new=0`）。

- **v2.18.0 第二次全功能与运维配套发版（T5~T12 + T16/T17 + R2-112 + T19~T21，新增单一迁移 `20260907_push_subscriptions`，OpenAPI 319 路由）**：
  - **新增依赖与环境变量**：后端生产依赖新增 `pywebpush==2.0.3`（T9）；前端开发依赖新增 `openapi-typescript@7.6.1`（T12）；测试依赖独立至 `backend/requirements-dev.txt`（仅 `--target test` 安装）；新增可选环境变量 `BACKUP_SCHEDULE_ENABLED` / `BACKUP_CRON_HOUR` / `BACKUP_CRON_MINUTE` / `BACKUP_KEEP` / `BACKUP_INCLUDE_SECRETS` / `OPERATION_LOGS_RETENTION_DAYS` / `MONITOR_FILE_RECORDS_RETENTION_DAYS` / `PLAYBACK_RECORDS_RETENTION_DAYS`。
  - **T12 / T11 / T10（前端工具链与内置模板）**：新增 `export_openapi.py` + `scripts/gen-types.mjs` 离线生成 `api.gen.ts`；新增 `useLongJob()` + `LongJobProgressBar` 展示阶段/百分比/耗时/ETA 及超 30s 可切走提示；内置 5 个只读官方模板（`GET /api/templates?builtin=true`，支持按 `uid` 实例化，DELETE 返回 400）。
  - **T5 / T6 / T7 / T8（观察与体检）**：新增一键全量只读自检 `/api/selfcheck/{run,jobs,report/*.md}`（4 组体检 + 180s 硬超时 + Markdown 报告）；新增调度日历 `/api/system/scheduler-calendar` 与 `SchedulerPage.vue`（24h 热力条 + 同分钟 ≥3 冲突告警 + 内置任务错峰）；新增播放质量回流看板 `/api/playback/quality-{summary,top}` 与「去换链」直通车；新增凭据健康与安全轮换 `/api/credentials/{health,rotate/{key}}`（严禁轮换 `credential_encryption_key`，轮换前强制 `include_secrets` 备份）。
  - **T9（PWA Web Push）**：新增 `push_subscriptions` 表、`/api/push/*` 路由、`sender.py` `webpush` 渠道（410/404 自动禁用、遵循静默与聚合）、`sw.js` `push`/`notificationclick` 事件与「设置 → 通知配置」浏览器推送开关。
  - **T16 / T17 / R2-112 / T19~T21**：单次搜源 fetch 12s 硬超时且不中断整轮、候选预览逐条递增 emit；Dockerfile 增加 `--target test` 阶段且 `run_tests.sh` 干净目录一键通过；修复电影 `Released` 完结判定（`Post Production` 仍未完结，电影显示「已入库」与「单片 · N 个文件」）；补齐首页未配置通知横幅、首次保存自动启用 4 个关键事件、测试通知脱敏留痕、每日 `04:50` 自动备份与仅清 `auto` 历史备份，以及 `playback_records` 90 天保留清理与 `/api/system/retention`；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.18.0`。

- **v2.17.0 第一次加固发版（T1~T4 + T13~T15，零 DDL / 零迁移 / 零新依赖，Head `20260906_item_templates`，OpenAPI 303 路由）**：
  - **T1（测试进仓）**：构建包正式包含 `backend/tests/`、`backend/pytest.ini` 与 `scripts/run_tests.sh`；新增识别 40 例、判重 36 例、RBAC 12 例、参数健壮性 10 例、写门 3 例及 T3/T4/Stage ③ 专项回归测试。
  - **T2（统一写门 `write_gate`）**：新增 `services/write_gate.py` 与 `DBBusyError`（503 + `Retry-After`），支持 `WRITE_GATE_STRICT_IO=1` 检测事务内 HTTP I/O；首批迁移 `workflows/engine.py`、`dl302_strm.py`、`library_repair/service.py`、`drive_account_lsdir_scan.py`。
  - **T3（可中断预算 + 结构化 progress）**：新增 `core/deadline.py` 中断阻塞 fetch，`preview_current` 上限 8s、默认端到端预算 22s（≤25s 返回，超时记 `partial` 含「检索超预算」）；`/api/operation-logs/running` 返回结构化 `progress` 对象并保留 `progress_text`，前端 `OperationLogsPage` 渲染进度条。
  - **T4（R2-111 换链质量守门 + 回滚）**：`_resolve_current_progress()` 复用 `extract_episode_signature()` 识别「沉浸版第N期」等前缀；多维质量守门拦截文件数/容量缩水（`skip_downgrade`，`allow_downgrade` 默认 `false`）；换链写入结构化 `diff` 并新增 `POST /api/tasks/{id}/shareurl/rollback` 一键回滚。
  - **T13 / T14 / T15（收口）**：新增 `@long_task` 装饰器托管 6 条 S5 路由；新增覆盖 100% 既有错误码的 `core/error_catalog.py` + `GET /api/errors/catalog` 与前端「复制诊断」错误提示；完成前端 39 处 `new Date(` 审计并替换全部 11 处服务端时间解析为 `parseServerDate()`，新增后端裸 `str(datetime)` AST 门禁；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.17.0`。

- **v2.16.0 A1~A3 + B1 PWA + B2 多账号负载均衡/Failover + C1/C2 门禁版（零 DDL / 零迁移 / 零新依赖，Head `20260906_item_templates`，OpenAPI 301 路由）**：
  - **A1~A3（F-093 / R2-81 / R2-84）**：通知模板渲染遇未知变量回退调用方默认标题/正文（不露出 `{xxx}`）；自动搜源实时回传真实采集数与 `task_heartbeat` 结构化 `done/total`；候选预览升级 `ThreadPoolExecutor(max_workers=6)` + 5s 单候选超时 + 45s 总预算（支持任务 `extra.search_budget_s` 覆盖）+ TTL 缓存。
  - **B1（F-052，纯前端 PWA）**：新增 `manifest.webmanifest`、`sw.js`（<80 行，严禁缓存 `/api/**`，5s 超时回退缓存）、`offline.html`、`controllerchange` 更新轻提示条与 Nginx MIME/`no-cache` 头。
  - **B2（F-044，多账号负载均衡与故障切换）**：新增 `services/account_selector.py`，同类型多号按 `(priority, inflight, -free_ratio)` 均衡分摊；401/403/429/空间不足触发 5 分钟（连错 3 次 30 分钟）自动冷却并切换备用号重试一次；指定号失效自动回落并记 `operation_logs(module="account_select", action="fallback")`；`overview` 与前端账号卡展示「冷却中（至 HH:MM）」与实时并发；单账号零影响。
  - **C1/C2（BUG-008 / BUG-019）**：新增 `scripts/swallow_baseline.json` 静默 `except` 增量门禁并接入 `check_static_f823.py`；全仓动态/用户正则统一走 `safe_compile_regex(..., max_length=2048)` 防 ReDoS；注：**B3（F-046 AI 增强）** 与 **B4（F-056 123/139/光雅扫码）** 延后至 `v2.16.1`；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.16.0`。

- **v2.15.4 F-088 新做 + F-045 / F-042 / F-071 补洞版（零 DDL / 零迁移，Head `20260906_item_templates`，OpenAPI 301 路由）**：
  - **新增环境变量**：`MONITOR_MAX_WALK_DIRS`（默认 `2000`，控制本地/网盘监控源单次递归扫描最大目录数）、`NOTIFY_DEDUP_TTL_S`（默认 `120`，控制通知内容去重窗口秒数）。
  - **F-088（监控源目录上限可配置 + 截断可见）**：`scanner.py` 改为读取 `MONITOR_MAX_WALK_DIRS`，扫描接口回显 `truncated` 与 `max_walk_dirs`，前端 local 源表单增加目录建议提示与截断黄色警示。
  - **F-045（追剧进度真实库数据源 + 缺集与版本计数）**：`GET /api/tasks/progress-summary` 改为从 `drive_account_lsdir_cache` 按 `extract_episode_signature()` 精确统计正片集号、`variant_counts` 与 `missing_episodes`，区分电影/剧集（电影与总集数未知时 `progress_percent=null`），前端同步拆分电影卡片并显示缺集与版本标签。
  - **F-042 + F-071（事件通知模板接线 + 静默期合并通知）**：`sender.py` 接入 `notification_templates` 事件渲染、未知变量安全回退与关闭事件 `skipped` 留痕，覆盖工作流失败/整理完成与失败/追剧完成与异常/库健康周报/三方对账异常；实装内存静默聚合队列（上限 50 条）与每 5 分钟出窗合并推送（「夜间合并通知（N 条）」），`POST /api/notifications/test` 支持按 `event_key` 测试单事件模板；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.15.4`。

- **v2.15.3 验收补丁 4 项全闭环版（零 DDL / 零迁移，Head `20260906_item_templates`，OpenAPI 301 路由）**：
  - **F-089（P1，三方对账网盘实时扫描修复 + 防假绿）**：`three_way_reconcile.py` 改为 `AdapterFactory.create_adapter(..., config=runtime_config, account_name=...)`；开启网盘实时扫描后若覆盖账号为 0 或存在跳过账号，显式返回 `ok: false` + `warnings` 并于前端展示告警条。
  - **F-090（P2，消除库健康无字幕全量假阳性）**：`library_health.py` 将缺少 mediainfo 的条目独立归入 `unknown_subtitle` 分桶，不污染 `no_subtitle`，摘要/周报通知（含补齐提示）/CSV/前端六卡同步对齐。
  - **F-091（P2，电影命名正则修正）**：`_MOVIE_NAMING_RE` 放宽为年份后可选附加段（`^.*\.(?:19|20)\d{2}(\..*)?\.(mkv|mp4)$`），合规 `片名.YYYY.mkv` 不再误报。
  - **F-092（P3，模板占位符告警与提示）**：`instantiate_template()` 对未知占位符返回 `warnings` 而不阻断，前端常驻展示可用变量提示；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.15.3`。

- **v2.15.2 运维提效三大核心功能版（新增单一迁移 `20260906_item_templates`，OpenAPI 301 路由）**：
  - **F-069（任务套装模板一键克隆 N 份）**：新增 `item_templates` 表与 `/api/templates*` 接口，支持从现有监控源/整理任务/追剧任务/工作流反推套装配置（剥离凭据），一键实例化 1~20 份（独立 `db.commit()`、`{template}/{idx}/{date}` 替换、默认停用、追剧 `force=True`、工作流 Cron 错峰去整点防撞车）；前端四处补齐「另存为模板」与「监控整理 → 任务模板」批量实例化页签。
  - **F-070（三方对账含网盘实时扫描 + CSV/JSON 导出）**：`GET /api/dl302/reconcile/three-way` 默认保持同步向后兼容，`include_drive_scan=true` 走后台线程（202 返回 `job_id` + `module=reconcile` 心跳）在事务外只读比对 `drive_missing` / `drive_extra` / `size_mismatch`（绝不自动删）；新增 `/api/dl302/reconcile/export`（UTF-8 BOM CSV）与前端 5 卡 + 50 条分页差异表。
  - **F-072（媒体库健康周报）**：新增只读服务 `library_health`（重复 / 低码率含 mediainfo 与粗判 / 无字幕 / 无封面 / 命名不规范）与 `/api/library-health/{latest,scan,jobs,export}`，每周一 08:07（Asia/Shanghai）自动扫描并推送「媒体库健康周报 Wxx」（无渠道不影响成功），前端「媒体库目标 → 库健康周报」提供五卡汇总、样本明细、立即扫描与 8 周趋势；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.15.2`。

- **v2.15.1 验收补丁 4 项全闭环版（新增单一迁移 `20260905_audit_actor_orphan`，OpenAPI 292 路由）**：
  - **R2-108（P1，归档/杂文件过滤 + 归档集号解析 + 0 新增不建空目录）**：新增公共 `is_transfer_junk()` 过滤 `.zip`/`.rar`/`.7z`/`.tar.gz`/`.part`/`.tmp`/`.td`/`.aria2`/`.torrent`/`.md`/`.txt`/`.url` 等非媒体文件；`extract_episode_signature()` 同步支持归档后缀解析；转存与子目录递归改为「真有文件才按需建目录」，杜绝镜像目录压缩包重复拉取。
  - **R2-109（P2，F-087 转存预演 500 修复）**：`task_transfer_plan.py` 改用 `DatabaseAccountManager.get_adapter_for_task()`（事务外初始化账号），同步接入 `is_transfer_junk()` 过滤。
  - **R2-107（P2，全表外键孤儿归零）**：新增迁移 `20260905_audit_actor_orphan`，清理 `audit_logs.actor_user_id`（置空不删行）及全部 74 张表残余外键孤儿，确保 `PRAGMA foreign_key_check` 严格为空。
  - **R2-110（P3，还原文案对齐 8 类配置）**：`backup_restore.py` 由 `_DECLARATIVE_CONFIG_SECTIONS` 自动拼装 `available_modes[].scope` 与提示文案，与 `config_diff` 8 类键完全一致；`deploy/build-image.sh` 默认 `IMAGE_TAG` 更新为 `v2.15.1`。

- **v2.15.0 交接单 14 项源码修复全闭环版（新增单一迁移 `20260904_fk_orphan_cleanup`，OpenAPI 292 路由）**：
  - **R2-106（P1，括号分片判重防重复转存）**：`library_episode_dedup._PART_RE` 扩展识别全角/半角括号分片 `（上）（下）`/`(上)(下)`/`[上]`/`【上】`，杜绝已入库综艺按期重复转存。
  - **R2-95 + R2-93（SQLite 外键开启 + 全后端 UTC 统一）**：新增迁移 `20260904_fk_orphan_cleanup` 幂等清理 22 张子表历史孤儿行并在 `SQLiteDriver` 启用 `PRAGMA foreign_keys=ON`；全后端约 97 处 naive `datetime.now()` 统一切换至 UTC（JWT 保持时区感知 UTC），彻底对齐 `audit_logs` / `operation_logs` / `/api/health.time`。
  - **R2-94 + R2-96 + R2-97（搜源去噪 + 声明式配置 8 类完整还原）**：自动搜源剥离任务名括号备注与后缀并支持 `extra.search_keywords`；备份 `files` 列表补齐 `manifest.json`；声明式导入补齐 `monitor_organize_tasks`、`category_rules`、`media_targets`（保留 `***` 脱敏密钥）与 `notification_channels`。
  - **R2-98 ~ R2-101（识别引擎四大边界修复）**：日期型文件名不再拼 `S01E1126` 且非 SxxExx 集号上限 `<= 500`；`CD1` 保留电影类型；预告/花絮自动降权标待确认并为 `account`/`local` 监控源补齐默认排除词；无年份电影支持画质/来源词兜底判 `movie`。
  - **R2-102 + R2-104 + R2-105 + F-087 + F-085**：`library-repair/preview` 接入同目录并发互斥锁（`409 LIBRARY_REPAIR_BUSY`）；通知 `/channels` 补充 `test_id`、`/test` 兼容大写 code/别名且未知渠道返回 `400 CHANNEL_ID_UNKNOWN`，失败自动重试 1 次并人话化脱敏；新增只读转存预演 `POST /api/tasks/{id}/plan-transfer` 与前端任务卡预览弹窗；Compose 补充本地源 `/media:ro` 挂载提示。
  - **边界说明**：R2-103（302 上游偶发 502 自动重试）属于内置 Go 二进制 `/app/dl302` 职责范围，仓库不含 Go 源码故保持原行为；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.15.0`。

- **v2.14.0 交接单 14 项全闭环版（零 DDL / 零迁移，OpenAPI 291 路由）**：
  - **R2-91（全站时间早 8 小时根治）**：后端 `UTCJSONResponse` 全局为 naive UTC ISO 串补齐 `Z` 后缀，前端公共 `parseServerDate()` 统一按 UTC 解析再转本地，日志与各模块时间彻底对齐北京时间。
  - **R2-90（`.strm` 库 NFO 与封面补齐）**：NFO 后处理默认下载 `poster.jpg`/`fanart.jpg`（自动走 `tmdb` 出站代理、剧集上移至剧集根目录），新建整理任务默认 `["strm", "nfo"]`，新增 `POST /api/dl302/strm/backfill-nfo` 并在 STRM 重建后异步补齐缺失元数据与封面。
  - **R2-92（备份还原语义与真整库恢复）**：预检与恢复显式支持 `config_only`（仅 4 类配置）与 `full_database`（含 `PRAGMA integrity_check`、`pre-restore` 安全备份与 SQLite 原子覆盖，须 `confirm=true`）两种语义，前端同步提供模式对比与整库还原入口。
  - **R2-84 / R2-87 / R2-86 / R2-85 / DQ-01 / R2-88 / R2-89**：任务搜源改 `ThreadPoolExecutor` 并发预检并修正实时已采集条数进度；CloudSaver（`timeout=(3.05, 8.0)`）与 `fnv.py` 补全超时；回收站拦截路径穿越返回 400；`/backup/create` 与 `/tasks/{id}/auto-search` 强制 `confirm=true` 防空 body 误触；分享链接自动清洗 `#/list/share/...` 片段；`/api/metrics` 补 `TASK_READ` 鉴权；`/api/setup/admin` 远程初始化启用一次性令牌防局域网抢注。
  - **F-080 ~ F-083（移动端全表格、FAB/浮层、页签条与插件状态修复）**：全仓 30 张表统一接入 `.mp-table`/`.mp-table-lg` + `overflow-x-auto`；修复首页 FAB 压住底栏浮层、眉标断行与奇数子菜单留白；统一设置/日志页签条换行防裁切；插件运行态徽标中文化；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.14.0`。

- **v2.13.0 R2-79~R2-83 五项修复 + F-079 手机端导航去重 + 首页圆玻璃悬浮钮版（零 DDL / 零迁移，OpenAPI 290 路由）**：
  - **R2-79（TMDB 探针代理预算放宽）**：启用出站代理时自动将 TMDB 真实探活预算放宽至 10s（主用 `>= 6.5s`），避免代理环境下探针面板误报红。
  - **R2-80 + R2-81（立即搜源异步 202 + 分阶段心跳）**：`POST /api/tasks/{id}/auto-search` 改为后台线程执行并立即返回 202（防重入）；搜源全程按关键词/阶段更新心跳进度，且优先走 `deep=0` 快速缓存通道、无命中再补 `deep=1`。
  - **R2-82（回收站还原真伪核验）**：还原前后比对 `recycle_list` 差集，传入不存在 ID 或未生效时如实返回 `ok=false, restored_count=0`，杜绝假成功。
  - **R2-83（保存即校验 ReDoS）**：RSS 订阅与追剧任务保存入口均接入 `validate_safe_regex()`（返回 400 `REGEX_UNSAFE`），RSS 同步阶段编译异常纳入 `last_error` / 运行日志兜底。
  - **F-079 + 首页悬浮图标预设 A**：移除手机端冗余左侧抽屉与顶栏汉堡按钮（底栏成为手机端唯一主导航）；首页右下角「自定义首页」胶囊升级为 `44×44px` 正圆毛玻璃纯图标悬浮按钮；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.13.0`。

- **v2.12.0 R2-78 + BUG-019 + F-078 + F-073 + F-064 全功能迭代版（零 DDL / 零迁移，OpenAPI 290 路由）**：
  - **R2-78（HTTP 同步长任务可见）**：`strm_sync`、`rebuild_dl302_strm`、`reconcile/repair` 与 `library-repair` preview/apply 全面接入 `task_heartbeat`，在 `GET /api/operation-logs/running` 与运行日志页「运行中 N」实时可见阶段与进度。
  - **BUG-019（全仓正则 ReDoS 护栏）**：`safe_compile_regex()` / `safe_regex_search()` 全面覆盖 RSS 订阅规则、`MagicRename`、`guessit_fallback` 与 `drama_executor`，拒绝嵌套量词、重复反向引用、连续通配与超长正则。
  - **F-078（订阅按集/期判重 + 可审计网盘回收站）**：追剧转存前按「作品 + 季/集/期号」比对目标媒体库跳过已重命名入库的旧集（保留综艺多版本区分），支持 `only_after_episode`；新增网盘文件浏览、安全移入回收站（默认 `dry_run` + `confirm=true` + 上限 50 + 受保护目录拦截 + `operation_logs(module="drive_trash")`）与回收站还原接口及前端弹窗。
  - **F-073 + F-064（零链接建追剧任务 & 任务即订阅闭环）**：追剧任务允许留空 `shareurl` 直接创建并在后台异步全网盘搜源回填；支持非 115 全网盘自动追更、`when_outdated` 触发与 `POST /api/tasks/{id}/auto-search` 一键搜源；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.12.0`。

- **v2.11.0 写锁五件套根治 + R2-77 安全探活 + F-076/F-077 + 5 项体验修复版（零 DDL / 零迁移，OpenAPI 286 路由）**：
  - **写锁五件套（R2-74 / R2-69 / R2-70 / R2-76 / R2-71）**：统一 `with_db_retry()` 撞锁自动 rollback 重试，CAS 提交与 TMDB 缓存刷新全面拆离网络 I/O 出写事务；工作流步骤异常立即 rollback、独立短会话落终态 + `is_workflow_running(max_run_seconds=600)` 僵尸 run 自动回收；内置 Cron 全面错峰并叠加 20–30s jitter + 重任务进程内串行槽位；`/api/system/overview` 的 `queue.db.writer_holder` 暴露写锁持有者，503 日志补 `rid` 与持锁者，`app.access` 锁冲突统一记 `status=503`。
  - **R2-77（TMDB 脱敏与真实探活）**：TMDB 异常日志统一 `mask_secrets()` 脱敏 `api_key` 且自动遵循 `tmdb` 出站代理；`/api/health/probes` 升级为 3s 真实连通性探活（5 分钟按 Key 缓存，支持 `?refresh=true` 强制复测）。
  - **F-076 + R2-73（运行中任务可见 & 部分成功筛选）**：新增零写库 `GET /api/operation-logs/running` 聚合 5 个运行态来源；运行日志页新增「运行中 N」胶囊、5 秒轮询进行中视图、`partial` 状态筛选与汇总卡口径对齐。
  - **F-077（手机端顶栏适配）**：修复 `<640px` 品牌文字反向显示与溢出，支持 390/360/320px 零横向溢出与 `env(safe-area-inset-*)` 安全区。
  - **5 项细节修复（R2-72 / R2-75 / R2-43 / R2-42）**：`.strm` 删除与库内重整空目录联动清理 sidecar（`-mediainfo.json` / `.nfo` / `tvshow.nfo`）；`library-repair/preview` `scope` 兼容三种路径写法；后置 STRM 统计统一返回实际写入计数；缺 302 令牌账号 prewarm 失败 1 小时节流并在 `overview.accounts.token_missing_302` 暴露计数；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.11.0`。

- **v2.10.1 R2-67（P0）+ R2-68（P2）热点修复版（零 DDL / 零迁移）**：
  - **R2-67（P0）**：移除 `services/workflows/engine.py` 超时分支重复局部 `import operation_logs`，修复工作流正常执行完必抛 `UnboundLocalError` 导致 500 与 run 卡 `running` 的缺陷；新增全仓 AST 防回归脚本 `backend/scripts/check_static_f823.py`（已接入构建门禁与单测）。
  - **R2-68（P2）**：`GET /api/health/probes` 改为通过 `tmdb_settings.load_tmdb_config()` 解密读取 `has_api_key`，修复已配置 TMDB 却恒报「未配置 TMDB API Key」的问题；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.10.1`。

- **v2.10.0 R2-65（P1）+ R2-66（P1）+ F-074（P2）稳定性、自愈与日志已读版（新增单 head 迁移 `20260903_ui_ack_state`）**：
  - **R2-65（P1，写锁拆事务与 503 DB_BUSY）**：将 `lsdir` 扫描后的 STRM 自动重建拆出写事务并增加单实例互斥锁；`rebuild_dl302_strm` 落盘前及 `library_repair/preview` 每条识别后及时提交释放 SQLite 写锁；SQLite 默认 `busy_timeout` 降至 `8s`（支持 `SQLITE_BUSY_TIMEOUT_MS`），写锁冲突统一返回 **503 `DB_BUSY`**「系统正在整理/刷新，请稍后重试」，前端保存明确弹窗提示「未保存」。
  - **R2-66（P1，卡死可观测与步骤超时自愈）**：`/api/` 请求入口立即记录 `start` 日志、>5s 补打 `slow` 告警；工作流步骤支持 `timeout_seconds`（默认 120s）超时自动熔断并写 `operation_logs(action="timeout")` + 释放锁；`/api/system/overview` 暴露 `queue.active_tasks` 与 `queue.longest_unbeaten_task`；上线验证后可重新开启工作流 #1 定时执行。
  - **F-074（P2，异常日志服务端已读水位）**：新增 `ui_ack_state` 表、`POST /api/operation-logs/ack` 与 `GET /api/operation-logs/ack-state`；`/operation-logs/summary` 与 `/system/overview` 增加 `failed_new` / `acked_until_id`；首页提醒条与顶栏日志红点改为仅提醒未读新增失败，支持一键「标记已读」、`sessionStorage` 暂隐与进入 `/logs?status=failed&ack=1` 自动已读。

- **v2.9.2 R2-64（P0）+ R2-61（P1）+ R2-62（P2）安全与搜索修复版（零 DDL / 零迁移 / 零依赖变更）**：
  - **R2-64（P0）**：F-062 库内重整新增 `preview` + `apply` 双端重名冲突防护（同一目标被 ≥2 源文件占用一律降级 `conflict`/拦截不落盘，绝不覆盖丢文件）；默认排除综艺分类（`include_variety=false`，防多版本撞车），显式传 `include_variety=true` 时仅整理目录、保留原文件名。
  - **R2-61（P1）**：内置聚合（`net`）兼容裸 JSON 数组与常见包装列表、复用 `type`（如 `baidupan` → `baidu`）预过滤；`/api/resource-search/health` 正常报出 `ok:true` 与条数；搜索结果 `message` 透明展示 `已过滤 N 条（无对应网盘账号）`。
  - **R2-62（P2）**：搜索异常彻底收敛为人话短句（绝不泄露上游响应体、URL、`?pwd=` 或 JSON 片段），调试详情带 `rid` 写入 debug 日志，多源异常按源归并并控长；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.9.2`。

- **v2.9.1 R2-60 + R2-59 + R2-28 定点修复版（零 DDL / 零迁移 / 零依赖变更）**：
  - **R2-60（P1）**：修复 F-062 库内重整 `apply` / `rollback` 调用 `rebuild_dl302_strm()` 传入已废弃 `full`/`prune_orphans` 导致必抛 `TypeError` 的问题，改为 `trigger="library_repair"` / `trigger="library_repair_rollback"`，并在提交事务后先自动刷新目标账号 `root` 子树 `lsdir` 缓存再重建 `.strm`（同时在返回体补齐 `total_files`），重整/回滚后即刻巡检 `broken == 0`。
  - **R2-59（P3）**：`_search_candidates()` 拆分 `"skipped_invalid"` 与 `"unconfigured"` 语义，残渣标题（如 `5 1`）不再误报「TMDB 未配置」，改为 `标题无效（残留 \`5 1\`），已跳过 TMDB 检索`，真实清空 TMDB Key 时仍准确返回「TMDB 未配置」。
  - **R2-28 加固与构建脚本更新**：补齐画质/音轨/声道噪声词表并移除 `work_title_from_parent()` 含残渣回退分支；库内重整组级归一升级两遍聚类，消除扫描顺序依赖（`5 1` 排在 `夜曲 (2026)` 前时也能自动归并入同级唯一剧集组）；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.9.1`。

- **v2.9.0 R2-56~R2-58 全闭环 + 配置一键克隆 + 三方差集对账 + F-067 115 磁力离线完整闭环 + F-071 通知重试去重**：
  - **v2.8.0 实测缺陷闭环（R2-56 / R2-57 / R2-58）**：修复库内重整 `preview`/`apply` 误读 `plan_log.id` / `batch_log.id` 必 500（P0）；`/api/system/maintenance/cleanup` 同时兼容 Query 与 JSON Body 防误真删；天翼新增独立隔离会话 `POST /api/drive-accounts/{id}/auth/open-token/start` 与账号卡「获取 302 令牌」短信校验闭环（不破坏扫码 SSON）。
  - **配置一键克隆**：追剧任务、监控整理任务、工作流均支持一键克隆为「`- 副本`」（默认停用防误跑、工作流自动分配新 Webhook 密钥）。
  - **三方差集对账**：新增 `GET /api/dl302/reconcile/three-way` 与 `POST /api/dl302/reconcile/repair` 及「302/STRM 运维 → 三方差集对账」面板，一次对比网盘缓存 / 本地 STRM / Emby·Plex·飞牛刷新水位并支持一键补生成缺失 STRM、孤儿移入 `.trash/` 与全量刷新媒体库。
  - **F-067 115 磁力离线下载完整闭环 & F-071 通知重试去重**：`Cloud115Adapter` 对接 115 离线签名接口；新增 `/api/offline-tasks` 管理接口、每 5 分钟后台自动轮询进度、下载完成后自动唤醒匹配目录监控源整理入库，以及「追剧任务 → 磁力离线下载（115）」前端面板；通知发送新增失败渠道 3 次指数退避重试、120s 同事件去重与夜间免打扰静默窗口。

- **v2.8.0 全量实测修复（R2-40~R2-55）+ A+C 融合①自定义首页 + 5 大新功能（F-065/F-066/F-067/F-068/F-064c-2）**：
  - **全量缺陷与治理闭环（R2-40 ~ R2-55）**：修复库内重整 `_scan_remote_video_files` 漏传 `exts` 必败（P0）；彻底修复天翼云盘掩码 Cookie 阻塞密码登录、局部更新丢凭据、短信二次验证透传 `validate_code` 及扫码后隔离会话补换 token 防清空主会话；新增账号改名全仓事务级联更新与被引用账号删除 `409` 保护（`force=true` 安全停用关联项并清理目录缓存）；修复内置聚合搜索假绿与整理后 STRM 计数归零；新增任务 `(shareurl, task_type)` 防重复守卫、搜源 300s 缓存+源级熔断器、孤儿 `.strm` 安全移入 `.trash/` 每日对账、数据库体量观测与 90/180 天保留期定时清理、全仓 24 处缺失 `timeout` HTTP 请求清零。
  - **核心新功能**：网盘品牌渐变图标与居中两步卡片式添加弹窗（F-065）；多网盘账号 `priority`（1–999）优先级调度、跨网盘同内容资源聚合与跨网盘备用链接（F-066）；磁力离线下载阶段二适配器骨架与 `task_type=offline`（F-067）；15 秒缓存零探活聚合总览盘 `GET /api/system/overview`（F-068）；TMDB 发现页年份/语言/类型片（OR/AND）/最低评分多维筛选（F-064c-2）。
  - **A+C 融合① 自定义丝滑首页与运维闭环面板**：升级 `1520px` 流体画布、零占位条件式系统健康提醒条、紧致三卡 Hero + 实时 5 KPI 丝带、7 列正在热播、紧致 7 列横排苹果周历（支持 `+N 部更多` 原地展开与点击弹出任务速览/一键立即追更）、并排可拖拽分割线的转存动态与存储分布，以及右下角悬浮「自定义首页」面板（勾选显隐、120fps GPU 长按丝滑重排与 `S/M/L` 快捷拉伸）；同步补齐「孤儿 STRM 对账与 `.trash/` 回收」与「数据库体量观测与保留期清理」前端可视化面板。

- **v2.7.0 全量实测修复（R2-24~R2-39）+ 5 大新功能（F-057b/F-062/F-063/F-064/F-064a-c/F-064c-1）+ 苹果液态玻璃 44px 暖金轻奢视觉终稿**：
  - **全量缺陷闭环（R2-24 ~ R2-39）**：冗余区改名 `.dup-xxxx` 前置保留扩展名并记录真实 `dst_fid`、清理严防假成功；网盘浏览拦截禁用/离线账号与越界路径；识别支持带画质后缀季目录上爬与声道残渣过滤、双语拆分二次检索与组级标题/TMDB 归一；统一过滤非凭据路径键并自动 URL 编码非 ASCII Cookie 值、脱敏占位符 `****` 保留原密钥、异常人话化且不泄露内部路径；搜索源异常显式透传、内置聚合默认关闭并新增 `/api/resource-search/health` 状态条。
  - **核心新功能**：首屏「STRM 运维」四分栏与 3 步播放地址迁移向导（F-057b，含自动巡检与一键回滚）；库内重整预览/合并/回滚（F-062）；网盘账号脱敏诊断日志弹窗（F-063）；全网盘任务级自动搜源追更 + 三选一资源入口（F-064）；关键词 / RSS（仅片单发现，不支持 BT/PT 直下）/ TMDB 榜单三类扩展订阅（F-064a/b/c）及影视发现页 TMDB 热门/高分/即将上映榜单直览（F-064c-1）。
  - **苹果液态玻璃 44px 暖金轻奢视觉终稿**：`72px` 悬浮通透毛玻璃顶栏 + 44px 无边框胶囊导航（与 `1360px` 画布像素级对齐）+ 97% 高不透明度防透字下拉浮层 + 双栏真实海报 Hero 舞台 + Apple Bento 微图表大盘与 macOS 多段存储占比条（日间暖白丝缎 `#F5F3EE` / 夜间暗房香槟金 `#09090B` + `#E6BF73`）。

- **v2.6.0 P0 止血全闭环 + 6 大已拍板功能 + 3 项 P3 体验升级（R2-21/22/23 + F-055/057/058/059/060/061 + F-041/042/045）**：
  - **P0 止血（R2-21 / R2-22 / R2-23 + F-037 补埋点）**：整理后处理前、STRM 前置刷新入口与工作流每步间提交事务释放 SQLite 写锁，`drive_account_lsdir_scan` 增加 `is_lock_error()` 退避重试并补齐 `lsdir_cache` 失败运行日志埋点（彻底闭环 R2-16/R2-18/BUG-033/R2-17）；修复天翼云盘扫码 `image.do` 传 `qr_uuid` 解决扫码必过期；`frontend/pnpm-workspace.yaml` 补齐 `packages: ['.']` 兼容 pnpm 9 零手工构建。
  - **6 大新功能（F-055 / F-057 / F-058 / F-059 / F-060 / F-061 阶段一）**：新增出站代理（HTTP/SOCKS5、按作用域、内网直连白名单、出口 IP 探测）；新增 `.strm` 播放地址原地批量替换（不读缓存/不动 manifest/dry-run/ZIP 备份/CLI 兜底）；新增首页顶栏右上角运行日志快捷按钮与 24h 失败红点徽标；新增网盘冗余区 `/冗余`（同名同大小自动移入、同名不同大小标待确认、路径重叠拦截、台账还原与清理）；新增 STRM 显式全量同步（默认不删孤儿，勾选才清）与增量同步（合并 manifest 绝不删）；新增离线磁力目录监控（未完成后缀与 BT 杂文件过滤 + 连续指纹停稳判定 `stable_scans`）。
  - **实用 P3（F-041 / F-042 / F-045）**：监控整理页新增「整理看板」人工复核与批量修正 Tab；通知中心新增渠道状态检测、事件模板矩阵与免打扰静默窗口；追剧任务页新增「追剧进度视图」。

- **v2.5.0 平台运维与可观测性全功能大版本（F-037 / F-038 / F-005 / F-047 / F-043 / F-050 / F-048 / F-053 / F-054 路线 D / F-039）**：
  - **可观测性与调度（F-037 / F-038 / F-005 / F-047）**：新增 `/logs`「运行日志与运维中心」页面与 `operation_logs` 双表，贯通工作流/STRM/CAS/刮削/缓存/通知/订阅/HDHive/播放采集/备份/巡检全链路；新增全局调度暂停开关与单账号并发/QPS 配额闸门；工作流升级为 `workflow_task_locks` 跨进程数据库锁并在启动时自动回收；新增 `/api/metrics/prometheus` 与 `/api/health/probes` 依赖连通性探针。
  - **备份恢复、配置即代码与会话安全（F-043 / F-050 / F-048）**：新增一键 ZIP 快照（含 SQLite 在线备份 + `secrets.json` + 脱敏配置 + SHA256 校验清单）、恢复预检与 `pre-restore` 安全保护备份；支持声明式配置导出/差异预检/幂等导入；新增活跃登录会话查询、单设备踢下线与一键注销其他设备。
  - **播放会话、加速配置与 STRM 死链自愈（F-053+L4 / F-054 路线 D / F-039）**：`playback_records` 新增 `session_id`/`method`/`bytes_sent`/`resolve_ok`/`resolve_reason`，新增 `GET /api/playback/sessions` 折叠成「1 次播放 = 1 行」；在不修改内置 Go 二进制 `/app/dl302` 的前提下新增片头首段 LRU 缓存引擎与加速配置面板；新增 `POST /api/dl302/strm/health-check` 检测空文件/坏链接/缓存缺失并支持一键重建自愈。

- **v2.4.0 无人值守全链路 P0 闭环（R2-16~R2-20）+ 播放日志 L1/L2/L3 修复 + F-054 路线 C 加速**：
  - **R2-19 & R2-20（转存链路闭环）**：分享根为文件夹且未配 `update_subdir` 时自动递归转存子目录（不再转存 0 文件却报成功）；`TaskCreateIn` 默认 `task_type="drama"` 且存量 `generic` 任务同样走真实转存。
  - **R2-16 + R2-17 + R2-18 + BUG-033（整理 → 刷缓存 → STRM 无人值守闭环）**：定向缓存刷新支持重扫 `static_lsdir_cache_path` 子路径（且不破坏静态全扫状态）；修复工作流 `strm_generate` `AttributeError`；工作流 `refresh_cache` 改为同步执行且 `scanned_dirs == 0` 绝不假成功；`apply` 后自动刷新定向缓存并即时增量生成 `.strm`（失败标 `cache_stale`）。
  - **L1 / L2 / L3 + F-054 路线 C**：播放日志自动回填成对请求缺失 UA、用 Nginx `$upstream_header_time` 严格区分换链耗时 `link_ms` 与流传输耗时 `stream_ms`、采集周期缩至 10 秒 + 读接口即时触发采集；Nginx `/dl/` 启用 `upstream keepalive 32` + 零缓冲直通（`proxy_buffering off` / `sendfile on` / `tcp_nopush on`）。

- **v2.3.2 BUG-037 二维码 v7+ 修复 + 第二轮全功能检测 16 项全闭环 + 自审加固**：
  - **BUG-037（P0 二维码编码器修复 + 轮询统一 + 300s 倒计时）**：修复 `qrcode_svg.py` Version ≥ 7 误跳过定时行/列对齐图形导致夸克 v9（196 字节）二维码手机无法解码的根因，新增 Version 1–15 ISO/IEC 18004 结构与 `zxingcpp` 回归测试；统一账号级与预建二维码轮询为 `200 {confirmed:false, status:"WAITING"}` / `200 {confirmed:true}` / `410`；夸克网页扫码默认有效期提升至 **300 秒**，前端弹窗与抽屉同步展示实时 `MM:SS` 倒计时。
  - **识别引擎全量补齐（BUG-R2-01 ~ BUG-R2-09）**：根治 `/媒体库/电视剧`、`转存目录` 与宿主挂载路径（`/app/backend/data`）污染作品名；支持纯数字片名（`1917`/`2012`/`1984`）经 TMDB 识别；TMDB 增加泛词黑名单、分层阈值（`0.75` / `0.55+同年`）与无年份歧义保护；新增动画 `Title - 07`、日期综艺 `2024-08-15`、发布组 `-GROUP` / `CD1` / `上中下` 清理、多集区间 `episode_range`（`S01E02E03` / `S03E01-E08` / `第1-3集`）与路径类型冲突待确认。
  - **安全面与接口契约闭环（BUG-R2-10 ~ BUG-R2-15 + 自审）**：`media-targets`、MoviePilot `pull` 与 `hdhive` 全部接入 `validate_outbound_url` 防 SSRF；新增 `GET /monitor-organize/sources/{id}`；不存在父资源的 `runs`/`files` 统一 404；工作流 `steps` 禁空、Webhook 区分 `401/403`；全站分页与 `top_n` 参数加严格上下界（越界 422）；`/api/xxx/` 尾斜杠统一返回 JSON 不再落入 SPA HTML。

- **v2.3.1 恢复 MoviePilot V2 视觉风格与配色（保留 v2.3.0 全部功能与修复）**：
  - 将前端全站视觉风格与双主题配色完整恢复为 `v2.2.1` 的 **MoviePilot V2 深邃午夜紫蓝玻璃（默认深色）+ 柔雾浅紫瓷白玻璃（一键切换）**，包括紫蓝微光按钮、极光玻璃登录/初始化页、影院氛围首页 Hero 与海报墙、磨砂侧栏与顶栏及紫蓝聚光灯引导卡片；
  - 完整保留 `v2.3.0` 的 **F-036（夸克网页扫码自动获取 Cookie）** 与 **BUG-034 / BUG-035 / BUG-036** 全部前后端能力与修复，以及 `v2.2.1` 全新原创非云朵品牌图标。

- **v2.3.0 苹果简约高级风全视觉大改版 + 夸克网页扫码自动获取 Cookie + BUG-034/035/036 闭环**：
  - **苹果简约高级风视觉体系**：重构 `globals.css` 与 `useTheme.ts`，默认采用苹果瓷白浅色（`#F5F5F7` 画布 + `#FFFFFF` 纯净卡片 + `#0071E3` Apple System Blue），一键切换苹果深空黑（`#0A0A0C` + `#1C1C1E` + `#0A84FF`）；全站升级为 macOS 磨砂侧栏、Apple Spotlight 胶囊搜索、iOS 分段控制器、Apple Store 黑白筛选胶囊、极简 iCloud 登录/初始化页与苹果风引导卡片（零新增依赖，完全兼容离线构建）。
  - **F-036（夸克网页扫码自动获取 Cookie）**：`QuarkAdapter` 新增标准网页扫码流程（`uop.quark.cn` + `su.quark.cn`，支持环境变量覆盖），扫码确认后服务端自动换取 `pan.quark.cn` + `drive-pc.quark.cn` 网页 Cookie（`__puus` / `__pus`），无需 F12 抄 Cookie 即可直接使用容量探测、目录浏览、监控整理与 302/STRM。
  - **BUG-034 / BUG-035 / BUG-036 闭环**：探测失败透传真实失败原因到 `last_error`；`GET /api/dl302/drivers` 新增 `credential_mode`/`supports_302`/`supports_cas`，STRM/CAS 严格排除缺网页 Cookie 的夸克/UC TV 账号并在 `strm_summary`、`generate` 与整理后处理中输出 `cookie_missing_accounts` 与 `reason: "tv_only_no_cookie"`；前端 302 页与账号页同步展示琥珀色提示与一键扫码/补填入口。

- **v2.2.1 整理→STRM 自动刷新缓存、扁平 STRM 目录、全新原创图标与使用引导对齐**：
  - **F-014（STRM 扁平目录 `strm_layout`）**：独立模式新增 `account`（含账号名一级目录）与 `flat`（直接落盘 `/strm/电影/…`，多账号同名冲突自动回退账号子目录防覆盖），切换布局自动清理旧 `.strm` 且 `PATCH /api/dl302/config` 立即触发重建；前端 302 页 STRM 卡片已接入切换开关。
  - **BUG-033 + F-013（整理后自动刷新定向 lsdir 缓存再生成 STRM）**：云盘整理 `apply` 完成后，后处理 `strm` 自动调用 `refresh_drive_account_lsdir_paths` 刷新落盘目录缓存再重建 `.strm`，并输出 `cache_refreshed` 与异常时的 `reason: "cache_stale"`。
  - **BUG-030 / BUG-031 / BUG-032 全闭环**：夸克/UC 无 Cookie TV 账号浏览目录与监控源扫描明确抛 `DRIVE_ACCOUNT_COOKIE_MISSING`；通知测试无渠道与 STRM 未启用手动生成均诚实返回 `ok: false` 及中文指引。
  - **全原创非云朵图标 & 使用引导重写**：替换全新暗夜黑曜石电光紫蓝流光环原创图标（彻底区分于上游）；重写 `OnboardingTour.vue` 对齐 MoviePilot V2 6 大分组导航、顶栏 `/` 搜索及所有新模块，高亮子项自动展开折叠分组。

- **v2.2.0 MoviePilot V2 风格全站视觉大改版**：
  - **双主题玻璃美学与设计 Token**：默认深邃午夜紫蓝玻璃（Midnight Violet Glass）+ 一键切换浅紫瓷白玻璃（Porcelain Violet Glass），全面重构 `globals.css` 与全部基础 UI 原语（`Button`/`Card`/`Input`/`Badge`/`SettingCard`/`ToggleSwitch`/`Sheet`/`Toast`/`AlertDialog`/`PageHeader`）。
  - **应用壳层与全局搜索**：左侧半透明磨砂分组侧栏（激活项采用标志性靛紫渐变胶囊）+ 悬浮毛玻璃顶栏（新增 `/` 快捷键全局影视聚合搜索框与亮暗切换）+ 移动端悬浮毛玻璃底栏与抽屉。
  - **影院级核心页面重塑**：极光玻璃登录/初始化页、首页 Hero 横幅 + 大尺寸悬浮评分/状态角标横向海报墙、5 宫格彩色图标徽章运行大盘与渐变容量条、影视发现影院海报墙，以及全站 14 个功能页统一 `PageHeader` 与 `.mp-tabs` 视觉秩序（零新增外部依赖，完全兼容离线构建）。
  - **真机验收新缺陷全闭环（BUG-027 / BUG-028 / BUG-029）**：默认关闭公开 `/api/docs` 与 `/api/redoc`（`EXPOSE_API_DOCS=0`），`/api/openapi.json` 改为需 `user:read` 鉴权访问；补齐中文容器目录（`下载`/`临时`/`待整理`/`新文件` 等）避免被误判为作品名；夸克/UC TV 扫码账号（无 Cookie）探测明确返回 `capacity_supported=false` 与原因并在前端卡片与 Toast 提示「补填 Cookie」，消除「探测没反应、容量依旧未知」的静默假象。

- **v2.1.0 安全加固、契约全闭环、二级分组导航与国内镜像源构建**：
  - **安全五连与纵深防御**：网盘/通知/插件配置出参全面脱敏（编辑提交占位符自动保留原密钥）且插件配置升级 Fernet 加密落库（H1/H5）；阻断 RBAC 角色提权链、保护内置 `admin` 角色与最后一个启用管理员（H2）；AI/通知/媒体库出站 SSRF 防护（拦截元数据/回环/高危端口、禁 302 跳转、更换 host 禁外送已存密钥，默认兼容局域网 NAS 网段）（H3/M1/M2）；本地整理目录白名单 `MONITOR_LOCAL_ALLOWED_ROOTS`（默认 `/media,/downloads,/strm`，永久拦截 `/etc` 与 `/app/backend/data`）与 `apply` 提权至 `TASK_WRITE`（H4）；正则 ReDoS 静态拦截（M3）；登录双层限流与 `auth.refresh` 审计恢复（M4/L9）；STRM 路径穿越防护（M6）；可信代理 `TRUSTED_PROXIES` 与日志 query 脱敏（M7）；Uvicorn 仅绑 `127.0.0.1:8000`（BUG-026）。
  - **正确性与前后端契约闭环**：修复 `plan` 在 `mode=apply` 任务上真落盘自锁（BUG-012）；修复 TMDB 短词模糊误命中（BUG-014）；补齐 `POST /api/tasks/run-all` 及 `/run-all/stream`（BUG-018/R1）；修复工作流无渠道通知假成功（BUG-020）；RBAC 写模型启用 `extra="forbid"`（BUG-021）；新增 `DELETE /api/users/{id}` 及前端删除入口（BUG-022）；补齐 CAS `error_class` 字段（BUG-023/R2）；补齐任务与播放遥测分页及 30 天清理入口（BUG-024/R4/R5）。
  - **架构与体验升级**：Dockerfile 内置清华/淘宝国内源并支持 `ARG` 覆盖（BUG-011）；导航升级为一级 6 项 + 二级分组与移动端底部抽屉（F-011）；OpenAPI 移至 `/api/openapi.json` 经 Nginx 直接暴露（F-012 B-1）。
- **v2.0.2 AI 兜底 Web 配置、全量缺陷闭环与品牌升级**：新增「监控整理 → AI 兜底」与「设置 → AI 识别配置」手动管理界面（`DB > env > 默认` 优先级、`PUT/GET /ai-config`、`POST /ai-config/test`、`GET /ai-models`、Fernet 加密落库，Compose `MONITOR_AI_*` 改为空默认）；修复夸克/UC TV 扫码凭据保存与探测（BUG-003）、8 位日期期号后缀、后处理日志可读化与 `stats_json` 落盘（BUG-006）、执行文件列表分页与 `X-Total-Count`（BUG-007）、清除裸 `except:`（BUG-008）、SQLite→MySQL 迁移非零退出码保护（BUG-009）、桌面/移动菜单同源生成并补齐移动端 `/docs`（BUG-010/F-007）；全面替换为原创 `cloudautostrm` 品牌图标并独立定义版本号、彻底移除侧栏 GitHub 跳转。
- **v2.0.1 加固与修复**：监控整理升级为数据库跨进程锁 `monitor_organize_task_locks` 并接入启动 `running` 态自动回收（同步覆盖工作流）；修复显式集号/日期期号被组内序号覆盖与散落文件标题被 `scan_root` 目录名劫持两处整理缺陷；新增基于 Fernet 的业务凭据透明落库加密（全覆盖外部媒体库/HDHive/求片通道/工作流密钥/TMDB/通知/OpenList/系统配置与非 `dl302` 网盘，支持 `DRIVE_CREDENTIALS_ENCRYPT_ALL=1` 严格全加密）。
- **v2.0.0 品牌与全功能闭环**：统一更名为 `cloudautostrm`；新增 115（8 端型）/天翼/阿里离线扫码与抽屉一步扫码；补齐监控整理校对看板与伴随字幕、飞牛 `fnv_refresh_v2` & 独立 STRM NFO 刮削器、302 播放趋势与热点 Top 10、豆瓣想看/片单豆列与求片 Webhook、可视化工作流画布与 6 层防呆。

---

## 1. 系统架构与核心功能清单

`cloudautostrm` 采用 **100% 纯 Python 单容器三进程物理隔离架构**（`supervisord` 托管 `uvicorn-control (:8000)` + `uvicorn-playback (:8001)` + `nginx (:5115)`，低内存机器可设 `DUAL_PROCESS_PLAYBACK=0` 退回两进程；`v2.33.0` 起已彻底移除闭源 Go `/app/dl302` 与 `:9000/:9001`）：

```text
客户端 / 浏览器 / Emby / Infuse / 播放器
       │
       ├── :5115 (Nginx, control keepalive 32 / playback keepalive 64)
       │     ├── /           ──► 前端静态资源 (Vue 3 + Tailwind)
       │     ├── /api/*      ──► Control 进程 (:8000) + APScheduler 调度器（封堵 /api/*/internal/* 返回 404）
       │     ├── /dl/* /dl2/* /api/dl2/* ──► Playback 进程 (:8001) 真 302 / 窗口流式反代 / 负缓存 / CAS 透明切源
       │     └── /dav/*      ──► Playback 进程 (:8001) 内置只读 WebDAV 融合媒体库（0 网盘扫库、多子账号目录隔离）
       │
       └── :8097 (可选纯 Python 反代插件，默认 REVERSE_PROXY_302_ENABLED=0 关闭)
                             ──► Emby / Jellyfin 外网透明 302 反代与 PlaybackInfo 改写
```

### 已实现的 8 大核心模块

| 模块 | 页面路由 / API 前缀 | 核心能力 |
|---|---|---|
| **1. 追剧转存与跨盘同步引擎** | `/tasks` · `/sync` | 10 大网盘账号管理（支持 **115 8 端型 / 天翼 / 阿里云盘 / 夸克与 UC 网页扫码自动得 Cookie / 天翼·移动 139·光鸭短信登录**）、自动转存、魔法重命名、纯 Python 跨盘直传（天翼 189 / 115 / 移动 139 原生流式上传）与 OpenList/本地同步、PB 级分片目录缓存、执行日志拆表 v2 与跨进程原子令牌锁 |
| **2. 云盘 / 本地监控整理与文件管理** | `/organize/directories` · `/files` · `/api/monitor-organize` | 云盘与本地目录监控源、三阶识别（规则 / TMDB / **Web 可配 AI 兜底**）、题材分类、移动/原地改名/洗版择优/清空空目录、**作品→季→分集人工校对看板**、文件夹一键手动整理/回滚、伴随字幕联动、账号写锁协调器与整理后处理链 |
| **3. 独立 STRM NFO 刮削器** | `/tools/strm-scrape` · `/api/strm-scrape` | 扫描 `/strm` 建立索引（含 `source_fid` 改名保锁）、按目录/仅补缺失/全量覆盖刮削、生成 Emby 兼容 NFO（含演员/导演/制片商）与海报/背景图/分集图、手动重匹配锁定、孤立元数据安全白名单清理 |
| **4. 外部媒体库目标** | `/media-targets` · `/api/media-targets` | **Emby / Plex / 飞牛（`fnv_refresh_v2` 完整协议）** 统一管理、远端媒体库拉取、多库/整库/局部双路径刷新、Emby MediaInfo 一键同步与漂移反向对账 |
| **5. 纯 Python 302 / CAS / STRM / WebDAV + 播放遥测** | `/settings?section=dl302` · `/api/dl2` · `/api/dl302` · `/api/webdav` | 纯 Python 8 盘 302 直连与 8 MiB 窗口流式反代（123/阿里云盘同时支持 CAS 源盘与秒传备源）、自研 CAS 秒传与自动化增量引擎、内置只读 WebDAV `/dav/`、可选 `:8097` Emby/Jellyfin 302 反代、账号级 `strm_output_subdir`、Nginx 播放日志增量采集至 `playback_records` 输出 **24h/7d/30d 播放趋势与热点 Top 10** |
| **6. 订阅与求片中心** | `/tools/subscriptions-hub` · `/api/subscriptions` `/api/hdhive` `/api/subreq` | **豆瓣用户想看/在看/看过、公开片单/豆列、分类榜单**、关键词/RSS/TMDB 榜单订阅、115 磁力离线（Torznab / 磁力 RSS + 广告过滤）、MoviePilot 订阅同步、HDHive 账号签到、求片审批与 Telegram/企微入站自动追剧 |
| **7. 内置 AI 智能体与扩展中心** | `/agent` · `/settings?section=plugins` · `/api/ai-agent` `/api/plugins` | OpenAI/Anthropic 兼容多模态 AI 智能体（全屏页 + 全局液态玻璃悬浮气泡岛，30 项真实业务工具 + 三档风险审批，高危强制 Web 端批准；支持 Telegram/企微双向对话）；卡片化插件市场与 5 层 AST 沙箱护栏自定义插件 |
| **8. 运维观测与多角色 RBAC 安全** | `/logs` · `/scheduler` · `/settings` · `/api/roles` `/api/diagnostics` | 多角色权限（`user_roles` / `role_permissions`）、全量 10 盘凭据 Fernet 加密落库、一键只读全量自检、24h 调度日历、实时写锁/缓存新鲜度与脱敏诊断包、ZIP 快照/声明式配置备份恢复、Prometheus `/api/metrics/prometheus` 与 `/api/health/probes` 探针 |

---

## 2. 镜像构建与离线打包

> 说明：Windows 开发机若未安装 Docker，已将精简且规范化为 Linux LF 换行符的构建上下文提前打包为 **`deploy/cloudautostrm-build-context.tar.gz`**（已排除 `.git`、`.venv`、`node_modules`、`tests`、`data`，100% 纯 Python，零 Go 二进制依赖）。

### 方式一：单行管道直接构建（推荐，无需解压）

将 `deploy/` 目录（含 `cloudautostrm-build-context.tar.gz`、`build-image.sh`、`*.compose.yaml`）上传到 Linux / NAS 主机后执行：

```bash
# x86_64 (amd64) 主机
docker build --build-arg TARGETARCH=amd64 -t cloudautostrm:latest - < cloudautostrm-build-context.tar.gz

# ARM64 (如群晖/飞牛/树莓派 ARM64) 主机
docker build --build-arg TARGETARCH=arm64 -t cloudautostrm:latest - < cloudautostrm-build-context.tar.gz
```

### 方式二：使用一键构建脚本（支持自动识架构与导出离线包）

```bash
chmod +x build-image.sh

# 1. 自动识别本机架构并构建 cloudautostrm:latest
./build-image.sh

# 2. 指定版本标签并导出离线镜像 tar.gz（用于内网机器 docker load）
./build-image.sh --tag v2.0.0 --export

# 3. 强制从 cloudautostrm-build-context.tar.gz 构建
./build-image.sh --from-tar --arch amd64
```

### 方式三：多架构 Buildx 构建并推送私有仓库 / Docker Hub

```bash
cd fork-full
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --build-arg BUILD_TAG=v2.0.0 \
  --build-arg BUILD_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo release)" \
  -t ghcr.io/hufangchao123/cloudautostrm:v2.0.0 \
  -t ghcr.io/hufangchao123/cloudautostrm:latest \
  --push .
```

### 离线迁移镜像（Export / Load）

```bash
# 构建机导出
docker save cloudautostrm:latest | gzip -c > cloudautostrm-latest-amd64.tar.gz

# 目标机导入
gunzip -c cloudautostrm-latest-amd64.tar.gz | docker load
```

---

## 3. Docker Compose 容器部署方案

目录 `deploy/` 提供两套开箱即用的 Compose 编排文件：

| 方案 | 文件 | 适用场景 |
|---|---|---|
| **方案 A（推荐起步）** | `cloudautostrm.compose.yaml` | 单容器极速部署（内置 SQLite），个人/家庭影音库首选 |
| **方案 B（高并发生产）** | `cloudautostrm-mysql.compose.yaml` | `cloudautostrm` + `MySQL 8.0`（utf8mb4 / `READ COMMITTED`），PB 级大媒体库、多并发同步与高频 302/WebDAV 播放场景 |

### 方案 A：SQLite 单容器部署

```bash
cd deploy
cp .env.example .env
# 按需修改 .env 中的 WEB_PORT / PROXY_PORT / STRM_DIR（默认 5116/8097，全新机器可按需改 5115/8097）

mkdir -p data strm
docker compose -f cloudautostrm.compose.yaml -p cloudautostrm up -d
```

验证容器健康状态：

```bash
docker compose -f cloudautostrm.compose.yaml -p cloudautostrm ps
curl -s http://127.0.0.1:5116/api/health
# 预期返回：{"status":"ok","db_connected":true,...}
```

### 方案 B：MySQL 8.0 生产部署

```bash
cd deploy
cp .env.example .env
# ⚠️ 务必修改 .env 中的 MYSQL_ROOT_PASSWORD 与 MYSQL_PASSWORD

mkdir -p data strm mysql-data
docker compose -f cloudautostrm-mysql.compose.yaml -p cloudautostrm-prod up -d
```

> 容器启动后，`cloudautostrm` 会等待 `mysql` 健康检查通过，然后自动执行 `alembic upgrade head`（创建全部业务表）并初始化 RBAC 权限种子；纯 Python 自研 CAS 引擎会在 `data/dl302.db`（本地 SQLite WAL）自动创建 `dl302_cas_*` 与哈希缓存表。

### 端口规划与多实例共存注意

| 容器端口 | 用途 | 默认宿主映射 | 说明 |
|---|---|---|---|
| `5115` | Web 管理后台 + REST API + `/dl/` `/dl2/` 302 直链 + `/dav/` 只读 WebDAV | `5116`（`.env` 中 `WEB_PORT`） | 若宿主机无旧实例占用 `5115`，建议改为 `5115:5115` |
| `8097` | 可选纯 Python Emby/Jellyfin 播放器 302 反代端口 | `8097`（`.env` 中 `PROXY_PORT`） | 仅开启 `REVERSE_PROXY_302_ENABLED=1` 并配置反代目标时监听；纯 302 直链或 `/dav/` 场景无需开放 |

### 目录挂载规范

| 容器内路径 | 宿主机变量 | 必须性 | 说明与注意事项 |
|---|---|---|---|
| `/app/backend/data` | `DATA_DIR`（默认 `./data`） | **必挂** | 存放 `app.db`、`dl302.db`、`secrets.json`（JWT/内部密钥）、`dl302_access.log`、图片缓存。**绝不可与其他实例共享同一目录** |
| `/strm` | `STRM_DIR`（默认 `./strm`） | **强烈建议** | 存放 STRM 与 NFO / 海报 / 背景图。Emby / Plex / 飞牛 需挂载同一宿主机目录读取；**切勿让两个实例同时写入同一宿主机 STRM 目录** |
| `/media` | `MEDIA_DIR`（可选） | 按需 | 仅当使用「监控整理 → 本地目录监控源（`source_type=local`）」时取消注释挂载；若仅需只读扫描可挂为 `${MEDIA_DIR}:/media:ro`（F-085） |

---

## 4. 环境变量完整参考

| 变量名 | 默认值 | 作用说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 容器与定时任务时区（直接影响 Cron 触发时间与日志时间戳） |
| `DB_DRIVER` | `sqlite` | 数据库引擎：`sqlite` 或 `mysql` |
| `DATABASE_URL` | （按驱动自动拼接） | 显式数据库连接串（MySQL 模式建议配 `mysql+pymysql://user:pass@mysql:3306/db?charset=utf8mb4`） |
| `RUN_MIGRATIONS` | `1` | 启动时自动执行 `alembic upgrade head`；多副本部署时仅主实例设为 `1` |
| `SCHEDULER_ENABLED` | `true` | 是否启动内置定时调度器（追剧、同步、监控轮询、播放采集、订阅、CAS 补漏、静态库轻探针） |
| `DRAMA_SCHEDULE_TASK_INTERVAL_MAX_SECONDS` | `30` | 追剧批次内单任务间最大随机间隔（秒），防网盘风控 |
| `DRAMA_SCHEDULE_RANDOM_DELAY_MAX_SECONDS` | `300` | 追剧定时触发最大随机抖动（秒） |
| `DRAMA_RUNTIME_RETRY_MAX_ATTEMPTS` | `0` | 追剧失败自动重试次数（`0` 表示不重试，防频繁请求触发风控） |
| `DRIVE_ACCOUNT_LSDIR_SCAN_RATE_LIMIT_PER_SECOND` | `1.0` | 网盘目录扫描限速（次/秒） |
| `DL302_PLAYBACK_LOG_PATH` | `/app/backend/data/dl302_access.log` | Nginx `/dl/` `/dl2/` JSON 访问日志路径，供 `playback_collector` 增量采集 |
| `REVERSE_PROXY_302_ENABLED` | `0` | 可选纯 Python Emby/Jellyfin 播放器反代 302 插件总开关（`0` 关闭零开销 / `1` 按需开启监听 `:8097`） |
| `CREDENTIAL_ENCRYPTION_KEY` | （默认自动写入 `secrets.json`） | 业务凭据 Fernet 落库加密主密钥；不设置时首次启动自动生成并持久化到 `data/secrets.json`（务必随数据备份） |
| `DRIVE_CREDENTIALS_ENCRYPT_ALL` | `1` | `v2.33.0` 起已移除 Go `/app/dl302`，默认对全部 10 大网盘强制 Fernet 落库加密（向后兼容读旧明文） |
| `MONITOR_AI_ENABLED` | `0` | 是否启用监控整理 AI 兜底识别（`1` 启用 / `0` 关闭） |
| `MONITOR_AI_BASE_URL` | `http://host.docker.internal:8045/v1` | OpenAI 兼容接口地址 |
| `MONITOR_AI_MODEL` | `claude-sonnet-5-5-low` | 模型名称 |
| `MONITOR_AI_API_KEY_ENV` | `MONITOR_AI_API_KEY` | 指定从哪个环境变量读取 API Key（避免密钥硬编码进配置） |
| `MONITOR_AI_MIN_CONFIDENCE` | `0.6` | AI 识别最低采信置信度（`0~1`） |
| `MONITOR_AI_MAX_CANDIDATES` | `5` | 每次提供给 AI 裁决的最大候选数 |
| `MONITOR_AI_TIMEOUT` | `60` | AI 接口超时时间（秒） |
| `LOG_LEVEL` | `INFO` | 后端日志级别（`DEBUG` / `INFO` / `WARNING` / `ERROR`） |

---

## 5. 上线后全功能初始化配置清单

首次访问 `http://<宿主机IP>:<WEB_PORT>`（默认 `5116`）后，按以下顺序配置即可跑通完整闭环：

1. **管理员与 RBAC 角色初始化**
   - 按首次初始化向导创建管理员账号（密码至少 8 位且含特殊字符）。
   - 如需多成员协作，在「设置 → 用户/角色管理」中按需分配多角色权限。
2. **配置 TMDB API Key**
   - 进入「设置 → TMDB 设置」填入 API Key；后续识别与影视发现自动命中 `tmdb_search_cache` 持久缓存，减少重复请求。
3. **添加网盘账号**
   - 进入「网盘账号」添加夸克 / UC / 115 / 天翼 / 阿里 / 123 / 迅雷等账号；令牌刷新自动通过跨进程锁 `drive_account_token_locks` 串行落库，防止并发覆盖。
4. **配置 302 / CAS / STRM 与播放监控**
   - 进入「302 代理」设置 `StrmRootDir=/strm`、`StrmPrefixURL=http://<宿主机IP>:<WEB_PORT>`。
   - 为账号配置源目录后即可生成 STRM；播放器经 `/dl/...` 播放时，Nginx 自动写入 `dl302_access.log`，后台定时采集至「订阅与播放中心 → 播放记录」。
5. **配置外部媒体库目标（Emby / Plex / 飞牛）**
   - 进入「媒体库目标」新增目标：
     - **Emby**：填写地址 + API Key，点击「拉取远端媒体库」一键勾选目标库；
     - **飞牛影视**：填写地址 + 账号密码（支持 `fnv_refresh_v2` 自动签名与远端库拉取）；
     - **Plex**：填写地址 + Token 与路径前缀。
6. **配置监控整理与人工校对看板**
   - 进入「设置 → 监控整理」依次配置「监控源（云盘或 `/media` 本地目录）→ 分类规则 → 整理任务」。
   - 建议先以 `dry_run`（试运行）运行一次，在「执行详情抽屉 → 作品/季/分集看板」人工核对（必要时修改 TMDB ID、季集号、锁定覆盖或跳过异常项），确认质量预检无误后再切换 `apply` 并开启后处理链（`strm` → `nfo` → `refresh` → `notify`）。
7. **独立 STRM NFO 刮削（按需）**
   - 进入「STRM 刮削」点击「扫描目录」建立索引，按目录或仅补缺失批量生成 NFO + 下载海报/背景图/分集图；支持一键扫描并安全清理孤立元数据。
8. **配置订阅与求片中心（按需）**
   - 进入「订阅与播放中心」添加豆瓣用户/榜单、MoviePilot 地址与 API Key、HDHive 账号或配置求片渠道。
   - 若接入 Telegram / 企业微信机器人求片，将机器人的回调地址指向 `POST http://<公网或反代域名>/api/subreq/webhook/<channel>` 并配置对应密钥。
9. **按需启用外网播放与 AI 智能体助手**
   - 外网播放可按需三选一：内置只读 WebDAV（`/dav/`，0 网盘扫库、多子账号目录隔离）、可选 `:8097` Emby/Jellyfin 透明 302 反代（`REVERSE_PROXY_302_ENABLED=1`），或直接用反代域名配合 `StrmPrefixURL`；
   - 进入「设置 → 搜索与 AI 引擎」配置 OpenAI/Anthropic 兼容大模型后，即可在 `/agent` 或右下角悬浮气泡岛自然语言调度 30 项系统运维与媒体库工具（高危删除操作强制 Web 端手动批准）。

---

## 6. 日常运维手册

### 6.1 SQLite → MySQL 一键在线迁移

若初期用 SQLite 运行，后续希望切换至 MySQL 8.0：

1. 启动 `cloudautostrm-mysql.compose.yaml`，确保原 SQLite 文件（`app.db`、`dl302.db`）已放置在挂载的 `./data` 目录中；
2. 先演练校验行数与连通性（不写库）：
   ```bash
   docker exec -it cloudautostrm /app/migrate-to-mysql.sh --dry-run
   ```
3. 正式迁移并重启容器：
   ```bash
   docker exec -it cloudautostrm /app/migrate-to-mysql.sh -y
   docker restart cloudautostrm
   ```

### 6.2 备份与恢复

- **SQLite 模式**：定时停止容器或使用内置备份（`/api/backup/create`）备份 `./data/app.db`、`./data/dl302.db` 和 `./data/secrets.json`（⚠️ `secrets.json` 保存 JWT 签名密钥与 Fernet 凭据加密密钥；使用 `mode="full_database"` **跨机整库还原**时会同步覆盖目标机 `secrets.json` 以保证库内密文可解密，还原后原会话将失效并需重新登录）。
- **MySQL 模式**：
  ```bash
  # 备份
  docker exec cloudautostrm-mysql mysqldump -u root -p"$MYSQL_ROOT_PASSWORD" --single-transaction cloudautostrm | gzip > backup-$(date +%F).sql.gz
  # 恢复
  gunzip -c backup-YYYY-MM-DD.sql.gz | docker exec -i cloudautostrm-mysql mysql -u root -p"$MYSQL_ROOT_PASSWORD" cloudautostrm
  ```

### 6.3 升级与回滚

```bash
# 重新打包新版本镜像（建议打版本 tag 保留旧镜像以便回滚）
./build-image.sh --tag v2.0.1

# 零手工迁移升级（容器启动会自动执行 alembic upgrade head）
docker compose -f cloudautostrm.compose.yaml -p cloudautostrm up -d

# 如需回滚，在 .env 中将 CLOUDAUTOSTRM_IMAGE 改回旧 tag 并重新 up -d
```

#### 旧镜像归档至 GitHub（GHCR）并清理 NAS 本地旧镜像

NAS 长期迭代会累积大量旧版 `cloudautostrm` 镜像。使用仓库同目录脚本 `deploy/sync-images-to-ghcr.sh`（宿主机路径 `<DEPLOY_DIR>/scripts/sync-images-to-ghcr.sh`）可将全部旧镜像先推送到 `ghcr.io/hufangchao123/cloudautostrm:<tag>`，**单标签推送确认成功后才自动删除该本地旧标签**，最终 NAS 仅保留最新 1 版（`cloudautostrm:<最新tag>` 与 `cloudautostrm:latest`）：

```bash
# 1. 登录 GHCR（需 GitHub Classic PAT，勾选 write:packages + read:packages）
echo '<你的_GITHUB_PAT>' | sudo docker login ghcr.io -u hufangchao123 --password-stdin

# 2. （可选）先只读演练核对保留标签与待清理清单
sudo <DEPLOY_DIR>/scripts/sync-images-to-ghcr.sh --dry-run

# 3. 正式全量归档并清理 NAS 旧镜像与悬空层（推荐放后台执行，断 SSH 不中断）
sudo -v
sudo sh -c 'nohup <DEPLOY_DIR>/scripts/sync-images-to-ghcr.sh --prune-dangling > <DEPLOY_DIR>/ghcr-sync.log 2>&1 &'
sleep 1 && sudo tail -f <DEPLOY_DIR>/ghcr-sync.log

# 4. 完成后确认剩余镜像并退出 GHCR 登录（清除 /root/.docker/config.json 中的明文 Token）
sudo docker images cloudautostrm
sudo docker logout ghcr.io
```

> 约定：每次在宿主机完成新版构建部署并验收后，应主动询问用户是否需要执行 `sync-images-to-ghcr.sh --prune-dangling` 将旧镜像归档至 GHCR 并清理旧版本。

### 6.4 排障常用命令

```bash
# 1. 查看容器内三常驻进程状态（uvicorn-control / uvicorn-playback / nginx；单进程模式为 uvicorn / nginx）
docker exec cloudautostrm supervisorctl status

# 2. 查看后端实时日志
docker logs -f --tail 200 cloudautostrm

# 3. 检查数据库迁移版本（应为 20261208_mysql_dedup_unique_indexes (head)）
docker exec cloudautostrm sh -c "cd /app/backend && python -m alembic current"

# 4. 检查 302 播放遥测日志是否正常落盘
docker exec cloudautostrm tail -n 20 /app/backend/data/dl302_access.log

# 5. 检查健康接口
curl -s http://127.0.0.1:5116/api/health

# 6. （可选）离线/NAS 隔离跑 64 位 Linux + 真实 MySQL 8.0 全套迁移与集成验证（纯内存 tmpfs，零挂载线上 data/，跑完自动销毁）
sh deploy/scripts/verify-mysql8-isolated.sh --context ./fork-full
```

### 6.5 常见问题 FAQ

- **Q：Nginx `/dl/` 播放后，「播放记录」里没有立刻显示？**  
  A：后台采集任务按周期增量读取 `/app/backend/data/dl302_access.log`。可在「订阅与播放中心 → 播放记录」点击手动刷新/采集，或确认请求确实经过 `:5115/dl/`（而非绕过 Nginx 直连其他端口）。
- **Q：监控整理开启 `apply` 时提示必须先试运行？**  
  A：这是安全防误删保护机制，需先以 `dry_run` 成功执行一次并核对计划后，再开启 `apply`。
- **Q：飞牛影视刷新失败？**  
  A：确认在「媒体库目标」中填写了飞牛完整地址与账号密码（支持自动登录获取签名 Token），并点击「拉取远端媒体库」选择有效库 GUID。
- **Q：多个网盘同步任务并行时出现账号掉线或 token 冲突？**  
  A：已内置跨进程令牌锁 `drive_account_token_locks`，高并发场景建议切换到 `cloudautostrm-mysql.compose.yaml` 以获得最佳锁并发性能。

---

## 7. 历史踩坑全复盘与六条防错发版红线

### 7.1 历次典型故障根因复盘（`v2.23.0`–`v2.34.0`）
| 故障类别 | 历史真实案例 | 根本原因 |
|---|---|---|
| **① 改局部漏全局** | 重构 `dl302_strm` 漏改 `ai_agent/tools.py`（14 处）与 `workflows/modules.py`；移除 Go `:9000/:9001` 漏改 `/api/health/probes`；删除旧内置插件文件漏清 DB 幽灵行（D-5）；删 Nginx `dl302_backend` 时漏留 `keepalive 32` | 删改前未做全仓影响面反查，漏看旁路观测/调度/配置与存量数据 |
| **② 凭记忆猜协议与符号** | 天翼分片上传 `EncryptionText`/`partInfo` 协议猜错报 `decrypt encryptionText failed`（`v2.28.0`）；夸克/UC 回收站端点 `/recover` 误写成 `/restore`（D-2）；跨模块常量 `DL2_DRIVE_SPECS` 误写为 `DL2_DRIVE_CONFIGS`；前端 `toast.success()` 误写为 `toast()` | 未先打开目标源码或权威协议实现核对，靠记忆落笔 |
| **③ 长驻进程状态与事务盲区** | 长驻进程缓存过期导致 `migrate._dst_exists()` 把已搬作品误判不存在（D-1）；`sa_inspect(db.get_bind())` 触发 SQLite 单连接隐式 `ROLLBACK` 回滚刚加密的 `UPDATE`（`v2.34.0`）；重启未先激活适配器致监控哑火（`v2.23.0`）；搬运后漏递归刷子目录缓存（`v2.28.4`） | 混淆临时单测态与长驻容器态，未考虑连接池/事务与缓存失效 |
| **④ 忽略真实边界与最小暴露** | 天翼 S3 预签名拒绝 `HEAD` 导致 307 跟随 403（D-3）；天翼 >1 GB 文件 `getFileDownloadUrl` 报 400 `FileTooLarge`（`v2.28.4`）；`flat` 同名冲突生成 `夸克/` 幽灵目录（`v2.29.0`）；`/api/dl2/resolve` 暴露内部 `account_name`（D-4） | 只测小文件与 `200`/`307` 表面成功，未覆盖 `HEAD`/大文件/冲突与脱敏 |
| **⑤ “伪绿 / 伪空”静默降级** | `/api/health/probes` 只看 `database` 导致有 2 个红叉仍报「全部健康」；`decrypt_secret()` 失败静默返空串，把 TMDB 密文主密钥不匹配伪装成「未配置」；`_dst_exists()` 异常吞错返 `False` | 用静默兜底掩盖真实异常，让故障潜伏至用户实操才暴露 |
| **⑥ 只测主路径漏测观测面** | 上线仅验 `/api/health` 与 `/dl2/` 播放，漏验 `/api/health/probes`、插件表与失败分支 | 发版验收清单缺观测面与负面场景覆盖 |

### 7.2 永久防复发六条硬红线（已落地门禁 + 操作规范）
1. **删改必做全仓反查 + 核对 6 大旁路**：涉及进程/端口/符号/参数/配置/内置插件/Nginx 变动，改动前后必须全仓 grep 并核对 ① `/api/health/probes` & `selfcheck`、② `ai_agent/tools.py`、③ `workflows/modules.py`、④ `task_scheduler`/`main.py` 与存量 DB 清理、⑤ 前端展示/汇总页、⑥ `Dockerfile`/`default`/文档。
2. **跨模块符号与外部协议先核后写 + 4 道静态门禁**：调用他处符号前必读原定义，对接网盘/外部 API 必对真实协议；改完必跑 `check_static_f823.py`、`check_error_catalog.py`、`check_cross_module_calls.py`、`check_swallow.py --baseline`。
3. **写前判断不盲信易失缓存，事务内复用会话连接**：存在性/权限/凭据校验走实时解析或明确三态；SQLAlchemy 元数据检查一律用 `db.connection()` 而非 `db.get_bind()`，事务内禁做网络 I/O；路径变动必递归刷新缓存。
4. **必测真实边界与脱敏**：媒体/网盘改动必须覆盖 `HEAD` + `Range`、>1 GB 大文件、同名冲突、URL 编码与最小信息暴露校验。
5. **严禁“伪绿 / 伪空”**：汇总状态必须由全部明细严格推导；解密失败、网络超时、上游报错严禁静默当成“未配置”或“不存在”，必须明确区分并透出真实原因。
6. **NAS 上线必验观测面**：每次通过 `scripts/deploy.sh <tag>` 发布后，除验证本次新功能与 `/api/health` 外，必须同步核对 **`/api/health/probes`** 各项与总状态自洽，以及改动触及的运维/前端接口。
