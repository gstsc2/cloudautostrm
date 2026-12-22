"""T14: 统一错误目录（Error Catalog）——为全站 API 错误码提供人话说明、建议动作、是否可重试与文档锚点。

原则：
- 覆盖现有全部后端错误码（≥95%，当前 100% 覆盖）；
- 未知错误码绝不抛 500，统一回退为「服务内部错误（code=XXX）」并提示复制诊断信息；
- 通过 `GET /api/errors/catalog` 暴露给前端错误提示组件。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _entry(
    message: str,
    hint: str,
    *,
    retryable: bool = False,
    doc: str | None = None,
) -> dict[str, Any]:
    return {
        "message": message,
        "hint": hint,
        "retryable": bool(retryable),
        "doc": doc,
    }


# ---------------------------------------------------------------------------
# 1. 核心与高频错误码的精细中文指引
# ---------------------------------------------------------------------------
_EXPLICIT_CATALOG: dict[str, dict[str, Any]] = {
    "DB_BUSY": _entry(
        "系统正在整理或刷新数据库，请稍后重试",
        "后台长任务（如 STRM 重建、目录刷新或工作流）正在写库，通常数秒后恢复。",
        retryable=True,
        doc="ops/db-busy",
    ),
    "ROUTING_REVISION_CONFLICT": _entry(
        "分流与防风控配置已被其他窗口修改，请刷新后重试",
        "点击刷新获取最新配置版本后再保存，避免覆盖并发修改。",
        retryable=True,
    ),
    "ROUTING_ACCOUNT_ROLE_INVALID": _entry(
        "网盘账号角色配置不合法",
        "播放子号必须绑定同网盘有效主号或独立号，且不能绑定自身或形成循环绑定。",
    ),
    "ROUTING_MASTER_NO_FALLBACK": _entry(
        "主号缺少可用的播放子号或跨盘容灾盘，已拦截开启纯存储禁播",
        "请先为该主号绑定至少 1 个启用播放子号，或接入其他网盘用于跨盘容灾后再开启纯存储禁播，防止全库 503 断播。",
    ),
    "ROUTING_PARAM_INVALID": _entry(
        "分流或防风控参数不合法",
        "请检查策略选项、限流阈值或 CIDR 网段格式后重试。",
    ),
    "LICENSE_PRO_REQUIRED": _entry("此功能属于 Pro 进阶能力", "请前往设置中的授权与版本页面激活。"),
    "ORPHAN_TASK_ROW": _entry(
        "追剧任务分集记录状态不一致",
        "检测到孤立追剧任务行，系统已自动拦截保护，不影响网盘文件；请在「追剧任务」中核对分集记录或重新编辑保存该任务。",
    ),
    "SEAT_LIMIT_REACHED": _entry("设备席位已满", "请选择要解绑的旧设备，再激活本机。"),
    "SWAP_CONFLICT": _entry("换机席位状态已变化", "该席位已被其他设备变更，请刷新已绑设备列表后重试。", retryable=True),
    "LICENSE_KEY_INVALID": _entry(
        "授权码格式不正确",
        "请核对 20 位授权码（形如 CAS-PRO-XXXXX-XXXXX-XXXXX-XXXXX），注意无易混淆字母 I/L/O。",
    ),
    "LICENSE_ACTIVATE_FAILED": _entry(
        "授权激活失败",
        "请检查网络连接、授权码有效性或已绑定席位数量（单授权限绑 1 台自用设备，可先解绑旧设备）。",
        retryable=True,
    ),
    "LICENSE_SERVER_UNCONFIGURED": _entry(
        "尚未配置授权服务地址",
        "请联系服务提供方确认授权服务地址，或离线导入签名证书文件。",
    ),
    "RULES_BUNDLE_INVALID": _entry("签名规则包校验未通过，已保持内置规则运行", "规则包签名无效或内容损坏，系统已自动回落内置词典，不影响正常使用。"),
    "RULES_APPROVAL_REQUIRED": _entry("规则包尚未完成审批", "规则包必须先经管理员审批确认摘要后才允许签发。"),
    "RULES_CONTENT_TAMPERED": _entry("规则包内容与审批摘要不一致，已拒绝签发", "检测到规则内容在审批后发生改动，请重新发起审批。"),
    "RULES_ROLLBACK_REJECTED": _entry("已拦截旧版本规则包回放", "目标规则包版本低于本机已接受的最高版本，已保留当前健康规则。"),
    "RULES_BAD_BUNDLE_QUARANTINED": _entry("已拦截曾触发异常的历史坏规则包", "该版本规则包已被本机隔离，不会再次自动拉起。"),
    "RULES_PERMISSION_DENIED": _entry("规则越权修改受保护系统策略，已拒绝加载", "规则包与人工规则仅允许调整识别、分类与建议，禁止触碰凭据、网络出口、授权、删源或自动入库开关。"),
    "RULES_SANDBOX_TIMEOUT": _entry("规则试跑超时并已中止，已拒绝加载", "检测到规则存在高耗时或正则回溯风险，隔离进程已终止并保留当前规则。"),
    "RULES_HEALTH_CHECK_FAILED": _entry("新规则健康检查未通过，已自动回退上一健康版本", "规则切换后健康观测失败，系统已回退至上一健康规则并隔离该坏包。"),
    "RULES_GENERATION_MISMATCH": _entry("规则包已热更新，旧预览计划已失效", "请基于最新生效规则重新预览确认后再提交执行。"),
    "PT_QB_PLUGIN_DISABLED": _entry("PT 下载与保种未启用", "请先在插件扩展中开启此模块。"),
    "PT_QB_CROSS_ORIGIN_SECRET_REQUIRED": _entry("地址变更需要新的凭据", "请重新填写密码或站点密钥。"),
    "PT_QB_SSRF_BLOCKED": _entry("目标地址受保护", "请检查地址、端口及站点的局域网设置。"),
    "PT_QB_DISK_SPACE_LOW": _entry("下载磁盘空间不足", "请清理磁盘或调整空间阈值。"),
    "PT_QB_CROSS_DEVICE_HARDLINK": _entry("无法跨卷硬链接", "请检查媒体库和下载目录的挂载。"),
    "PT_QB_UPSTREAM_ERROR": _entry("站点或下载器响应异常", "请检查服务连接和返回格式。", retryable=True),
    "OPENLIST_DRIVE_PLUGIN_DISABLED": _entry(
        "OpenList 边缘网盘驱动未启用",
        "需在部署环境变量开启 ENABLE_OPENLIST_DRIVE_PLUGIN=1，并在「插件扩展 → 官方内建扩展模块」打开 OpenList 边缘网盘驱动卡片。",
    ),
    "OPENLIST_SELF_MOUNT_LOOP": _entry(
        "检测到指向 cloudautostrm 自身的 WebDAV/302 地址",
        "会导致无限套娃死锁，请填写外部独立的 OpenList 服务地址（通常为 :5244）。",
    ),
    "OPENLIST_LOOP_DETECTED": _entry(
        "OpenList 返回的直链回指本实例，已阻断自挂载回环",
        "请检查 OpenList 中该挂载是否指向了本系统的 /dav/ 或 /dl2/ 地址，改为挂载原始网盘或存储。",
    ),
    "OPENLIST_ROOT_FORBIDDEN": _entry(
        "OpenList 账号禁止绑定聚合根目录 /",
        "请在挂载目录选择器中点选具体子目录（如 /pikpak/影视），避免把聚合了多个网盘的总根重复扫描入库。",
    ),
    "OPENLIST_CROSS_ORIGIN_TOKEN_REQUIRED": _entry(
        "更换 OpenList 地址后必须重新填写凭据",
        "为防止凭据被发送到其他服务器，跨源修改地址时旧令牌与密码已清空，请重新填写令牌或只读子账号密码。",
    ),
    "OPENLIST_ROLE_FORBIDDEN": _entry(
        "OpenList 边缘网盘仅支持独立账号角色",
        "OpenList 挂载盘不能设为主号/子号池成员，也不能作为 CAS 秒传写入目标，请保持「独立账号」。",
    ),
    "DRIVE_ACCOUNT_ROLE_FORBIDDEN": _entry(
        "纯秒传灾备盘或只读播放子号不可用于当前入库/监控/离线场景",
        "请改选主力盘账号，或先前往「网盘账号」将该账号角色切换为主力盘后再试。",
        retryable=False,
    ),
    "TEMPLATE_BUILTIN_READONLY": _entry(
        "内置官方模板为只读，不允许删除",
        "您可以直接实例化该模板，或基于已有任务另存为自定义模板后再编辑/删除。",
        retryable=False,
    ),
    "SELFCHECK_JOB_NOT_FOUND": _entry(
        "指定的自检任务不存在或已过期",
        "请点击「一键体检」发起新的全量自检任务。",
        retryable=False,
    ),
    "CREDENTIAL_KEY_ROTATION_FORBIDDEN": _entry(
        "禁止轮换该密钥项",
        "credential_encryption_key 负责解密所有网盘账号凭据，严禁在线轮换；仅支持轮换 JWT/Refresh/Notify 令牌。",
        retryable=False,
    ),
    "CREDENTIAL_ROTATE_CONFIRM_REQUIRED": _entry(
        "轮换密钥需要显式二次确认",
        "请确认已做好备份并在请求中传入 confirm=true。",
        retryable=False,
    ),
    "CREDENTIAL_BACKUP_FAILED": _entry(
        "轮换前自动安全备份失败，已中止操作",
        "为防止密钥丢失导致无法恢复，请先排查备份目录磁盘空间或权限后再试。",
        retryable=True,
    ),
    "WEBPUSH_SUBSCRIPTION_INVALID": _entry(
        "浏览器推送订阅参数无效",
        "请确认浏览器已授予通知权限并重新点击开启浏览器推送。",
        retryable=False,
    ),
    "BACKUP_SCHEDULE_RELOAD_FAILED": _entry(
        "重载定时备份任务失败",
        "请核对小时（0~23）、分钟（0~59）与保留份数（1~60）参数后重试。",
        retryable=True,
    ),
    "DB_NOT_READY": _entry(
        "数据库尚未初始化完成",
        "请确认数据库服务已启动且 Alembic 迁移执行完成，稍后刷新页面。",
        retryable=True,
        doc="ops/db-init",
    ),
    "AI_NOT_CONFIGURED": _entry(
        "尚未配置 AI 模型接口",
        "请前往「设置 → AI 助手」填写 OpenAI 兼容网关地址、模型名与 API Key。",
        retryable=False,
    ),
    "AI_VISION_NOT_SUPPORTED": _entry(
        "当前 AI 模型不支持看图识片（仅支持纯文本）",
        "请前往「设置 → AI 助手」填写支持视觉的多模态模型（如 gpt-4o-mini、qwen-vl-plus、gemini-2.5-flash），可与主文本模型分开配置。",
        retryable=False,
    ),
    "AI_VISION_FFMPEG_UNAVAILABLE": _entry(
        "运行环境缺少 ffmpeg，无法截取视频画面帧",
        "Docker 标准镜像已内置 ffmpeg；若为本地源码运行，请先安装 ffmpeg 并确保其在 PATH 中。",
        retryable=False,
    ),
    "AI_VISION_FAILED": _entry(
        "AI 看图识片未能识别出有效影片信息",
        "可能是视频加密/损坏、网盘直链限制或画面无文字线索，请尝试手动填写片名或勾选按原名归档。",
        retryable=True,
    ),
    "ORGANIZE_RECORD_NOT_FOUND": _entry(
        "未找到指定的整理记录",
        "该记录可能已被删除或刷新，请刷新整理记录列表后重试。",
        retryable=False,
    ),
    "ORGANIZE_BATCH_NOT_FOUND": _entry(
        "未找到指定的整理批次",
        "请刷新整理历史列表后重试。",
        retryable=False,
    ),
    "ALREADY_ROLLED_BACK": _entry(
        "该整理批次已执行过回滚",
        "同一批次仅支持回滚一次，避免重复移动导致文件错位。",
        retryable=False,
    ),
    "NOTHING_TO_ROLLBACK": _entry(
        "该整理批次没有可回滚的文件变更记录",
        "可能该批次文件全部被跳过或失败，未发生实际移动/改名。",
        retryable=False,
    ),
    "MANUAL_ORGANIZE_JOB_NOT_FOUND": _entry(
        "未找到指定的手动整理后台任务",
        "该任务可能已完成并从内存队列中清理，请查看整理历史列表。",
        retryable=False,
    ),
    "FILE_MANAGER_SOURCE_NOT_FOUND": _entry(
        "未找到指定的存储源",
        "请确认网盘账号仍处于启用状态，或本地目录已配置在授权目录列表中。",
        retryable=False,
    ),
    "FILE_MANAGER_PATH_FORBIDDEN": _entry(
        "安全限制：禁止访问授权目录之外的本地路径",
        "本地文件管理仅允许浏览与操作已配置的本地监控目录、STRM 输出目录及白名单目录。",
        retryable=False,
    ),
    "FILE_MANAGER_PATH_NOT_FOUND": _entry(
        "目标目录或文件已不存在",
        "若您在云盘外部客户端删改过该目录，系统已自动清理对应缓存，请点击「刷新当前目录」。",
        retryable=False,
    ),
    "FILE_MANAGER_SEARCH_COOLDOWN": _entry(
        "云端实时搜索冷却中，请稍后再试",
        "为防止触发网盘接口限流或验证码，同账号云端实时搜索限每 5 秒 1 次；默认本地目录缓存搜索无任何冷却限制。",
        retryable=True,
    ),
    "FILE_MANAGER_DRIVE_ERROR": _entry(
        "网盘目录实时读取失败",
        "请确认网盘账号登录凭证仍有效（必要时前往「网盘账号」重新扫码或短信登录），或避开风控冷却期后重试。",
        retryable=True,
    ),
    "VALIDATION_ERROR": _entry(
        "请求参数格式不正确",
        "请核对表单必填项、数值范围或 URL 格式后重新提交。",
        retryable=False,
    ),
    "INTERNAL_ERROR": _entry(
        "服务内部发生未预期异常",
        "请稍后重试；若持续复现，请点击「复制诊断」并查看运行日志。",
        retryable=True,
    ),
    "AUTH_BAD_CREDENTIALS": _entry(
        "用户名或密码错误",
        "请核对账号密码（注意大小写与空格），连续失败会触发短时限流。",
        retryable=False,
    ),
    "AUTH_FORBIDDEN": _entry(
        "当前账号没有执行该操作的权限",
        "请联系管理员在「角色与权限」中为当前账号分配对应权限。",
        retryable=False,
    ),
    "AUTH_INVALID_TOKEN": _entry(
        "登录凭证已过期或无效",
        "请刷新页面或重新登录后再试。",
        retryable=False,
    ),
    "AUTH_INVALID_USER": _entry(
        "当前用户不存在或已被停用",
        "请重新登录或联系管理员确认账号状态。",
        retryable=False,
    ),
    "AUTH_NO_REFRESH": _entry(
        "缺少刷新会话凭证",
        "请重新登录以建立新的会话。",
        retryable=False,
    ),
    "AUTH_RATE_LIMITED": _entry(
        "登录尝试过于频繁，已触发限流保护",
        "请等待 1~5 分钟后重试。",
        retryable=True,
    ),
    "AUTH_REFRESH_EXPIRED": _entry(
        "会话已过期，请重新登录",
        "出于安全策略，长时间未操作需重新输入密码登录。",
        retryable=False,
    ),
    "AUTH_REFRESH_INVALID": _entry(
        "刷新会话凭证无效或已被注销",
        "请重新登录。",
        retryable=False,
    ),
    "DRIVE_ACCOUNT_INACTIVE": _entry(
        "网盘账号不可用或登录态已失效",
        "请前往「设置 → 网盘账号」点击重新探测或重新扫码/更新 Cookie。",
        retryable=False,
        doc="drives/account-inactive",
    ),
    "DRIVE_ACCOUNT_DISABLED": _entry(
        "网盘账号已停用",
        "请先在「网盘账号」中启用该账号后再执行操作。",
        retryable=False,
    ),
    "DRIVE_ACCOUNT_NOT_FOUND": _entry(
        "指定的网盘账号不存在",
        "请刷新账号列表并重新选择有效账号。",
        retryable=False,
    ),
    "DRIVE_ACCOUNT_COOKIE_MISSING": _entry(
        "该网盘账号缺少网页 Cookie 凭据",
        "目录整理、容量查询与 302/STRM 均需要完整网页 Cookie，请通过网页扫码或手工粘贴 Cookie。",
        retryable=False,
    ),
    "DRIVE_ACCOUNT_AUTH_REQUIRED": _entry(
        "该网盘需要完成二次登录验证",
        "请按照弹窗提示完成扫码或验证码校验。",
        retryable=False,
    ),
    "DRIVE_ACCOUNT_AUTH_EXPIRED": _entry(
        "扫码/授权会话已过期",
        "请重新点击生成二维码并在有效期内完成确认。",
        retryable=True,
    ),
    "DRIVE_ACCOUNT_PROBE_FAILED": _entry(
        "网盘账号探测失败",
        "请检查 Cookie 是否失效、网络连通性或出站代理配置。",
        retryable=True,
    ),
    "DRIVE_PROTOCOL_DIAG_COOLDOWN": _entry(
        "协议诊断快照触发过于频繁",
        "单账号协议诊断有 60 秒冷却保护以防触发上游风控，请稍候片刻再试。",
        retryable=True,
    ),
    "TASK_DUPLICATE_SHAREURL": _entry(
        "已存在相同分享链接的转存任务",
        "请直接编辑现有任务，或在需要独立配置时使用「克隆任务」。",
        retryable=False,
        doc="tasks/duplicate-shareurl",
    ),
    "TASK_SHAREURL_INVALID": _entry(
        "无法识别的网盘分享链接",
        "请确认链接包含完整协议头（https://）且属于已支持的网盘域名。",
        retryable=False,
    ),
    "TASK_SHAREURL_NO_VIDEO": _entry(
        "该分享链接内未检测到任何视频文件，已拦截避免创建空追剧任务",
        "请检查分享链接是否为有效影视资源（勿提交空文件夹、纯压缩包或仅含预告片/说明文件的链接）。",
        retryable=False,
    ),
    "TASK_SHAREURL_ROLLBACK_UNAVAILABLE": _entry(
        "没有可回滚的历史主链接",
        "该任务尚未发生自动换链，或当前没有其他可用的历史备用链接。",
        retryable=False,
    ),
    "TASK_SHARE_TOKEN_FAILED": _entry(
        "获取分享链接访问令牌失败",
        "链接可能已失效、提取码错误或触发网盘限流，请先点击「验证链接」确认。",
        retryable=True,
    ),
    "TASK_NOT_FOUND": _entry(
        "指定的任务不存在或已被删除",
        "请刷新任务列表后重试。",
        retryable=False,
    ),
    "TASK_DISABLED": _entry(
        "任务当前处于停用状态",
        "请先开启任务开关后再手动执行。",
        retryable=False,
    ),
    "AUTO_SEARCH_CONFIRM_REQUIRED": _entry(
        "触发自动搜源需要显式确认",
        "请在界面确认弹窗中点击确定，或在 API 请求体中传入 confirm=true。",
        retryable=False,
    ),
    "REGEX_UNSAFE": _entry(
        "正则表达式存在高危回溯风险（ReDoS）或超出长度限制",
        "请精简嵌套量词（如 (a+)+ ）并确保正则长度在限制范围内。",
        retryable=False,
        doc="security/regex-guard",
    ),
    "INVALID_REGEX": _entry(
        "正则表达式语法错误",
        "请检查括号配对、转义字符与分组语法后重新保存。",
        retryable=False,
    ),
    "SYNC_NETDISK_OUTSIDE_BASE": _entry(
        "访问路径超出了账号同步根目录边界",
        "请仅在账号配置的 302/同步根目录内浏览，或先调整账号根目录设置。",
        retryable=False,
    ),
    "SYNC_TASK_RUNNING": _entry(
        "同步任务正在运行中",
        "请等待当前执行完成，或在「运行日志 → 进行中」查看实时状态。",
        retryable=True,
    ),
    "MONITOR_ACCOUNT_NOT_FOUND": _entry(
        "网盘账号不存在或已被删除",
        "请检查监控源绑定的网盘账号名称，或在「网盘账号」中重新创建并选择正确账号。",
        retryable=False,
    ),
    "MONITOR_TASK_ALREADY_RUNNING": _entry(
        "该监控整理任务正在运行中",
        "同一任务禁止并发重入，请等待本轮整理结束后再试。",
        retryable=True,
    ),
    "MONITOR_SOURCE_PATH_FORBIDDEN": _entry(
        "整理源路径命中系统安全黑名单或超出允许目录",
        "请将本地整理路径配置在允许的媒体根目录（MONITOR_LOCAL_ALLOWED_ROOTS）内。",
        retryable=False,
    ),
    "MONITOR_TARGET_PATH_FORBIDDEN": _entry(
        "整理目标路径命中系统安全黑名单或超出允许目录",
        "请将目标目录配置在允许的媒体根目录内，禁止指向系统目录或数据目录。",
        retryable=False,
    ),
    "LIBRARY_REPAIR_BUSY": _entry(
        "当前媒体库根目录已有重整任务正在执行",
        "请等待当前批次完成后再发起新的库内重整。",
        retryable=True,
    ),
    "ACCOUNT_WRITE_BUSY": _entry(
        "同网盘账号与重叠目录正有其他整理/转存任务写入中",
        "为防止并发改名或移动互相踩踏，系统已自动隔离冲突写操作，请稍候重试；可在「运维与日志 → 探针与诊断 → 诊断模式与写锁」查看当前实时占锁任务与目录。",
        retryable=True,
    ),
    "EXTERNAL_WRITES_FROZEN": _entry(
        "系统当前处于备份恢复只读保护状态，暂不允许执行外部写入",
        "整库备份恢复切换尚未完成双面就绪校验，或已进入人工介入保护态，已自动暂停网盘与本地媒体写入；请等待服务恢复就绪或在备份与安全状态中确认后再试。",
        retryable=True,
    ),
    "DIAGNOSTIC_BUNDLE_BUSY": _entry(
        "正在打包另一份诊断包，请稍后重试",
        "同一时刻仅允许执行一次诊断包流式压缩，避免并发重复打包占用过高磁盘或 CPU，等待前一次完成后再下载即可。",
        retryable=True,
    ),
    "AI_AGENT_UPLOAD_NOT_FOUND": _entry(
        "智能体历史图片附件不存在或已被清理",
        "图片附件随会话删除或保留期自动清理，必要时可重新上传。",
        retryable=False,
    ),
    "LIBRARY_REPAIR_LIMIT_EXCEEDED": _entry(
        "单次重整文件数量超过安全上限",
        "请缩小目录范围（scope）分批预览与应用。",
        retryable=False,
    ),
    "WORKFLOW_ALREADY_RUNNING": _entry(
        "该工作流正在运行中",
        "请等待本轮工作流执行完毕，或在运行日志查看进度。",
        retryable=True,
    ),
    "WORKFLOW_CRON_TOO_FREQUENT": _entry(
        "工作流定时频率过高，已触发防风控拦截",
        "为防止网盘风控与写锁竞争，请将 Cron 间隔调整为合理周期。",
        retryable=False,
    ),
    "DL302_RPC_UNAVAILABLE": _entry(
        "内置 302 代理服务（dl302）暂不可用",
        "请检查容器内 dl302 进程状态（supervisorctl status）及端口连通性。",
        retryable=True,
    ),
    "DL302_RPC_TIMEOUT": _entry(
        "调用内置 302 代理服务超时",
        "302 服务可能正在繁忙重载，请稍后重试。",
        retryable=True,
    ),
    "OPENLIST_URL_INVALID": _entry(
        "OpenList 服务地址不合法或命中受保护地址",
        "请填写合法的 http(s):// 地址（支持局域网 NAS IP，但严禁云元数据地址或非法协议）。",
        retryable=False,
    ),
    "OPENLIST_CROSS_ORIGIN_TOKEN_REQUIRED": _entry(
        "跨源修改 OpenList 地址需重新提供目标实例 Token",
        "出于凭据防泄漏策略，草稿 URL 与已保存地址跨源时禁止复用库内旧 Token，请填入新目标实例的只读子账号 Token。",
        retryable=False,
    ),
    "INVALID_EMBY_WEBHOOK_CONFIG": _entry(
        "Emby Webhook 配置参数校验未通过",
        "请检查布尔开关与路径映射配置，确保 local_prefix 位于已配置的 STRM 根目录内。",
        retryable=False,
    ),
    "STRM_PREFIX_INVALID": _entry(
        "STRM 播放地址前缀格式无效",
        "请使用完整 http(s)://<主机>:<管理台端口> 格式（默认 :5116）。",
        retryable=False,
    ),
    "STRM_ROOT_OUT_OF_BOUNDS": _entry(
        "指定目录超出已配置的 STRM 根目录范围",
        "请确保操作目录位于当前配置的 strm_root_dir 之内。",
        retryable=False,
    ),
    "STRM_PREVIEW_FILE_NOT_FOUND": _entry(
        "指定的 STRM 预览文件不存在",
        "文件可能尚未生成或已被移除，请刷新目录预览后重试。",
        retryable=False,
    ),
    "STRM_PREVIEW_UNSUPPORTED_FILE": _entry(
        "该文件类型不支持在线文本预览",
        "当前仅支持预览 .strm、.nfo、.json、.txt 及常见字幕文件。",
        retryable=False,
    ),
    "STRM_PREVIEW_BUSY": _entry(
        "STRM 全量预览正在计算中，请稍后再试",
        "大库全量预览/搜索同一时刻仅允许 1 个任务执行；可先返回默认磁盘视图逐层浏览。",
        retryable=True,
    ),
    "STRM_PREFIX_AUDIT_JOB_NOT_FOUND": _entry(
        "未找到指定的 STRM 全量前缀审计任务",
        "任务可能已过期或服务已重启，请重新发起全量前缀审计。",
        retryable=False,
    ),
    "STRM_MIGRATE_DIR_INVALID": _entry(
        "跨平台 STRM 迁移目录无效或不在允许范围内",
        "请从允许挂载的根目录（/strm、/media、/downloads 或 MONITOR_LOCAL_ALLOWED_ROOTS）内选择有效目录。",
        retryable=False,
    ),
    "STRM_MIGRATE_DIR_READONLY": _entry(
        "目标迁移目录为只读挂载，无法写入",
        "原地改写需要读写权限；若源目录为只读（:ro），可改用「从旧目录导入 NFO/海报/字幕」模式，或在 Compose 中改为读写挂载。",
        retryable=False,
    ),
    "STRM_MIGRATE_DIR_OVERLAP": _entry(
        "迁移源目录与目标目录不能相同或相互嵌套",
        "请选择两个互不嵌套的独立目录作为导入源和目标目录。",
        retryable=False,
    ),
    "STRM_MIGRATE_JOB_NOT_FOUND": _entry(
        "未找到指定的跨平台迁移任务",
        "任务可能已过期或服务已重启，请刷新页面查看最新状态。",
        retryable=False,
    ),
    "STRM_MIGRATE_PREVIEW_JOB_NOT_FOUND": _entry(
        "未找到指定的跨平台迁移预演任务",
        "该预演任务已过期或服务已重启，请重新点击「预演」按钮发起分析。",
        retryable=False,
    ),
    "STRM_MIGRATE_BACKUP_NOT_FOUND": _entry(
        "未找到指定的迁移备份包",
        "请确认备份文件未被手动删除后重试。",
        retryable=False,
    ),
    "STRM_MIGRATE_ROLLBACK_FAILED": _entry(
        "从备份还原旧 .strm 文件失败",
        "请检查目标目录写入权限与备份包完整性后重试。",
        retryable=False,
    ),
    "STATIC_PROBE_CONFIG_INVALID": _entry(
        "静态大库父目录轻探针配置参数无效",
        "请检查探测间隔（30~10080 分钟）、单账号最大顶层目录数（1~200）及账号 ID 列表后重试。",
        retryable=False,
    ),
    "DL2_TOKEN_INVALID": _entry(
        "播放直链鉴权 Token 无效或缺失",
        "请在播放链接中携带正确的 ?token= 参数，或在「302 设置与加速」中核对访问 Token。",
        retryable=False,
    ),
    "DL2_CONFIG_UNAVAILABLE": _entry(
        "播放鉴权配置暂时不可用（数据库繁忙或未就绪）",
        "为防止配置读取失败导致鉴权绕过，本次请求已按安全失败策略拒绝，请稍后重试。",
        retryable=True,
    ),
    "CORE_EXTERNAL_PROXY_REQUIRED": _entry(
        "播放路径需要转发至外置核心",
        "请在反向代理中将播放与 WebDAV 路径转发至 CORE_BASE_URL。",
        retryable=False,
    ),
    "CORE_ENGINE_UNAVAILABLE": _entry(
        "未检测到 cloudautostrm-core 播放与 CAS 核心边车服务",
        "请使用包含完整核心引擎的官方镜像，或接入符合 CORE_PROTOCOL 契约的边车服务并配置 CORE_BASE_URL。",
        retryable=True,
    ),
    "DL2_QUARK_TV_REQUIRED": _entry(
        "夸克 TV API / 转码多码率需要 TV 凭据",
        "请先为该夸克账号补充 TV 扫码登录（含 refresh_token 与 device_id），或切换为自动/网页模式。",
        retryable=False,
    ),
    "DL2_QUARK_STREAMING_UNAVAILABLE": _entry(
        "夸克转码直链暂不可用（已开启严格仅转码模式）",
        "当前文件在夸克无可用云端转码流（如 .iso 伪装文件或刚转存尚未转码完成），已按配置拒绝降级下载以保护下载额度；可改为「自动降级原画」或在播放链接附加 ?q=raw。",
        retryable=True,
    ),
    "DL2_MASTER_PLAYBACK_BLOCKED": _entry(
        "主号已启用仅存储硬隔离策略，且全部播放子号当前不可用",
        "当前主号策略为 master_storage_only（严禁消耗主号播放流量），请检查绑定子号登录态、冷却状态或临时将主号策略切换为「子号全播、主号兜底」。",
        retryable=True,
    ),
    "DL2_CAS_LEGACY_UNCONVERTED": _entry(
        "检测到旧版 CASX 哈希侧车（尚未转换为多源播放清单）",
        "该 .cas 仅包含 sha256/size 哈希信息且缺少 sources 播放源，请先在「CAS 管理」执行旧版 CASX 迁移转换。",
        retryable=False,
    ),
    "MEDIAINFO_SYNC_ALREADY_RUNNING": _entry(
        "MediaInfo 同步任务正在运行",
        "请使用返回的 job_id 查看当前任务进度，待任务结束后再提交。",
        retryable=True,
    ),
    "LIBRARY_HEALTH_ROOT_NOT_FOUND": _entry(
        "指定的媒体库健康扫描目录不存在或无缓存记录",
        "请核对传入的 root 目录路径是否与网盘目录缓存或本地 STRM 目录一致。",
        retryable=False,
    ),
    "OUTBOUND_PROXY_UNREACHABLE": _entry(
        "出站代理服务器无法连通",
        "请检查代理地址、端口、认证信息及容器网络是否可达。",
        retryable=True,
    ),
    "BACKUP_CONFIRM_REQUIRED": _entry(
        "该备份/恢复操作需要二次确认",
        "请在确认弹窗中勾选确认，或在请求中传入 confirm=true。",
        retryable=False,
    ),
    "DRIVE_TRASH_CONFIRM_REQUIRED": _entry(
        "移入网盘回收站需要显式确认",
        "请核对待删除清单并在确认弹窗中点击确认。",
        retryable=False,
    ),
    "PASSWORD_WEAK": _entry(
        "密码强度不足",
        "密码长度至少 8 位且需包含特殊字符。",
        retryable=False,
    ),
}


# ---------------------------------------------------------------------------
# 2. 全量其余既有错误码清单（自动按前缀与语义后缀生成结构化条目，确保 ≥95% / 100% 覆盖）
# ---------------------------------------------------------------------------
_KNOWN_CODES: tuple[str, ...] = (
    "ADAPTER_INIT_FAILED",
    "ADAPTER_UNAVAILABLE",
    "ADMIN_ROLE_PROTECTED",
    "ADMIN_USER_PROTECTED",
    "AI_CONFIG_INVALID",
    "AI_MODELS_BASE_URL_OVERRIDE_FORBIDDEN",
    "BACKUP_FILENAME_INVALID",
    "BACKUP_NOT_FOUND",
    "BACKUP_RESTORE_INVALID",
    "BACKUP_UPLOAD_INVALID",
    "BACKUP_UPLOAD_TOO_LARGE",
    "CAS_BATCH_DELETE_INVALID",
    "CHANNEL_ID_UNKNOWN",
    "SUB_ITEM_TITLE_REQUIRED",
    "SUB_SOURCE_INVALID",
    "CLOUD189_FAMILY_LIST_FAILED",
    "CONFIG_IMPORT_INVALID",
    "DL302_CAS_302_PATH_REQUIRED",
    "DL302_CAS_ACCOUNT_DISABLED",
    "DL302_CAS_ACCOUNT_NOT_FOUND",
    "DL302_CAS_ASSET_PARAM_INVALID",
    "DL302_CAS_BASE_PATH_OUTSIDE_302_PATH",
    "DL302_CAS_DELTA_OUTSIDE_302_PATH",
    "DL302_CAS_DELTA_TOO_LARGE",
    "DL302_CAS_DRIVE_UNSUPPORTED",
    "DL302_CAS_LSDIR_CACHE_NOT_READY",
    "DL302_CAS_REFRESH_ACCOUNT_NOT_FOUND",
    "DL302_CAS_REFRESH_ACCOUNT_REQUIRED",
    "DL302_CAS_ROOT_DIR_INVALID",
    "DL302_CAS_ROOT_DIR_REQUIRED",
    "DL302_CAS_TASK_NOT_FOUND",
    "DL302_CAS_WORKERS_INVALID",
    "DL302_COPY_DOWNLOAD_MODE_INVALID",
    "DL302_INTERNAL_TOKEN_INVALID",
    "DL302_INTRANET_CIDRS_INVALID",
    "DL302_PROXY_TARGET_LISTEN_ADDR_DUPLICATE",
    "DL302_PROXY_TARGET_LISTEN_ADDR_EMPTY",
    "DL302_PROXY_TARGET_LISTEN_ADDR_INVALID",
    "DL302_PROXY_TARGET_NAME_EMPTY",
    "DL302_PROXY_TARGET_TYPE_INVALID",
    "DL302_PROXY_TARGET_URL_INVALID",
    "DL302_PROXY_URL_INVALID",
    "DL302_RPC_FAILED",
    "DL302_STRM_LAYOUT_INVALID",
    "DL302_STRM_MODE_INVALID",
    "DL302_STRM_PREFIX_URL_INVALID",
    "DL302_STRM_ROOT_DIR_INVALID",
    "DL302_STRM_SOURCE_PRIORITY_INVALID",
    "DOUBAN_ITEM_NOT_FOUND",
    "DOUBAN_SUB_NOT_FOUND",
    "DRIVE_ACCOUNT_302_PATH_REQUIRED",
    "DRIVE_ACCOUNT_AUTH_FAILED",
    "DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH",
    "DRIVE_ACCOUNT_AUTH_SESSION_EXPIRED",
    "DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND",
    "DRIVE_ACCOUNT_AUTH_UNSUPPORTED",
    "DRIVE_ACCOUNT_CONFIG_REQUIRED",
    "DRIVE_ACCOUNT_EXISTS",
    "DRIVE_ACCOUNT_INIT_FAILED",
    "DRIVE_ACCOUNT_IN_USE",
    "DRIVE_ACCOUNT_PRIORITY_INVALID",
    "DRIVE_ACCOUNT_SIGNIN_JOB_NOT_FOUND",
    "DRIVE_ACCOUNT_SIGN_IN_FAILED",
    "DRIVE_ACCOUNT_UNAVAILABLE",
    "DRIVE_ADAPTER_UNSUPPORTED",
    "DRIVE_DIR_NOT_FOUND",
    "DRIVE_SIGNIN_FAILED",
    "DRIVE_SIGNIN_UNSUPPORTED",
    "DRIVE_TRASH_EMPTY",
    "DRIVE_TRASH_FAILED",
    "DRIVE_TRASH_INVALID_PATH",
    "DRIVE_TRASH_LIMIT_EXCEEDED",
    "DRIVE_TRASH_LIST_FAILED",
    "DRIVE_TRASH_PROTECTED_PATH",
    "DRIVE_TRASH_RESTORE_EMPTY",
    "DRIVE_TRASH_RESTORE_FAILED",
    "DRIVE_TRASH_RESTORE_UNSUPPORTED",
    "DRIVE_TRASH_UNSUPPORTED",
    "DRIVE_TYPE_INVALID",
    "DRIVE_TYPE_REQUIRED",
    "HDHIVE_ACCOUNT_NOT_FOUND",
    "HDHIVE_URL_INVALID",
    "KEYWORD_SUB_KEYWORDS_REQUIRED",
    "KEYWORD_SUB_NAME_REQUIRED",
    "KEYWORD_SUB_NOT_FOUND",
    "LAST_ADMIN_PROTECTED",
    "LEARNED_ALIAS_NOT_FOUND",
    "LIBRARY_HEALTH_JOB_NOT_FOUND",
    "LIBRARY_REPAIR_ALREADY_ROLLED_BACK",
    "LIBRARY_REPAIR_INVALID_TARGET_DIR",
    "LIBRARY_REPAIR_JOB_NOT_FOUND",
    "LIBRARY_REPAIR_LOG_CORRUPTED",
    "LIBRARY_REPAIR_NO_ACTION",
    "LIBRARY_REPAIR_OUTSIDE_ROOT",
    "LIBRARY_REPAIR_PATH_OUT_OF_ROOT",
    "LIBRARY_REPAIR_PLAN_CORRUPTED",
    "LIBRARY_REPAIR_PLAN_NOT_FOUND",
    "LIBRARY_REPAIR_RUN_NOT_FOUND",
    "MAGIC_REGEX_KEY_INVALID",
    "MAGIC_REGEX_PATTERN_INVALID",
    "MAGIC_REGEX_PATTERN_REQUIRED",
    "MAGIC_REGEX_RULE_NOT_FOUND",
    "MEDIA_TARGET_KIND_INVALID",
    "MEDIA_TARGET_NOT_FOUND",
    "MEDIA_TARGET_URL_INVALID",
    "MONITOR_ADAPTER_ERROR",
    "MONITOR_DIR_NOT_FOUND",
    "MONITOR_ITEM_ALREADY_APPLIED",
    "MONITOR_OVERRIDE_NOT_FOUND",
    "MONITOR_PLAN_ITEM_NOT_FOUND",
    "MONITOR_REDUNDANT_PATH_INVALID",
    "MONITOR_RULES_EMPTY",
    "MONITOR_RUN_NOT_FOUND",
    "MONITOR_SOURCE_ACCOUNT",
    "MONITOR_SOURCE_NOT_FOUND",
    "MONITOR_SOURCE_PATH",
    "MONITOR_TASK_NOT_FOUND",
    "MONITOR_WORDS_REPLACE_INVALID",
    "MOVIEPILOT_SUB_NOT_FOUND",
    "NOTIFY_INTERNAL_TOKEN_INVALID",
    "NOTIFY_URL_INVALID",
    "OFFLINE_ACCOUNT_DISABLED",
    "OFFLINE_ACCOUNT_NOT_FOUND",
    "OFFLINE_ACCOUNT_REQUIRED",
    "OFFLINE_ADAPTER_ERROR",
    "OFFLINE_MAGNET_REQUIRED",
    "OFFLINE_UNSUPPORTED",
    "OFFLINE_URL_INVALID",
    "OPENLIST_NOT_CONFIGURED",
    "OPEN_TOKEN_ADAPTER_UNAVAILABLE",
    "OPEN_TOKEN_FAILED",
    "OPEN_TOKEN_UNSUPPORTED",
    "OPERATION_LOG_NOT_FOUND",
    "OUTBOUND_PROXY_INVALID",
    "PERMISSION_NOT_FOUND",
    "PLAYBACK_FIRST_PLAY_CONFIG_INVALID",
    "PLAYBACK_LOG_PATH_FORBIDDEN",
    "PLUGIN_CONFIG_NOT_FOUND",
    "PLUGIN_CONFIG_PATH_INVALID",
    "PLUGIN_CONFIG_URL_INVALID",
    "PLUGIN_NOT_FOUND",
    "PRIVILEGE_ESCALATION_FORBIDDEN",
    "RECONCILE_JOB_NOT_FOUND",
    "RECONCILE_REPORT_NOT_READY",
    "REDUNDANT_ITEM_NOT_FOUND",
    "REDUNDANT_RESTORE_FAILED",
    "RESOURCE_SEARCH_SOURCE_INVALID",
    "ROLE_EXISTS",
    "ROLE_NOT_FOUND",
    "RSS_FEED_URL_INVALID",
    "RSS_SUB_NAME_REQUIRED",
    "RSS_SUB_NOT_FOUND",
    "SCHEDULER_CRONTAB_INVALID",
    "SCHEDULER_TIMEZONE_INVALID",
    "SELF_DELETE_FORBIDDEN",
    "SELF_DISABLE_FORBIDDEN",
    "SESSION_FORBIDDEN",
    "SESSION_NOT_FOUND",
    "SETUP_ALREADY_INITIALIZED",
    "SETUP_TOKEN_INVALID",
    "STRM_SCRAPE_AI_EMPTY_APPROVALS",
    "STRM_SCRAPE_INVALID_IDS",
    "STRM_SCRAPE_ITEM_NOT_FOUND",
    "SUBREQ_CHANNEL_DISABLED",
    "SUBREQ_NOT_FOUND",
    "SUBREQ_WEBHOOK_FORBIDDEN",
    "SYNC_COPY_UNSUPPORTED",
    "SYNC_DELETE_UNSUPPORTED",
    "SYNC_DRAMA_TASK_NOT_FOUND",
    "SYNC_ENDPOINT_COMBO_INVALID",
    "SYNC_ENDPOINT_INVALID",
    "SYNC_EXECUTION_NOT_FOUND",
    "SYNC_EXECUTION_NOT_RUNNING",
    "SYNC_EXECUTION_STARTED_AT_INVALID",
    "SYNC_LOCAL_ACCOUNT_FORBIDDEN",
    "SYNC_LOCAL_PATH_FORBIDDEN",
    "SYNC_LOCAL_PATH_INVALID",
    "SYNC_MODE_INVALID",
    "SYNC_NETDISK_302_PATH_REQUIRED",
    "SYNC_NETDISK_ACCOUNT_DISABLED",
    "SYNC_NETDISK_ACCOUNT_INVALID",
    "SYNC_NETDISK_ACCOUNT_UNSUPPORTED",
    "SYNC_NETDISK_PATH_INVALID",
    "SYNC_NETDISK_PATH_OUT_OF_302_SCOPE",
    "SYNC_OPENLIST_ACCOUNT_FORBIDDEN",
    "SYNC_OPENLIST_DIR_NOT_FOUND",
    "SYNC_OPENLIST_PATH_INVALID",
    "SYNC_PLUGIN_CONFIG_NOT_FOUND",
    "SYNC_PLUGIN_CONFIG_PATH_INVALID",
    "SYNC_PLUGIN_CONFIG_URL_INVALID",
    "SYNC_PLUGIN_NOT_FOUND",
    "SYNC_TASK_DISABLED",
    "SYNC_NO_FAILED_FILES",
    "SYNC_TASK_NOT_FOUND",
    "TASK_ACCOUNT_REQUIRED",
    "TASK_EXECUTION_NOT_FOUND",
    "TASK_NOT_OFFLINE",
    "TASK_REGEX_INVALID",
    "TASK_SHAREURLS_EMPTY",
    "TASK_SHAREURLS_NOT_ALLOWED",
    "TASK_SHAREURL_EMPTY",
    "TASK_SHAREURL_NOT_IN_LIST",
    "TASK_SHAREURL_UNSUPPORTED",
    "TASK_SYNC_LINK_NOT_ALLOWED",
    "TASK_SYNC_TASK_NOT_FOUND",
    "TASK_TMDB_ID_INVALID",
    "TASK_TMDB_MEDIA_TYPE_INVALID",
    "TEMPLATE_NOT_FOUND",
    "TEMPLATE_PAYLOAD_EMPTY",
    "TMDB_SUB_KIND_INVALID",
    "TMDB_SUB_NAME_REQUIRED",
    "TMDB_SUB_NOT_FOUND",
    "USER_EXISTS",
    "USER_NOT_FOUND",
    "WORKFLOW_CHAIN_DEPTH_EXCEEDED",
    "WORKFLOW_CRON_INVALID",
    "WORKFLOW_CRON_REQUIRED",
    "WORKFLOW_DISABLED",
    "WORKFLOW_DUPLICATE_CONSECUTIVE_STEP",
    "WORKFLOW_HOOK_CYCLE",
    "WORKFLOW_MODULE_INVALID",
    "WORKFLOW_NOT_FOUND",
    "WORKFLOW_NOT_WEBHOOK",
    "WORKFLOW_ON_FAILURE_INVALID",
    "WORKFLOW_REENTRANT_CYCLE",
    "WORKFLOW_RUN_NOT_FOUND",
    "WORKFLOW_STEPS_LIMIT",
    "WORKFLOW_STEP_CONFIG_INVALID",
    "WORKFLOW_TRIGGER_INVALID",
    "WORKFLOW_WEBHOOK_FORBIDDEN",
    "WORKFLOW_WEBHOOK_SELF_CYCLE",
    "WORKFLOW_WEBHOOK_UNAUTHORIZED",
)

_DOMAIN_LABELS: tuple[tuple[str, str], ...] = (
    ("DL302_CAS", "CAS 生成"),
    ("DL302_STRM", "STRM 生成"),
    ("DL302_PROXY", "302 代理"),
    ("DL302", "302 服务"),
    ("DRIVE_ACCOUNT", "网盘账号"),
    ("DRIVE_TRASH", "网盘回收站"),
    ("DRIVE", "网盘服务"),
    ("SYNC_NETDISK", "网盘同步"),
    ("SYNC_OPENLIST", "OpenList 同步"),
    ("SYNC_LOCAL", "本地同步"),
    ("SYNC_PLUGIN", "同步插件"),
    ("SYNC", "同步任务"),
    ("MONITOR", "监控整理"),
    ("WORKFLOW", "工作流"),
    ("LIBRARY_REPAIR", "库内重整"),
    ("LIBRARY_HEALTH", "库健康检查"),
    ("TASK", "转存任务"),
    ("OFFLINE", "磁力离线"),
    ("BACKUP", "备份与恢复"),
    ("DOUBAN", "豆瓣订阅"),
    ("MOVIEPILOT", "MoviePilot 订阅"),
    ("KEYWORD_SUB", "关键词订阅"),
    ("RSS_SUB", "RSS 订阅"),
    ("RSS", "RSS 订阅"),
    ("TMDB_SUB", "TMDB 订阅"),
    ("SUBREQ", "求片通道"),
    ("HDHIVE", "HDHive"),
    ("PLUGIN", "插件配置"),
    ("MAGIC_REGEX", "魔法正则"),
    ("NOTIFY", "通知推送"),
    ("OUTBOUND", "出站代理"),
    ("OPENLIST", "OpenList"),
    ("OPEN_TOKEN", "OpenToken 授权"),
    ("RECONCILE", "三方对账"),
    ("REDUNDANT", "冗余区"),
    ("TEMPLATE", "任务模板"),
    ("SCHEDULER", "定时调度"),
    ("SETUP", "初始化向导"),
    ("SESSION", "登录会话"),
    ("ADMIN", "管理员保护"),
    ("USER", "用户管理"),
    ("ROLE", "角色管理"),
    ("PERMISSION", "权限管理"),
    ("AI", "AI 识别配置"),
    ("STRM", "STRM 管理"),
    ("PLAYBACK", "播放日志"),
    ("MEDIA_TARGET", "媒体库目标"),
    ("RESOURCE_SEARCH", "资源搜索"),
    ("OPERATION_LOG", "运行日志"),
    ("ADAPTER", "网盘适配器"),
    ("EDGE", "外部边缘网关"),
)


def _derive_entry(code: str) -> dict[str, Any]:
    domain = "系统操作"
    for prefix, label in _DOMAIN_LABELS:
        if code.startswith(prefix):
            domain = label
            break

    if code.endswith("_NOT_FOUND"):
        return _entry(f"{domain}对应的目标不存在或已被删除", "请刷新页面确认最新列表后再试。", retryable=False)
    if code.endswith("_EXISTS"):
        return _entry(f"{domain}名称或标识已存在", "请更换一个唯一名称后再保存。", retryable=False)
    if code.endswith("_FORBIDDEN") or code.endswith("_PROTECTED") or code.endswith("_UNAUTHORIZED"):
        return _entry(f"{domain}被安全策略禁止或受保护", "请检查账号权限、安全白名单或系统内置保护限制。", retryable=False)
    if code.endswith("_REQUIRED") or code.endswith("_EMPTY"):
        return _entry(f"{domain}缺少必填配置或参数为空", "请补全必填字段后再提交。", retryable=False)
    if code.endswith("_UNSUPPORTED") or code.endswith("_NOT_ALLOWED"):
        return _entry(f"{domain}当前类型或网盘不支持此操作", "请切换支持的网盘类型或使用替代入口。", retryable=False)
    if code.endswith("_DISABLED"):
        return _entry(f"{domain}当前处于停用状态", "请先启用对应开关或账号后再试。", retryable=False)
    if code.endswith("_EXPIRED"):
        return _entry(f"{domain}会话或凭据已过期", "请重新发起认证或刷新会话后再试。", retryable=True)
    if code.endswith("_TIMEOUT") or code.endswith("_UNAVAILABLE") or code.endswith("_FAILED") or code.endswith("_ERROR"):
        return _entry(f"{domain}执行失败或上游服务暂不可用", "请检查网络连接、账号状态与运行日志后重试。", retryable=True)
    if code.endswith("_INVALID") or code.endswith("_MISMATCH") or code.endswith("_OUTSIDE_ROOT") or "OUTSIDE_" in code or "OUT_OF_" in code:
        return _entry(f"{domain}参数格式或路径范围不合法", "请核对配置格式与允许路径边界后重新提交。", retryable=False)
    if code.endswith("_LIMIT_EXCEEDED") or code.endswith("_TOO_LARGE") or code.endswith("_LIMIT") or code.endswith("_CYCLE"):
        return _entry(f"{domain}超出安全上限或触发循环保护", "请精简单次操作规模或检查编排依赖环。", retryable=False)
    if code.endswith("_IN_USE") or code.endswith("_NOT_RUNNING") or code.endswith("_NOT_READY") or code.endswith("_ALREADY_ROLLED_BACK") or code.endswith("_ALREADY_INITIALIZED"):
        return _entry(f"{domain}当前状态不允许执行此操作", "请刷新最新状态后再试。", retryable=False)
    return _entry(f"{domain}请求未通过校验（{code}）", "请检查参数配置或查看运行日志详情。", retryable=False)


_V219_EXTRA_CATALOG: dict[str, dict[str, Any]] = {
    "MIGRATE_UNSUPPORTED_SCOPE": _entry("入库搬迁暂不支持该粒度", "请选择整部作品目录（单集暂不支持搬迁）。", retryable=False),
    "MIGRATE_SAME_ACCOUNT": _entry("源账号与目标账号相同", "请选择不同的目标网盘账号。", retryable=False),
    "MIGRATE_NO_FILES": _entry("源目录没有可搬迁的文件", "请核对作品路径是否为空或已被清理。", retryable=False),
    "MIGRATE_TOO_LARGE": _entry("本次搬迁体积超过上限", "请分批选择作品，或调整 MIGRATE_MAX_BYTES。", retryable=False),
    "MIGRATE_TOO_MANY_FILES": _entry("本次搬迁文件数超过上限", "请分批处理，或调整 MIGRATE_MAX_FILES。", retryable=False),
    "MIGRATE_DST_EXISTS": _entry("目标位置已存在同名内容", "如需覆盖请显式选择 overwrite 冲突策略。", retryable=False),
    "MIGRATE_SUBMIT_FAILED": _entry("提交跨盘复制失败", "请确认 dl302 服务在线、目标账号可用后重试。", retryable=True),
    "MIGRATE_JOB_NOT_FOUND": _entry("搬迁任务不存在", "请刷新任务列表后再试。", retryable=False),
    "SYNC_NETDISK_ACCOUNT_AMBIGUOUS": _entry("存在多个同名网盘账号", "请改用 account_id 指定账号。", retryable=False),
    "DL302_CAS_INVALID_ARGUMENT": _entry("CAS 任务参数不合法", "请核对账号 ID、任务 ID 与路径范围。", retryable=False),
    "DRIVE_MOVE_UNSUPPORTED": _entry("该网盘暂不支持文件移动（move_files）", "请改用转存直落或将整理动作设为原地改名（rename）。", retryable=False),
    "DRIVE_SYNC_ROOTS_OVERLAP": _entry("多同步根目录存在互相包含关系", "请移除父子重叠的根目录配置后重新保存。", retryable=False),
    "LIBRARY_DELETE_INVALID_PATH": _entry("删除路径层级过浅", "请指定作品级路径（至少两级，如 /媒体库/电视剧/未分类/作品名）。", retryable=False),
    "LIBRARY_DELETE_PROTECTED_PATH": _entry("禁止删除受保护路径", "根目录、回收站目录不允许通过接口删除。", retryable=False),
    "DRIVE_ACCOUNT_UNAVAILABLE": _entry("取不到可用的网盘账号", "请确认账号存在、已启用且已登录。", retryable=False),
    "DRIVE_ACCOUNT_INIT_FAILED": _entry("网盘账号登录失败", "请到账号页重新登录或检查凭据。", retryable=True),
    "INVALID_MEDIA_TYPE": _entry("媒体类型不合法（仅支持 movie 或 tv）", "请检查请求路径中的 media_type 参数。", retryable=False),
    "MONITOR_EPISODE_MODE_INVALID": _entry(
        "综艺集号策略取值不合法",
        "可选值为 tmdb_season（TMDB 全季与特别篇精准对齐）、slot（Emby 槽位编号，推荐综艺）、per_file（每文件顺延）或 per_period（每期同号，默认）。",
        retryable=False,
    ),
    "MONITOR_RENUMBER_INVALID": _entry(
        "重编号请求参数不合法",
        "请检查 root 路径（不能为空）与 depth/dirs 上限取值。",
        retryable=False,
    ),
    "MONITOR_RENUMBER_FAILED": _entry(
        "存量库重编号失败（网盘侧异常）",
        "请确认账号在线、目录存在；可先用 dry_run=true 预览，再分小步 apply。",
        retryable=True,
    ),
    "MONITOR_RENUMBER_JOB_NOT_FOUND": _entry(
        "存量综艺重编号后台任务不存在或已过期",
        "任务记录仅在进程内存保留最近 30 条，重启容器或过期后请重新发起。",
        retryable=False,
    ),
    "MONITOR_RENUMBER_BUSY": _entry(
        "同一目录已有存量综艺重编号任务正在运行",
        "请等待当前进度完成或点击「安全停止」后再发起新任务。",
        retryable=True,
    ),
    "DL2_PATH_NOT_FOUND": _entry("旁路 302 目标路径不存在或为目录", "请核对网盘内文件路径是否已被移动或删除。", retryable=False),
    "DL2_DRIVE_NOT_REDIRECTABLE": _entry(
        "夸克 CDN 直链绑定登录会话，无法 302 重定向",
        "请继续使用 /dl/quark/（dl302 代理）；S1 仅覆盖真 302 驱动（当前：天翼 189）",
        retryable=False,
    ),
    "DL2_DRIVE_UNSUPPORTED": _entry("自研 302 暂不支持该网盘驱动（当前支持 189 / 115 / 139 / 123 / aliyun）", "请继续使用现有 /dl/ 通道或切换支持的网盘。", retryable=False),
    "NOT_FOUND": _entry("未找到记录", "请刷新列表后重试。", retryable=False),
    "DL2_ADMISSION_DENIED": _entry("播放请求受到账号保护限制", "请检查工作台的账号冷却与副本状态。", retryable=True),
    "DL2_NO_ACCOUNT": _entry("旁路 302 无可用的已启用网盘账号", "请前往「设置 → 网盘账号」检查对应网盘账号是否已启用。", retryable=False),
    "DL2_UPSTREAM_FAILED": _entry("旁路 302 上游换链失败或超时", "请稍后重试或检查网盘账号登录态是否有效。", retryable=True),
    "DL2_UPSTREAM_TIMEOUT": _entry("旁路 302 同路径并发解析等待超时", "上游换链耗时较长，请稍后重试。", retryable=True),
    "DL2_DISABLED": _entry("旁路 302 通道已关闭（DL2_ENABLED=0）", "如需启用请将环境变量 DL2_ENABLED 设为 true。", retryable=False),
    "DL2_INVALID_PATH": _entry("旁路 302 请求路径非法（禁止 .. 路径穿越）", "请传入合法的网盘相对文件路径。", retryable=False),
    "SYNC_BROWSE_REQUIRES_SHARE": _entry(
        "该接口用于浏览分享链接内容，请提供 shareurl",
        "浏览网盘账号目录请改用 GET /api/drive-accounts/{id}/files?path=。",
        retryable=False,
    ),
    "MIGRATE_BACKEND_INVALID": _entry(
        "搬迁后端类型不合法（仅支持 native 或 dl302）",
        "请将 transfer_backend 设为 native（默认，纯 Python 自研流式直传，支持天翼云盘 cloud189、115 网盘及同账号内整理）。",
        retryable=False,
    ),
    "MIGRATE_BACKEND_UNSUPPORTED": _entry(
        "当前目标网盘暂不支持 native 自研跨盘上传",
        "native 自研跨盘搬运当前支持目标为天翼云盘（cloud189）、115 网盘（115）以及同账号内快速整理；如需整理其他盘请使用同账号库内重整或监控整理。",
        retryable=False,
    ),
    "MIGRATE_BACKEND_UNAVAILABLE": _entry(
        "所选跨盘搬运后端不可用（内置 Go dl302 已移除）",
        "请改用 transfer_backend=native（支持目标：天翼云盘 cloud189、115 网盘以及同账号内整理）。",
        retryable=False,
    ),
    "SYNC_BACKEND_UNAVAILABLE": _entry(
        "当前同步任务的目标网盘暂不支持纯 Python 原生跨盘写入（内置 Go dl302 已移除）",
        "纯 Python 原生跨盘同步当前支持目标为天翼云盘（cloud189）、115 网盘（115）与移动云盘（cloud139）；其余网盘或本地↔网盘请改用 OpenList 或同盘整理/转存任务。",
        retryable=False,
    ),
    "NATIVE_SOURCE_ROW_DETACHED": _entry(
        "内部状态错误：源网盘账号对象已脱离数据库会话",
        "请重试本次跨盘同步/搬运任务。",
        retryable=True,
    ),
    "DL302_CAS_TASK_NOT_TERMINAL": _entry(
        "仅允许清理终态 CAS 任务（已完成/失败/已取消）",
        "运行中或已暂停的 CAS 任务请先执行取消（cancel），待进入终态后再清理。",
        retryable=False,
    ),
    "DL302_CAS_TASK_NOT_RESUMABLE": _entry(
        "原暂停的 CAS 任务因进程重启无法恢复",
        "请重新提交该账号的 CAS 生成任务，已计算的本地哈希缓存会自动复用。",
        retryable=False,
    ),
    "DL302_CAS_STORE_UNAVAILABLE": _entry(
        "无法访问 dl302 CAS 任务存储库",
        "请确认 dl302 数据库文件存在且有读写权限（或检查 MySQL 连接状态）。",
        retryable=True,
    ),
    "SUBREQ_GLOBAL_DISABLED": _entry(
        "订阅请求功能总开关已关闭",
        "请前往「设置 → 订阅请求」开启总开关后再提交或接收求片请求。",
        retryable=False,
    ),
    "DRIVE_ACCOUNT_AUTH_SMS_FAILED": _entry(
        "网盘短信验证码发送或校验失败",
        "请核对验证码是否正确、是否超过发送频率限制（天翼 60 秒内仅可发送一次），或重新发起验证。",
        retryable=True,
    ),
    "AI_AGENT_CONFIG_INVALID": _entry(
        "AI 智能体接口配置无效",
        "请检查 API 地址格式（需为合法 http/https 且符合安全外网策略）与模型名称。",
        retryable=False,
    ),
    "AI_AGENT_DISABLED": _entry(
        "AI 智能体功能已关闭",
        "请前往「AI 助手 → 智能体设置」开启总开关后再发起对话。",
        retryable=False,
    ),
    "AI_AGENT_NOT_CONFIGURED": _entry(
        "AI 智能体尚未配置可用的大模型 API",
        "请先在「设置 → AI 识别」配置共享模型，或在「AI 助手 → 设置」中填写独立 API 地址、模型与 Key。",
        retryable=False,
    ),
    "AI_AGENT_EMPTY_MESSAGE": _entry(
        "发送给智能体的消息不能为空",
        "请输入你要执行的操作或查询问题。",
        retryable=False,
    ),
    "AI_AGENT_SESSION_NOT_FOUND": _entry(
        "智能体会话不存在或无权访问",
        "请新建会话或刷新会话列表后重试。",
        retryable=False,
    ),
    "AI_AGENT_APPROVAL_PENDING": _entry(
        "当前会话存在待确认的操作卡片",
        "请先在对话中点击「批准执行」或「拒绝」处理待审批操作后再继续提问。",
        retryable=False,
    ),
    "AI_AGENT_APPROVAL_NOT_FOUND": _entry(
        "待审批操作不存在或无权访问",
        "请刷新对话列表确认最新状态。",
        retryable=False,
    ),
    "AI_AGENT_APPROVAL_ALREADY_DECIDED": _entry(
        "该待审批操作已经处理过",
        "无需重复点击，请查看对话中的执行结果。",
        retryable=False,
    ),
    "AI_AGENT_HIGH_RISK_IM_FORBIDDEN": _entry(
        "高危敏感操作禁止在 IM 渠道内直接批准",
        "涉及凭据、密钥或删除类高危操作请登录 Web 管理台核对参数后手动批准。",
        retryable=False,
    ),
    "AI_AGENT_UPSTREAM_ERROR": _entry(
        "大模型上游接口调用失败",
        "请检查 API Key 余额、模型名称、出站网络或代理配置，稍后重试。",
        retryable=True,
    ),
    "PLUGIN_CUSTOM_UPLOAD_DISABLED": _entry(
        "已禁用自定义插件上传功能",
        "管理员已配置 ALLOW_CUSTOM_PLUGIN_UPLOAD=0；如需启用请调整容器环境变量后重启。",
        retryable=False,
    ),
    "PLUGIN_UPLOAD_ADMIN_ONLY": _entry(
        "仅超级管理员可上传或删除自定义插件",
        "请使用管理员账号登录后再执行插件管理操作。",
        retryable=False,
    ),
    "PLUGIN_INVALID_FILENAME": _entry(
        "自定义插件文件名不合法",
        "请使用 2~48 位小写字母、数字或下划线命名的 .py 文件（如 my_webhook.py），禁止包含路径分隔符。",
        retryable=False,
    ),
    "PLUGIN_FILE_TOO_LARGE": _entry(
        "自定义插件文件超过体积上限",
        "单个自定义插件 .py 文件最大允许 256 KB，请精简代码后重新上传。",
        retryable=False,
    ),
    "PLUGIN_INVALID_ENCODING": _entry(
        "自定义插件文件编码不是 UTF-8",
        "请将 .py 文件保存为 UTF-8（无 BOM）编码后再上传。",
        retryable=False,
    ),
    "PLUGIN_SYNTAX_ERROR": _entry(
        "自定义插件存在 Python 语法错误",
        "请根据提示行号修正语法错误后再重新上传。",
        retryable=False,
    ),
    "PLUGIN_INVALID_STRUCTURE": _entry(
        "自定义插件不符合结构规范",
        "请下载标准插件模板，确保定义与文件名匹配的顶层类并实现至少一个钩子（task_before / run / task_after）。",
        retryable=False,
    ),
    "PLUGIN_BUILTIN_CONFLICT": _entry(
        "自定义插件名称与系统内置插件冲突",
        "请修改文件名及类属性 plugin_name，避免覆盖内置核心插件。",
        retryable=False,
    ),
    "PLUGIN_ALREADY_EXISTS": _entry(
        "同名自定义插件已存在",
        "如需覆盖更新现有自定义插件，请勾选「覆盖同名自定义插件」后再上传。",
        retryable=False,
    ),
    "PLUGIN_LOAD_FAILED": _entry(
        "自定义插件导入校验失败并已自动回滚",
        "请检查插件依赖与顶层初始化代码，确认容器内可正常导入后再上传。",
        retryable=False,
    ),
    "PLUGIN_BUILTIN_READONLY": _entry(
        "系统内置插件不允许删除",
        "内置插件仅支持启用/禁用与参数配置；仅 source_type=custom_py 的自定义插件可删除。",
        retryable=False,
    ),
    "PLUGIN_UNSAFE_CODE": _entry(
        "自定义插件触发安全护栏被拦截",
        "为防止容器瘫痪或系统命令注入，默认禁止 subprocess / ctypes / eval / exec / os.system / shutil.rmtree / 顶层死循环等高危语法。",
        retryable=False,
    ),
    "PLUGIN_UPLOAD_RATE_LIMITED": _entry(
        "自定义插件上传过于频繁",
        "为防异常高频上传，每分钟最多允许上传 10 次，请稍后再试。",
        retryable=True,
    ),
    "PLUGIN_SOURCE_URL_INVALID": _entry(
        "插件市场源或下载地址不合法",
        "请确认填入了合法的公网 HTTPS 地址（禁止指向内网或回环地址）。",
        retryable=False,
    ),
    "PLUGIN_MARKET_ITEM_NOT_FOUND": _entry(
        "未找到指定的市场插件条目",
        "请刷新扩展市场清单后重试。",
        retryable=False,
    ),
    "PLUGIN_MARKET_ITEM_INVALID": _entry(
        "市场插件安装参数不完整",
        "请重新从扩展市场选择插件或提供完整源码。",
        retryable=False,
    ),
    "PLUGIN_DOWNLOAD_FAILED": _entry(
        "远程拉取插件源码失败",
        "请检查网络连接，或为 GitHub 插件源配置国内加速代理前缀后重试。",
        retryable=True,
    ),
    "PLUGIN_CRON_INVALID": _entry(
        "定时插件 Cron 表达式不合法",
        "请填写标准 5 段 crontab（分 时 日 月 周），例如 30 8 * * *（每天 08:30）。",
        retryable=False,
    ),
    "PLUGIN_NOT_SCHEDULED": _entry(
        "该插件不是独立定时插件",
        "仅声明为 schedule（独立定时）的自定义插件支持按计划或手动立即运行。",
        retryable=False,
    ),
    "AI_PLUGIN_PROMPT_TOO_SHORT": _entry(
        "插件需求描述过短",
        "请至少用一句话清楚说明插件触发时机和要完成的动作。",
        retryable=False,
    ),
    "AI_NOT_CONFIGURED": _entry(
        "尚未配置全局 AI 模型",
        "请先前往「系统设置 → 搜索与 AI 引擎」填写 API 地址、模型名与密钥。",
        retryable=False,
    ),
    "AI_PLUGIN_GENERATE_FAILED": _entry(
        "AI 生成插件源码失败",
        "请检查 AI 网关连通性或换一种更清晰的描述重试。",
        retryable=True,
    ),
    "MAGNET_SUB_INVALID": _entry(
        "磁力订阅配置不合法",
        "请核对订阅关键词、正则表达式语法以及体积上限参数。",
        retryable=False,
    ),
    "MAGNET_SUB_NOT_FOUND": _entry(
        "磁力订阅不存在",
        "该磁力订阅记录已被删除或不存在，请刷新列表。",
        retryable=False,
    ),
    "TG_CAPTURE_NOT_FOUND": _entry(
        "Telegram 捕获记录不存在",
        "请刷新捕获历史列表后重试。",
        retryable=False,
    ),
    "TG_TELETHON_UNAVAILABLE": _entry(
        "未安装 Telethon MTProto 依赖",
        "请使用 v2.36.0 及以上完整镜像或在环境中安装 telethon==1.38.1。",
        retryable=False,
    ),
    "TG_USER_AUTH_INVALID": _entry(
        "Telegram 账号登录参数不完整",
        "请填写正确的数字 api_id、api_hash 及带区号手机号（如 +86138...）。",
        retryable=False,
    ),
    "TG_USER_AUTH_EXPIRED": _entry(
        "Telegram 登录会话已过期",
        "验证码会话有效期 5 分钟，请重新点击发送验证码。",
        retryable=True,
    ),
    "TG_USER_AUTH_FAILED": _entry(
        "Telegram 个人账号登录失败",
        "请检查网络连接/代理配置、验证码或二步验证（2FA）密码是否正确。",
        retryable=True,
    ),
    "TG_USER_NOT_LOGGED_IN": _entry(
        "Telegram 个人账号尚未登录",
        "请先在「账号群组监控」页完成手机号验证码登录。",
        retryable=False,
    ),
    "NOTIFY_EVENT_CATEGORY_INVALID": _entry(
        "通知渠道的事件类别无效", "请从支持的通知类别中选择，或清空列表以暂停接收自动通知。", retryable=False,
    ),
    "TG_USER_RESOLVE_CHAT_INVALID": _entry(
        "Telegram 群组或频道无效", "请输入群组或频道链接、邀请链接、用户名或群组 ID。", retryable=False,
    ),
    "TG_USER_RESOLVE_CHAT_NEED_JOIN": _entry(
        "需要先加入该群组或频道", "请先用已登录的账号加入，或开启自动加入。", retryable=False,
    ),
    "TG_USER_RESOLVE_CHAT_FAILED": _entry(
        "解析 Telegram 群组或频道失败", "请检查链接、账号权限和网络连接，稍后重试。", retryable=True,
    ),
    "TG_USER_DIALOGS_FAILED": _entry(
        "拉取 Telegram 群组/频道列表失败",
        "请检查代理连通性或确认会话是否仍有效。",
        retryable=True,
    ),
    "TG_USER_NO_CHATS": _entry(
        "尚未勾选要监控的群组或频道",
        "请先拉取并勾选至少一个 Telegram 群组或频道后再扫描。",
        retryable=False,
    ),
    "CAS_AUTO_CONFIG_INVALID": _entry(
        "CAS 自动化配置参数无效",
        "请核对时间窗口格式（HH:MM）、防抖秒数与单轮预算上限后重试。",
        retryable=False,
    ),
    "WEBDAV_PROXY_FORBIDDEN": _entry(
        "此 WebDAV 账号禁止中转播放",
        "请选择可直接播放的文件，或联系管理员开启中转权限。",
        retryable=False,
    ),
    "WEBDAV_CONFIG_INVALID": _entry(
        "WebDAV 全局配置参数无效",
        "请检查公网访问基址（需以 http:// 或 https:// 开头）与限流阈值范围。",
        retryable=False,
    ),
    "WEBDAV_USERNAME_INVALID": _entry(
        "WebDAV 用户名格式无效",
        "用户名需为 2~64 位字母、数字、点、下划线或连字符。",
        retryable=False,
    ),
    "WEBDAV_PASSWORD_INVALID": _entry(
        "WebDAV 密码长度不符合要求",
        "请设置 6~128 位独立只读访问密码。",
        retryable=False,
    ),
    "WEBDAV_ACCOUNT_EXISTS": _entry(
        "WebDAV 子账号已存在",
        "请更换其他用户名，或直接编辑现有子账号。",
        retryable=False,
    ),
    "WEBDAV_ACCOUNT_NOT_FOUND": _entry(
        "WebDAV 子账号不存在",
        "该子账号可能已被删除，请刷新列表后重试。",
        retryable=False,
    ),
    "EDGE_INVALID_SCOPE": _entry(
        "边缘网关授权作用域不合法",
        "仅支持 redirect_only（仅 302 直链）或 stream_headers（授权上游拉流头）。",
        retryable=False,
    ),
    "EDGE_INVALID_ORIGIN_URL": _entry(
        "边缘网关回源基址格式无效",
        "请填写合法的 http:// 或 https:// 访问地址，且不能包含控制字符。",
        retryable=False,
    ),
    "EDGE_INVALID_WEBHOOK_URL": _entry(
        "边缘网关失效通知 Webhook 地址不合法或被安全策略拦截",
        "请填写合法的 http:// 或 https:// 地址，系统已拦截元数据、回环及高危端口目标。",
        retryable=False,
    ),
    "EDGE_INVALID_CIDRS": _entry(
        "边缘网关允许的来源 CIDR 列表格式无效",
        "请使用逗号分隔的合法 IP 或 CIDR 网段（如 192.168.1.0/24, 10.0.0.5）。",
        retryable=False,
    ),
    "EDGE_PAIR_CODE_INVALID": _entry(
        "边缘网关配对码无效、已过期或已被使用",
        "配对码仅 10 分钟内一次性有效，请重新生成配对码后再试。",
        retryable=False,
    ),
    "EDGE_NODE_NOT_FOUND": _entry(
        "指定的边缘网关节点不存在或已被吊销",
        "请刷新边缘网关节点列表确认。",
        retryable=False,
    ),
    "EDGE_AUTH_INVALID": _entry(
        "边缘网关 HMAC 签名校验失败、时间戳超时或 Nonce 重放",
        "请核对节点 ID、密钥、系统时钟误差（需在 ±60 秒内）及请求签名规范。",
        retryable=False,
    ),
    "EDGE_NODE_DISABLED": _entry(
        "该边缘网关节点已被停用",
        "如需恢复访问，请在「系统设置 → 播放与 302 → 外部边缘网关」中启用该节点。",
        retryable=False,
    ),
    "EDGE_IP_FORBIDDEN": _entry(
        "请求来源 IP 不在边缘网关节点的允许 CIDR 白名单内",
        "请核对节点配置的 allowed_cidrs 或代理透传配置。",
        retryable=False,
    ),
    "EDGE_SECRET_UNAVAILABLE": _entry(
        "边缘网关节点密钥不可用或解密失败",
        "为防止静默降级绕过鉴权，已按安全失败策略拒绝请求；请轮换该节点密钥或核对主加密密钥。",
        retryable=False,
    ),
    "EDGE_INVALID_ADMIN_URL": _entry(
        "边缘网关节点管理台地址格式无效",
        "admin_url 仅支持合法的 http:// 或 https:// 地址，且不得包含空白、控制字符或凭据信息。",
        retryable=False,
    ),
    "EDGE_WEBHOOK_NOT_CONFIGURED": _entry(
        "该边缘网关节点尚未配置失效 Webhook 地址",
        "请先编辑节点填写有效的 invalidate_webhook_url 后再执行连通性测试。",
        retryable=False,
    ),
    "EDGE_INVALID_ALLOWED_DRIVES": _entry(
        "边缘网关节点允许解析的网盘白名单格式无效",
        "allowed_drives 仅支持逗号分隔的受支持网盘键（如 115,189,quark,cas,auto），留空表示不限制。",
        retryable=False,
    ),
    "EDGE_DRIVE_FORBIDDEN": _entry(
        "该边缘网关节点未获授权访问此网盘类型",
        "该网盘不在节点配置的 allowed_drives 白名单内，如需放行请编辑节点网盘白名单。",
        retryable=False,
    ),
    "EDGE_RATE_LIMITED": _entry(
        "边缘网关节点直链解析速率超过配额上限",
        "当前节点每秒解析频率已触及 max_resolve_qps 令牌桶上限，请稍后重试或调高该节点 QPS 上限。",
        retryable=True,
    ),
    "EDGE_PAYLOAD_TOO_LARGE": _entry(
        "边缘网关请求体体积超过安全上限",
        "边缘解析或心跳请求体超过了协议允许上限（resolve 64 KiB / heartbeat 16 KiB），请精简上报内容。",
        retryable=False,
    ),
    "LIBRARY_DEDUP_JOB_NOT_FOUND": _entry(
        "网盘重复去重任务不存在或已过期",
        "任务状态仅在内存中保留最近记录，请重新扫描发起去重。",
        retryable=False,
    ),
    "LIBRARY_DEDUP_JOB_BUSY": _entry(
        "已有网盘重复去重任务正在运行",
        "请等待当前任务完成或点击「安全暂停」后再发起新任务。",
        retryable=True,
    ),
    "LIBRARY_DEDUP_SAFETY_BLOCKED": _entry(
        "重复去重安全守卫已拦截本次操作",
        "每组重复文件必须至少保留 1 份有效副本且不可删除受保护系统目录，请重新扫描确认。",
        retryable=False,
    ),
    "BLURAY_TARGET_INVALID": _entry(
        "目标蓝光原盘目录不合法",
        "请填写合法的非根网盘路径（例如 /媒体库/蓝光原盘），且不得包含 .. 或嵌套于源目录内部。",
        retryable=False,
    ),
    "BLURAY_MOVE_UNSUPPORTED": _entry(
        "当前网盘暂不支持云端移动接口",
        "蓝光原盘一键迁移当前支持 115 / 夸克 / UC / 阿里云盘 / 天翼云盘，其余网盘仅支持扫描预览。",
        retryable=False,
    ),
    "BLURAY_SOURCE_PROTECTED": _entry(
        "蓝光原盘源路径受安全策略保护",
        "禁止直接迁移网盘根目录、系统回收站或电影大类根目录。",
        retryable=False,
    ),
    "BLURAY_MIGRATE_JOB_NOT_FOUND": _entry(
        "蓝光原盘归集任务不存在或已过期",
        "任务状态仅在内存中保留最近记录，请重新扫描发起迁移。",
        retryable=False,
    ),
    "BLURAY_MIGRATE_JOB_BUSY": _entry(
        "已有蓝光原盘归集任务正在运行",
        "请等待当前任务完成或点击「安全暂停」后再发起新任务。",
        retryable=True,
    ),
    "ACCOUNT_CONFIG_UNREADABLE": _entry(
        "账号配置无法解密或格式损坏，已拒绝覆写",
        "为防止丢失原账号凭据与目录配置，请先在「凭据安全」核查主密钥或重新编辑该账号凭据后再调整分流参数。",
        retryable=False,
    ),
    "COORD_BROKER_TARGET_NOT_FOUND": _entry(
        "指定的媒体服目标不存在或不可访问",
        "请确认目标 ID 有效后重试。",
        retryable=False,
    ),
    "COORD_BROKER_INVALID_PATH": _entry(
        "坐标路径格式非法或超出安全边界",
        "请传入合法的相对路径或受管目录路径，勿包含穿越段。",
        retryable=False,
    ),
    "DRIVE_PROTOCOL_OVERRIDE_INVALID": _entry(
        "网盘协议参数覆写校验未通过",
        "仅允许覆写白名单内非敏感字段，且自定义域名须命中官方域名后缀白名单并使用 HTTPS。",
        retryable=False,
    ),
    "DRIVE_PROTOCOL_OVERRIDE_CONFLICT": _entry(
        "网盘协议参数覆写版本冲突",
        "配置已被其他操作更新，请刷新获取最新 revision 后重试。",
        retryable=True,
    ),
}

CATALOG: dict[str, dict[str, Any]] = {**_EXPLICIT_CATALOG, **_V219_EXTRA_CATALOG}
for _c in _KNOWN_CODES:
    CATALOG.setdefault(_c, _derive_entry(_c))


def lookup_error(code: str | None, fallback_message: str | None = None) -> dict[str, Any]:
    """根据错误码查表返回标准结构；未知 code 绝不抛错，回退为「服务内部错误（code=XXX）」。"""
    norm = str(code or "").strip().upper()
    if norm and norm in CATALOG:
        item = CATALOG[norm]
        return {
            "code": norm,
            "message": str(fallback_message or "").strip() or item["message"],
            "catalog_message": item["message"],
            "hint": item["hint"],
            "retryable": bool(item.get("retryable", False)),
            "doc": item.get("doc"),
            "unknown": False,
        }
    display_code = norm or "INTERNAL_ERROR"
    return {
        "code": display_code,
        "message": str(fallback_message or "").strip() or f"服务内部错误（code={display_code}）",
        "catalog_message": f"服务内部错误（code={display_code}）",
        "hint": "请稍后重试；若问题持续，请点击「复制诊断」并联系管理员查看运行日志。",
        "retryable": False,
        "doc": None,
        "unknown": True,
    }


def export_catalog() -> dict[str, Any]:
    """供 `GET /api/errors/catalog` 返回前端可缓存的错误目录快照。"""
    return {
        "count": len(CATALOG),
        "items": CATALOG,
    }
