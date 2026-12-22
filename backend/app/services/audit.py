from __future__ import annotations

import logging
import sys
from typing import Any, Iterable, Mapping

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, defer

from app.core.net_safety import scrub_sensitive_text
from app.models.audit_log import AuditLog
from app.schemas.audit_log import AuditOutcome
from app.services.audit_logs import _split_multi

logger = logging.getLogger(__name__)

# detail 最大字符数（约 512KB），超出则头尾保留并标注省略
_DETAIL_LIMIT = 512 * 1024


# ==================== 操作方 / 来源 ====================
class SystemActor:
    """非人类操作方（调度器 / 自动流程 / 联动触发 / 机器人等）。"""

    def __init__(self, username: str) -> None:
        self.username = username

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"SystemActor({self.username!r})"


SCHEDULER_ACTOR = SystemActor("调度器")
AUTO_ACTOR = SystemActor("自动流程")
LINKED_ACTOR = SystemActor("联动触发")

SOURCE_MANUAL = "manual"
SOURCE_SCHEDULER = "scheduler"
SOURCE_LINKED = "linked"
SOURCE_AUTO = "auto"

SOURCES: dict[str, str] = {
    SOURCE_MANUAL: "手动",
    SOURCE_SCHEDULER: "调度器",
    SOURCE_LINKED: "联动触发",
    SOURCE_AUTO: "自动流程",
    "ai_agent": "智能助手",
}

_SOURCE_ACTOR: dict[str, SystemActor] = {
    SOURCE_SCHEDULER: SCHEDULER_ACTOR,
    SOURCE_LINKED: LINKED_ACTOR,
    SOURCE_AUTO: AUTO_ACTOR,
}


# ==================== 业务分类 ====================
CATEGORIES: dict[str, str] = {
    "auth": "认证",
    "setup": "初始化",
    "user": "用户",
    "role": "角色",
    "task": "追剧任务",
    "sync_task": "同步任务",
    "drive_account": "网盘账号",
    "plugin": "插件",
    "sync_plugin": "同步插件",
    "magic_regex": "魔法正则",
    "resource_search": "资源搜索",
    "notify": "通知",
    "openlist": "OpenList",
    "dl302": "播放与同步",
    "tmdb": "TMDB",
    "system_settings": "系统设置",
    "backup": "系统备份",
    "workflow": "自动化工作流",
    "keyword_subscription": "关键词订阅",
    "subreq": "求片申请",
    "category_rules": "分类规则",
    "identify_words": "识别词",
    "search": "资源搜索",
    "re0": "影巢",
    "monitor_organize": "监控整理",
    "subscription": "订阅",
    "magnet_subscription": "磁力订阅",
    "offline_task": "离线任务",
    "offline_ad_filter": "离线广告过滤",
    "ai_agent": "智能助手",
    "credentials": "登录凭据",
    "extensions": "扩展",
    "hdhive": "影巢",
    "library_admin": "媒体库管理",
    "library_migrate": "媒体库迁移",
    "library_dedup": "媒体库去重",
    "bluray_migrate": "蓝光迁移",
    "library_health": "媒体库检查",
    "media_target": "媒体服务器",
    "music_strm": "音乐串流",
    "organize_hub": "文件整理",
    "outbound": "网络连接",
    "scheduler_quota": "调度限额",
    "strm_scrape": "媒体资料",
    "telegram": "电报",
    "template": "任务模板",
    "webdav": "网络文件服务",
    "drive_protocol_overrides": "网盘协议设置",
    "license": "设备授权",
    "diagnostics": "系统诊断",
    "playback": "播放设置",
    "dl2": "边缘网关",
}


TARGET_LABELS = {
    **CATEGORIES,
    "backup_schedule": "自动备份计划",
    "builtin_extension": "内置扩展",
    "cas_assets": "播放缓存文件",
    "cas_automation": "自动缓存",
    "dl302_cas": "播放缓存",
    "dl302_cas_task": "播放缓存任务",
    "dl302_deployment": "播放基础设置",
    "dl302_routing": "播放分流",
    "dl302_setting": "播放和串流设置",
    "douban_subscription": "豆瓣订阅",
    "douban_subscription_item": "豆瓣订阅条目",
    "drive_account_probe_scheduler_setting": "网盘检测计划",
    "drive_accounts": "网盘账号",
    "drive_path": "网盘文件",
    "edge_gateway_node": "边缘网关节点",
    "emby_drift": "Emby 媒体库",
    "external_media_target": "媒体服务器",
    "hdhive_account": "影巢账号",
    "identify_cache": "识别缓存",
    "item_template": "任务模板",
    "learned_alias": "已学习的别名",
    "library_migrate_job": "媒体库迁移任务",
    "library_work": "媒体库作品",
    "magic_regex_rule": "正则规则",
    "manual_organize_batch": "手动整理记录",
    "manual_organize_job": "手动整理任务",
    "monitor_organize_override": "手动调整记录",
    "monitor_organize_plan_item": "整理计划条目",
    "monitor_organize_run": "整理记录",
    "monitor_organize_task": "监控整理任务",
    "monitor_source": "监控来源",
    "moviepilot_subscription": "MoviePilot 订阅",
    "notification": "通知",
    "notification_setting": "通知设置",
    "notification_settings": "通知设置",
    "openlist_setting": "OpenList 设置",
    "operation_log": "运行记录",
    "organize_records": "整理记录",
    "playback_cache": "播放缓存",
    "playback_replica": "播放副本",
    "plugin_market": "插件市场",
    "redundant": "整理冗余区",
    "refresh_token": "登录会话",
    "resource_search_source": "搜索源",
    "secret": "系统密钥",
    "soft_delete": "已删除的文件",
    "static_library_probe": "静态媒体库检查",
    "storage": "存储空间",
    "strm": "串流文件",
    "sync_execution": "同步执行记录",
    "system": "系统",
    "system_config": "系统设置",
    "task_scheduler_setting": "任务调度设置",
    "telegram_bot": "电报机器人",
    "telegram_chat": "电报会话",
    "telegram_user_monitor": "电报监听",
    "tmdb_cache_scheduler_setting": "影片缓存计划",
    "tmdb_media_cache": "影片资料缓存",
    "tmdb_setting": "影片资料设置",
    "webdav_account": "网络文件服务账号",
    "wecom_agent_config": "企业微信应用",
    "ai_agent_approval": "智能助手操作申请",
    "local": "本地文件",
    "cloud": "网盘文件",
    "cas": "播放缓存",
    "replica": "播放副本",
    "search_source": "搜索源",
}


# ==================== action 注册表 ====================
# action -> (category, 中文名)
AUDIT_ACTIONS: dict[str, tuple[str, str]] = {
    # 认证
    "auth.login": ("auth", "登录"),
    "auth.logout": ("auth", "登出"),
    "auth.refresh": ("auth", "刷新令牌"),
    "setup.init_admin": ("setup", "初始化管理员"),
    # 用户 / 角色
    "user.create": ("user", "创建用户"),
    "user.set_roles": ("user", "设置用户角色"),
    "user.set_status": ("user", "设置用户状态"),
    "user.batch_set_roles": ("user", "批量设置角色"),
    "user.batch_set_status": ("user", "批量设置状态"),
    "role.create": ("role", "创建角色"),
    "role.update": ("role", "更新角色"),
    "role.delete": ("role", "删除角色"),
    "role.set_permissions": ("role", "设置角色权限"),
    # 追剧任务
    "task.create": ("task", "创建任务"),
    "task.update": ("task", "更新任务"),
    "task.delete": ("task", "删除任务"),
    "task.status": ("task", "启停任务"),
    "task.run": ("task", "运行任务"),
    "task.run.stream": ("task", "运行任务并实时显示进度"),
    "task.run.preview_stream": ("task", "预览运行"),
    "task.scheduler.update": ("task", "更新调度"),
    "task.drama.stop_completed": ("task", "停止完结剧"),
    "task.drama.sync_savepath_snapshots": ("task", "同步保存路径快照"),
    "task.shareurl_repair": ("task", "修复失效分享链接"),
    "task.shareurl_switch": ("task", "切换主分享链接"),
    "task.shareurl_autoupdate": ("task", "自动换链"),
    # 同步任务
    "sync_task.create": ("sync_task", "创建同步任务"),
    "sync_task.update": ("sync_task", "更新同步任务"),
    "sync_task.delete": ("sync_task", "删除同步任务"),
    "sync_task.run": ("sync_task", "运行同步任务"),
    "sync_task.run.stream": ("sync_task", "运行同步任务并实时显示进度"),
    "sync_task.execution.cancel": ("sync_task", "取消同步执行"),
    # 网盘账号
    "drive_account.create": ("drive_account", "创建网盘账号"),
    "drive_account.update": ("drive_account", "更新网盘账号"),
    "drive_account.delete": ("drive_account", "删除网盘账号"),
    "drive_account.default": ("drive_account", "设置默认网盘账号"),
    "drive_account.status": ("drive_account", "更改网盘账号状态"),
    "drive_account.probe": ("drive_account", "检测网盘账号"),
    "drive_account.probe_scheduler.update": ("drive_account", "更新探测调度"),
    "drive_account.refresh_profiles": ("drive_account", "刷新账号资料"),
    "drive_account.lsdir_cache_refresh": ("drive_account", "刷新目录缓存"),
    "drive_account.protocol_diagnostic": ("drive_account", "导出网盘协议诊断快照"),
    "drive_account.sign_in": ("drive_account", "账号签到"),
    "drive_account.sign_in.submit": ("drive_account", "提交签到"),
    "drive_account.auth_start": ("drive_account", "开始登录"),
    "drive_account.auth_captcha": ("drive_account", "登录验证码"),
    "drive_account.auth_sms_send": ("drive_account", "发送短信验证码"),
    "drive_account.auth_sms_submit": ("drive_account", "提交短信验证码"),
    "drive_account.auth_qrcode_start": ("drive_account", "开始扫码登录"),
    "drive_account.auth_qrcode_poll": ("drive_account", "轮询扫码状态"),
    "drive_account.auth_qrcode_confirm": ("drive_account", "确认扫码登录"),
    # 插件
    "plugin.refresh": ("plugin", "刷新插件"),
    "plugin.update": ("plugin", "更新插件"),
    "sync_plugin.refresh": ("sync_plugin", "刷新同步插件"),
    "sync_plugin.update": ("sync_plugin", "更新同步插件"),
    # 其它设置
    "magic_regex.upsert": ("magic_regex", "保存正则规则"),
    "magic_regex.delete": ("magic_regex", "删除正则规则"),
    "resource_search.source.update": ("resource_search", "更新搜索源"),
    "notify.config.update": ("notify", "更新通知配置"),
    "notify.test.send": ("notify", "发送测试通知"),
    "openlist.config.update": ("openlist", "更新 OpenList 配置"),
    "system_settings.save_rules.update": ("system_settings", "更新保存规则"),
    "monitor_organize.ai_config.update": ("system_settings", "更新 AI 兜底识别配置"),
    "monitor_organize.identify_words.update": ("system_settings", "更新全局自定义识别词"),
    "monitor_organize.identify_words.import": ("system_settings", "导入全局自定义识别词"),
    "monitor_organize.redundant.settings.update": ("system_settings", "更新整理冗余区目录配置"),
    "monitor_organize.redundant.restore": ("task", "还原整理冗余区文件"),
    "monitor_organize.redundant.purge": ("task", "清理整理冗余区文件"),
    "tmdb.config.update": ("tmdb", "更新 TMDB 配置"),
    "tmdb.cache.refresh": ("tmdb", "刷新 TMDB 缓存"),
    "tmdb.cache.refresh_linked_tasks": ("tmdb", "刷新关联任务缓存"),
    "tmdb.cache.delete": ("tmdb", "删除 TMDB 缓存"),
    "tmdb.cache.purge": ("tmdb", "清空 TMDB 缓存"),
    "tmdb.cache.set_ttl": ("tmdb", "设置缓存有效期"),
    "tmdb.cache.scheduler.update": ("tmdb", "更新缓存调度"),
    "diagnostics.mode": ("system_settings", "切换诊断模式"),
    "diagnostics.bundle_download": ("system_settings", "下载诊断包"),
    "diagnostics.clear_logs": ("system_settings", "清理诊断日志"),
    # 外部边缘网关
    "dl2.edge.pair": ("dl302", "生成边缘网关配对码"),
    "dl2.edge.register": ("dl302", "边缘网关配对注册"),
    "dl2.edge.create": ("dl302", "创建边缘网关节点"),
    "dl2.edge.update": ("dl302", "更新边缘网关节点"),
    "dl2.edge.rotate_secret": ("dl302", "轮换边缘网关密钥"),
    "dl2.edge.delete": ("dl302", "吊销边缘网关节点"),
    "dl2.edge.test_webhook": ("dl302", "探测边缘节点 Webhook"),
    "dl2.edge.invalidate_all": ("dl302", "推送边缘节点清缓存"),
    "dl2.edge.batch_toggle": ("dl302", "批量启停边缘网关节点"),
    # 跨平台 STRM 与本地元数据迁移
    "dl302.strm.platform_migrate.start": ("dl302", "启动跨平台 STRM/元数据迁移"),
    "dl302.strm.platform_migrate.pause": ("dl302", "暂停跨平台 STRM/元数据迁移"),
    "dl302.strm.platform_migrate.rollback": ("dl302", "回滚跨平台 STRM 改写备份"),
    "playback.first_play_config.update": ("dl302", "更新首播秒开与 MediaInfo 预探测配置"),
    "playback.accel_config.update": ("dl302", "更新播放片头加速配置"),
    "playback.stream_cache.clear": ("dl302", "清空播放片头与内存范围缓存"),
    # STRM 刮削
    "strm_scrape.item.lock": ("task", "切换刮削条目锁定状态"),
    "strm_scrape.items.batch_lock": ("task", "批量锁定/解锁刮削条目"),
    "strm_scrape.item.rematch": ("task", "手动重匹配刮削条目"),
    "strm_scrape.ai.apply": ("task", "同意并应用 AI 兜底刮削结果"),
    "strm_scrape.orphans.clean": ("task", "清理孤立元数据"),
    # 认证
    "auth.session.revoke": ("auth", "注销登录会话"),
    "auth.session.revoke_others": ("auth", "注销其他设备"),
    # 用户
    "user.delete": ("user", "删除用户"),
    "user.update": ("user", "更新用户"),
    "user.status": ("user", "更改用户状态"),
    # 系统备份
    "backup.create": ("backup", "创建系统备份"),
    "backup.upload": ("backup", "上传系统备份"),
    "backup.restore": ("backup", "恢复系统备份"),
    "backup.restore_full": ("backup", "完整恢复系统备份"),
    "backup.delete": ("backup", "删除系统备份"),
    "backup.schedule.update": ("backup", "更新自动备份计划"),
    "backup.config_import": ("backup", "导入系统配置"),
    # 同步任务
    "sync_task.toggle": ("sync_task", "启用或停用同步任务"),
    "sync_task.status": ("sync_task", "更改同步任务状态"),
    # 网盘账号
    "drive_account.toggle": ("drive_account", "启用或停用网盘账号"),
    "drive_account.role": ("drive_account", "设置网盘账号角色"),
    "drive_account.set_role": ("drive_account", "更改网盘账号角色"),
    "drive_account.auth_sms_precreate_start": ("drive_account", "添加网盘账号前发送验证码"),
    "drive_account.auth_sms_precreate_submit": ("drive_account", "添加网盘账号前验证短信"),
    "drive_account.auth_qrcode_precreate_start": ("drive_account", "添加网盘账号前发起扫码"),
    "drive_account.auth_qrcode_precreate_confirm": ("drive_account", "添加网盘账号前确认扫码"),
    "drive_account.auth_sms_start": ("drive_account", "发起短信登录"),
    "drive_account.open_token_obtain": ("drive_account", "获取网盘授权"),
    "drive_account.refresh_profiles_async": ("drive_account", "提交网盘资料刷新任务"),
    "drive_account.batch_enable": ("drive_account", "批量启用网盘账号"),
    "drive_account.batch_disable": ("drive_account", "批量停用网盘账号"),
    "drive_account.batch_probe": ("drive_account", "批量检测网盘账号"),
    "drive_account.batch_delete": ("drive_account", "批量删除网盘账号"),
    "drive_account.batch_update_routing": ("drive_account", "批量更新网盘账号分流设置"),
    "drive_account.batch_import": ("drive_account", "批量导入网盘账号"),
    "drive_account.trash": ("drive_account", "移入网盘回收站"),
    "drive_account.trash.native_clean": ("drive_account", "清空网盘回收站"),
    "drive_account.trash.restore": ("drive_account", "还原网盘回收站文件"),
    "drive_account.soft_delete.purge": ("drive_account", "清理已删除的网盘文件"),
    "drive_account.115_life_check": ("drive_account", "检查115网盘动态"),
    "drive_account.115_life_delta": ("drive_account", "同步115网盘变动"),
    # 自动化工作流
    "workflow.create": ("workflow", "创建自动化工作流"),
    "workflow.update": ("workflow", "更新自动化工作流"),
    "workflow.toggle": ("workflow", "启用或停用自动化工作流"),
    "workflow.enable": ("workflow", "启用自动化工作流"),
    "workflow.disable": ("workflow", "停用自动化工作流"),
    "workflow.delete": ("workflow", "删除自动化工作流"),
    # 关键词订阅
    "keyword_subscription.create": ("keyword_subscription", "创建关键词订阅"),
    "keyword_subscription.update": ("keyword_subscription", "更新关键词订阅"),
    "keyword_subscription.toggle": ("keyword_subscription", "启用或停用关键词订阅"),
    "keyword_subscription.delete": ("keyword_subscription", "删除关键词订阅"),
    # 求片申请
    "subreq.create": ("subreq", "提交求片申请"),
    "subreq.approve": ("subreq", "通过求片申请"),
    "subreq.reject": ("subreq", "拒绝求片申请"),
    "subreq.delete": ("subreq", "删除求片申请"),
    "subreq.settings": ("subreq", "更新求片申请设置"),
    "subreq.settings.update": ("subreq", "更新求片申请设置"),
    "subreq.channel.update": ("subreq", "更新求片渠道"),
    # 分类规则
    "category_rules.update": ("category_rules", "更新分类规则"),
    # 识别词
    "identify_words.update": ("identify_words", "更新识别词"),
    # 资源搜索
    "resource_search.juying.checkin": ("resource_search", "聚影签到"),
    "resource_search.re0.checkin": ("resource_search", "影巢签到"),
    "resource_search.re0.update": ("resource_search", "更新影巢搜索设置"),
    "resource_search.re0.settings.update": ("resource_search", "更新影巢搜索源设置"),
    "resource_search.settings.update": ("resource_search", "更新资源搜索设置"),
    # 资源搜索
    "search.settings.update": ("search", "更新搜索设置"),
    # 影巢
    "re0.settings.update": ("re0", "更新影巢设置"),
    # 监控整理
    "monitor_organize.rules.update": ("monitor_organize", "更新分类规则"),
    "monitor_organize.learned_aliases.settings.update": ("monitor_organize", "更新自动学习别名设置"),
    "monitor_organize.learned_aliases.promote": ("monitor_organize", "采纳已学习的别名"),
    "monitor_organize.learned_aliases.delete": ("monitor_organize", "删除已学习的别名"),
    "monitor_organize.learned_aliases.unblock": ("monitor_organize", "解除别名屏蔽"),
    "monitor_organize.learned_aliases.clear": ("monitor_organize", "清空已学习的别名"),
    "monitor_organize.source.create": ("monitor_organize", "添加监控来源"),
    "monitor_organize.source.update": ("monitor_organize", "更新监控来源"),
    "monitor_organize.source.delete": ("monitor_organize", "删除监控来源"),
    "monitor_organize.task.create": ("monitor_organize", "创建监控整理任务"),
    "monitor_organize.task.clone": ("monitor_organize", "复制监控整理任务"),
    "monitor_organize.task.update": ("monitor_organize", "更新监控整理任务"),
    "monitor_organize.task.delete": ("monitor_organize", "删除监控整理任务"),
    "monitor_organize.task.plan": ("monitor_organize", "预览整理计划"),
    "monitor_organize.task.apply": ("monitor_organize", "执行整理计划"),
    "monitor_organize.task.stop": ("monitor_organize", "停止监控整理任务"),
    "monitor_organize.item.override": ("monitor_organize", "手动调整整理结果"),
    "monitor_organize.item.batch_override": ("monitor_organize", "批量调整整理结果"),
    "monitor_organize.item.identify_override": ("monitor_organize", "手动更正识别结果"),
    "monitor_organize.item.vision_identify": ("monitor_organize", "通过画面识别影片"),
    "monitor_organize.override.delete": ("monitor_organize", "删除手动调整记录"),
    "monitor_organize.identify_cache.purge": ("monitor_organize", "清空识别缓存"),
    "monitor_organize.renumber": ("monitor_organize", "重新编号剧集"),
    "monitor_organize.naming_center.update": ("monitor_organize", "更新命名设置"),
    # 订阅
    "subscription.douban.create": ("subscription", "创建豆瓣订阅"),
    "subscription.douban.update": ("subscription", "更新豆瓣订阅"),
    "subscription.douban.delete": ("subscription", "删除豆瓣订阅"),
    "subscription.douban.sync": ("subscription", "同步豆瓣订阅"),
    "subscription.douban.sync_due": ("subscription", "同步到期的豆瓣订阅"),
    "subscription.douban.create_task": ("subscription", "从豆瓣订阅创建任务"),
    "subscription.moviepilot.create": ("subscription", "创建 MoviePilot 订阅"),
    "subscription.moviepilot.update": ("subscription", "更新 MoviePilot 订阅"),
    "subscription.moviepilot.delete": ("subscription", "删除 MoviePilot 订阅"),
    "subscription.moviepilot.pull": ("subscription", "拉取 MoviePilot 订阅"),
    "subscription.moviepilot.create_task": ("subscription", "从 MoviePilot 订阅创建任务"),
    # 磁力订阅
    "magnet_subscription.create": ("magnet_subscription", "创建磁力订阅"),
    "magnet_subscription.update": ("magnet_subscription", "更新磁力订阅"),
    "magnet_subscription.delete": ("magnet_subscription", "删除磁力订阅"),
    "magnet_subscription.run": ("magnet_subscription", "运行磁力订阅"),
    # 离线任务
    "offline_task.create": ("offline_task", "创建离线任务"),
    "offline_task.submit": ("offline_task", "提交离线任务"),
    "offline_task.delete": ("offline_task", "删除离线任务"),
    # 离线广告过滤
    "offline_ad_filter.update": ("offline_ad_filter", "更新离线广告过滤设置"),
    "offline_ad_filter.run": ("offline_ad_filter", "过滤离线文件中的广告"),
    # 追剧任务
    "task.auto_search": ("task", "自动搜索追剧资源"),
    "task.batch.enable": ("task", "批量启用追剧任务"),
    "task.batch.pause": ("task", "批量暂停追剧任务"),
    "task.batch.delete": ("task", "批量删除追剧任务"),
    "task.shareurls_check": ("task", "检查分享链接"),
    "task.gap_fill.update": ("task", "更新缺集补全设置"),
    "task.clone": ("task", "复制追剧任务"),
    "task.shareurl_rollback": ("task", "恢复原分享链接"),
    "task.quality.flush_pending": ("task", "处理等待中的画质升级"),
    "task.run_all": ("task", "运行全部追剧任务"),
    # 智能助手
    "ai_agent.settings_update": ("ai_agent", "更新智能助手设置"),
    "ai_agent.wecom_update": ("ai_agent", "更新智能助手企业微信设置"),
    "ai_agent.wecom.update": ("ai_agent", "更新企业微信应用"),
    "ai_agent.drive_account.status": ("ai_agent", "更改网盘账号状态"),
    "ai_agent.drive_account.default": ("ai_agent", "设置默认网盘账号"),
    "ai_agent.notifications.update": ("ai_agent", "更新助手通知设置"),
    "ai_agent.trigger_visual_workflow": ("ai_agent", "运行自动化工作流"),
    "ai_agent.cleanup_cas_or_replica_cache": ("ai_agent", "清理播放文件或副本缓存"),
    "ai_agent.approve": ("ai_agent", "批准助手操作"),
    "ai_agent.reject": ("ai_agent", "拒绝助手操作"),
    # 登录凭据
    "credentials.rotate.jwt_secret_key": ("credentials", "更换登录签名密钥"),
    "credentials.rotate.strm_signing_key": ("credentials", "更换播放签名密钥"),
    "credentials.rotate.refresh_token_pepper": ("credentials", "更换登录续期校验密钥"),
    "credentials.rotate.internal_runtime_notify_token": ("credentials", "更换内部通知密钥"),
    "credentials.cleanup_legacy": ("credentials", "清理旧版登录凭据"),
    "credentials.encrypt_plaintext": ("credentials", "加密明文凭据"),
    "credentials.cleanup_undecryptable": ("credentials", "清理无法解密的凭据"),
    # 播放与同步
    "dl302.cas.batch_delete": ("dl302", "批量删除播放缓存文件"),
    "dl302.cas.automation.update": ("dl302", "更新自动缓存设置"),
    "dl302.cas.automation.run": ("dl302", "运行自动缓存任务"),
    "dl302.cas.pause": ("dl302", "暂停播放缓存任务"),
    "dl302.cas.resume": ("dl302", "继续播放缓存任务"),
    "dl302.cas.cancel": ("dl302", "取消播放缓存任务"),
    "dl302.cas.submit": ("dl302", "提交播放缓存任务"),
    "dl302.cas.migrate_legacy": ("dl302", "迁移旧版播放缓存"),
    "dl302.cas.purge": ("dl302", "清理无用播放缓存"),
    "dl302.cas.delete": ("dl302", "删除播放缓存"),
    "dl302.cas.remove_account": ("dl302", "移除缓存网盘账号"),
    "dl302.static_probe.update": ("dl302", "更新静态媒体库检查设置"),
    "dl302.static_probe.run": ("dl302", "检查静态媒体库"),
    "dl302.strm.backfill_nfo": ("dl302", "补全影片信息文件"),
    "dl302.strm.delete_sync.quick_enable": ("dl302", "启用同步删除"),
    "dl302.strm.generate": ("dl302", "生成串流文件"),
    "dl302.strm.health_check": ("dl302", "检查串流文件"),
    "dl302.strm.rewrite_prefix": ("dl302", "修改串流地址前缀"),
    "dl302.strm.reconcile": ("dl302", "核对串流文件"),
    "dl302.strm.sync.full": ("dl302", "全量同步串流文件"),
    "dl302.strm.sync.incremental": ("dl302", "增量同步串流文件"),
    "dl302.strm.sync.job.full": ("dl302", "提交串流文件全量同步任务"),
    "dl302.strm.sync.job.incremental": ("dl302", "提交串流文件增量同步任务"),
    "dl302.strm.sync.job.pause": ("dl302", "暂停串流同步任务"),
    "dl302.strm.sync.account.pause": ("dl302", "暂停网盘账号的串流同步"),
    "dl302.strm.mirror_sidecars": ("dl302", "同步字幕和附属文件"),
    "dl302.reconcile.generate_missing_strm": ("dl302", "补齐缺少的串流文件"),
    "dl302.reconcile.trash_orphans": ("dl302", "将失效的串流文件移入回收站"),
    "dl302.reconcile.refresh_targets": ("dl302", "刷新媒体库目标"),
    "dl302.routing_workbench.replica_cleanup": ("dl302", "清理播放副本"),
    "dl302.routing_workbench.release_leases": ("dl302", "释放账号占用"),
    "dl302.routing_workbench.replica_retry": ("dl302", "重试播放副本任务"),
    "dl302.routing_workbench.replica_cancel": ("dl302", "取消播放副本任务"),
    "dl302.routing_workbench.drive_tuning": ("dl302", "调整网盘分流参数"),
    "dl302.routing_workbench.update": ("dl302", "更新播放分流设置"),
    "dl302.routing_workbench.role": ("dl302", "设置网盘账号角色"),
    "dl302.routing_workbench.auto_assign": ("dl302", "自动分配播放账号"),
    "dl302.basic_deployment.update": ("dl302", "更新播放基础设置"),
    "dl302.config.update": ("dl302", "更新播放和串流设置"),
    # 扩展
    "extensions.builtin.toggle": ("extensions", "启用或停用内置扩展"),
    # 影巢
    "hdhive.account.create": ("hdhive", "添加影巢账号"),
    "hdhive.account.update": ("hdhive", "更新影巢账号"),
    "hdhive.account.delete": ("hdhive", "删除影巢账号"),
    "hdhive.account.checkin": ("hdhive", "影巢账号签到"),
    "hdhive.account.unlock": ("hdhive", "解锁影巢资源"),
    # 媒体库管理
    "library_admin.emby_drift.refresh_emby": ("library_admin", "刷新 Emby 媒体库"),
    "library_admin.emby_drift.prune_stale_cache": ("library_admin", "清理过期的媒体库缓存"),
    "library_admin.emby_webhook_update": ("library_admin", "更新 Emby 事件通知设置"),
    "library_admin.delete": ("library_admin", "删除媒体库文件"),
    # 媒体库迁移
    "library_migrate.cancel": ("library_migrate", "取消媒体库迁移"),
    "library_migrate.submit": ("library_migrate", "提交媒体库迁移"),
    # 媒体库去重
    "library_dedup.execute": ("library_dedup", "执行媒体库去重"),
    "library_dedup.pause": ("library_dedup", "暂停媒体库去重"),
    # 蓝光迁移
    "bluray_migrate.execute": ("bluray_migrate", "执行蓝光迁移"),
    "bluray_migrate.pause": ("bluray_migrate", "暂停蓝光迁移"),
    # 媒体库检查
    "library_health.scan": ("library_health", "扫描媒体库"),
    "library_health.sync_mediainfo": ("library_health", "同步媒体信息"),
    # 媒体服务器
    "media_target.create": ("media_target", "添加媒体服务器"),
    "media_target.update": ("media_target", "更新媒体服务器"),
    "media_target.delete": ("media_target", "删除媒体服务器"),
    "media_target.test": ("media_target", "测试媒体服务器连接"),
    "media_target.refresh": ("media_target", "刷新媒体服务器"),
    # 音乐串流
    "music_strm.config.update": ("music_strm", "更新音乐串流设置"),
    # 通知
    "notify.templates.update": ("notify", "更新通知模板"),
    "notify.templates.reset": ("notify", "重置通知模板"),
    "notify.daily_digest.send": ("notify", "发送每日摘要"),
    "notify.risk_alerts.update": ("notify", "更新风险提醒设置"),
    # 文件整理
    "organize_hub.records.ignore": ("organize_hub", "忽略整理记录"),
    "organize_hub.files.evict_ghost": ("organize_hub", "清理失效的文件记录"),
    "organize_hub.files.mkdir": ("organize_hub", "创建文件夹"),
    "organize_hub.files.rename": ("organize_hub", "重命名文件"),
    "organize_hub.files.delete.record_only": ("organize_hub", "仅删除文件记录"),
    "organize_hub.files.delete.record_and_media": ("organize_hub", "删除文件记录和媒体"),
    "organize_hub.files.delete.thorough": ("organize_hub", "彻底删除文件和关联记录"),
    "organize_hub.records.delete.record_only": ("organize_hub", "仅删除整理记录"),
    "organize_hub.records.delete.record_and_media": ("organize_hub", "删除整理记录和媒体"),
    "organize_hub.records.delete.thorough": ("organize_hub", "彻底删除整理记录和关联文件"),
    "organize_hub.manual_organize.apply_async": ("organize_hub", "提交手动整理任务"),
    "organize_hub.manual_organize.apply": ("organize_hub", "执行手动整理"),
    "organize_hub.manual_organize.cancel": ("organize_hub", "取消手动整理"),
    "organize_hub.manual_organize.rollback": ("organize_hub", "撤销手动整理"),
    "organize_hub.manual_scrape": ("organize_hub", "手动获取媒体资料"),
    # 网络连接
    "outbound.proxy.update": ("outbound", "更新网络代理"),
    "outbound.proxy.test": ("outbound", "测试网络代理"),
    # 插件
    "plugin.upload": ("plugin", "上传插件"),
    "plugin.market_sources.update": ("plugin", "更新插件市场来源"),
    "plugin.market.install": ("plugin", "从市场安装插件"),
    "plugin.delete": ("plugin", "删除插件"),
    "plugin.schedule.run": ("plugin", "运行插件定时任务"),
    # 调度限额
    "scheduler_quota.update": ("scheduler_quota", "更新调度限额"),
    "scheduler_quota.pause": ("scheduler_quota", "暂停调度"),
    "scheduler_quota.resume": ("scheduler_quota", "恢复调度"),
    # 媒体资料
    "strm_scrape.refresh_index": ("strm_scrape", "刷新媒体资料索引"),
    "strm_scrape.run": ("strm_scrape", "批量获取媒体资料"),
    "strm_scrape.item.scrape": ("strm_scrape", "获取单项媒体资料"),
    # 同步插件
    "sync_plugin.upload": ("sync_plugin", "上传同步插件"),
    "sync_plugin.delete": ("sync_plugin", "删除同步插件"),
    # 系统设置
    "system_settings.login_background.update": ("system_settings", "更新登录背景"),
    "system_settings.drama_quality_policy.update": ("system_settings", "更新追剧画质策略"),
    "system_settings.memory_profile.update": ("system_settings", "更新内存使用设置"),
    # 电报
    "telegram.bot.config.update": ("telegram", "更新电报机器人设置"),
    "telegram.user_monitor.config.update": ("telegram", "更新电报监听设置"),
    "telegram.user_monitor.logout": ("telegram", "退出电报账号"),
    "telegram.user_monitor.login": ("telegram", "登录电报账号"),
    "telegram.user_monitor.resolve_chat": ("telegram", "查找电报会话"),
    # 任务模板
    "template.create": ("template", "创建任务模板"),
    "template.instantiate": ("template", "从模板创建任务"),
    "template.delete": ("template", "删除任务模板"),
    # 网络文件服务
    "webdav.config.update": ("webdav", "更新网络文件服务设置"),
    "webdav.account.create": ("webdav", "创建网络文件服务账号"),
    "webdav.account.update": ("webdav", "更新网络文件服务账号"),
    "webdav.account.delete": ("webdav", "删除网络文件服务账号"),
    # 网盘协议设置
    "drive_protocol_overrides.delete": ("drive_protocol_overrides", "删除自定义网盘协议设置"),
    "drive_protocol_overrides.replace": ("drive_protocol_overrides", "替换网盘协议设置"),
    # 设备授权
    "license.activate": ("license", "激活设备授权"),
    "license.heartbeat": ("license", "检查设备授权"),
    "license.devices": ("license", "查看授权设备"),
    "license.self_unbind": ("license", "解绑授权设备"),
    "license.swap": ("license", "更换授权设备"),
    "license.takeover": ("license", "接管设备授权"),
    "license.deactivate": ("license", "停用设备授权"),
    "license.rules_bundle.rollback": ("license", "回退规则包"),
    "license.rules_bundle.manual_rule": ("license", "保存手动规则"),
    "license.rules_bundle.refresh_tuf": ("license", "安全更新规则包"),
    "license.rules_bundle.refresh": ("license", "更新规则包"),
}


def category_of(action: str) -> str:
    """由 action 解析业务分类：优先注册表，其次取 action 的第一段前缀。"""
    meta = AUDIT_ACTIONS.get(action)
    if meta:
        return meta[0]
    return (action or "").split(".", 1)[0] or "other"


def action_label(action: str) -> str:
    """助手审批动作会附上工具名称，展示时只使用已登记的中文名。"""
    if action and action.startswith(("ai_agent.approve.", "ai_agent.reject.")):
        action = ".".join(action.split(".", 2)[:2])
    meta = AUDIT_ACTIONS.get(action)
    return meta[1] if meta else "系统操作"


def category_label(category: str) -> str:
    return CATEGORIES.get(category, "系统")


def target_label(target_type: str | None, target_id: Any = None) -> str | None:
    if not target_type:
        return None
    if target_type == "monitor_organize" and target_id == "global_identify_words":
        return "识别词"
    if target_type == "resource_search_source":
        return {"re0": "影巢搜索源", "juying": "聚影搜索源"}.get(str(target_id), "搜索源")
    if target_type == "subreq" and target_id == "global":
        return "求片申请设置"
    return TARGET_LABELS.get(target_type, "系统")


def _summary(action: str, name: str | None, success: bool, enabled: bool | None = None) -> str:
    label = action_label(action)
    if enabled is not None and action.endswith(".toggle"):
        label = ("启用" if enabled else "停用") + category_label(category_of(action))
    if name:
        label = f"{label}「{name}」"
    return label if success else f"{label}（失败）"


def display_fields(row: AuditLog) -> tuple[str | None, str]:
    """只转换旧接口拼出的摘要和目标，保留业务自己写的说明。"""
    kind = row.target_type
    raw_target = f"{kind} #{row.target_id}" if kind else f"#{row.target_id}"
    name = None if row.target_name in (kind, raw_target) else row.target_name
    summary = row.summary or ""
    original = summary.removesuffix("（失败）")
    if (
        original in ("", "其他操作", row.action, kind, raw_target)
        or original.startswith(f"{row.action}（")
        or (kind and f"（{kind} #" in original)
        or (not kind and original.endswith(f" {raw_target}"))
    ):
        summary = _summary(row.action, name, row.success)
    return name or target_label(kind, row.target_id), summary


def scrub_history(text: str | None) -> str | None:
    """旧记录可能早于写入脱敏规则，读取时保留完整的脱敏文本。"""
    return _clean(text, sys.maxsize)


def _audit_outcome():
    """筛选、列表和详情共用判定规则。成功记录也可能写有“无新增”。"""
    skipped = (func.trim(func.coalesce(AuditLog.error_message, "")) == "") & or_(
        AuditLog.summary.contains("跳过"), AuditLog.summary.contains("无新增"),
    )
    return case((AuditLog.success.is_(True), "success"), (skipped, "skipped"), else_="failed")


def _audit_search(q: str):
    needle = q.casefold()
    actions = {code for code, (_, label) in AUDIT_ACTIONS.items() if needle in label.casefold()}
    # 新旧接口分别用“更改网盘账号状态”和“启用或停用网盘账号”表示同一操作。
    status_actions = {"drive_account.status", "drive_account.toggle"}
    if actions & status_actions:
        actions.update(status_actions)
    targets = [code for code, label in TARGET_LABELS.items() if needle in label.casefold()]
    matches = [column.contains(q) for column in (
        AuditLog.summary, AuditLog.action, AuditLog.target_type, AuditLog.target_id,
        AuditLog.target_name, AuditLog.actor_username, AuditLog.error_message,
    )]
    if actions:
        matches.append(AuditLog.action.in_(actions))
    if targets:
        matches.append(AuditLog.target_type.in_(targets))
    return or_(*matches)


def query_audit_logs(
    db: Session, *, page: int, page_size: int, q: str | None, action: str | None,
    category: str | None, source: str | None, success: bool | None, outcome: AuditOutcome | None,
    target_type: str | None, target_id: str | None,
):
    """先按同一组条件统计和分页，列表不读取详情正文。"""
    filters = []
    if keyword := (q or "").strip():
        filters.append(_audit_search(keyword))
    for column, value in (
        (AuditLog.action, action), (AuditLog.category, category), (AuditLog.target_type, target_type),
    ):
        if codes := _split_multi(value):
            filters.append(column.in_(codes))
    if target := (target_id or "").strip():
        filters.append(AuditLog.target_id == target)
    if (source or "").strip() == "none":
        filters.append(AuditLog.source.is_(None))
    elif sources := _split_multi(source):
        filters.append(AuditLog.source.in_(sources))
    if success is not None:
        filters.append(AuditLog.success.is_(success))
    result = _audit_outcome()
    if outcome is not None:
        filters.append(result == outcome)

    total = db.scalar(select(func.count()).select_from(AuditLog).where(*filters))
    has_detail = func.coalesce(func.length(AuditLog.detail), 0) > 0
    stmt = (
        select(AuditLog, has_detail, result).options(defer(AuditLog.detail))
        .where(*filters).order_by(AuditLog.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )
    return db.execute(stmt).all(), total


def audit_log_detail(db: Session, log_id: int):
    return db.execute(select(AuditLog, _audit_outcome()).where(AuditLog.id == log_id)).one_or_none()


def source_label(source: str | None) -> str | None:
    if not source:
        return None
    return SOURCES.get(source, source)


def action_registry() -> dict[str, Any]:
    """供前端过滤/展示使用的注册表快照。"""
    return {
        "actions": [
            {"code": code, "label": label, "category": cat, "category_label": category_label(cat)}
            for code, (cat, label) in AUDIT_ACTIONS.items()
        ],
        "categories": dict(CATEGORIES),
        "sources": dict(SOURCES),
    }


def changed_field_labels(
    before: Mapping[str, Any], after: Mapping[str, Any], labels: Mapping[str, str]
) -> list[str]:
    """比较 before/after，返回发生变化字段的中文标签列表（按 labels 声明顺序）。

    仅考虑出现在 after 中的字段；值未变化的忽略。
    """
    changed: list[str] = []
    for key, label in labels.items():
        if key not in after:
            continue
        if before.get(key) != after.get(key):
            changed.append(label)
    return changed


# ==================== 内部写入 ====================
def _clean(text: Any, limit: int) -> str | None:
    return None if text is None else scrub_sensitive_text(str(text), max_len=limit)


def _truncate_detail(detail: str | None) -> str | None:
    if not detail:
        return detail
    detail = scrub_sensitive_text(str(detail), max_len=max(len(str(detail)) * 2, _DETAIL_LIMIT))
    if len(detail) <= _DETAIL_LIMIT:
        return detail
    keep = _DETAIL_LIMIT - 64
    head = detail[: keep // 2]
    tail = detail[-(keep // 2):]
    omitted = len(detail) - len(head) - len(tail)
    return f"{head}\n……（省略 {omitted} 字）……\n{tail}"


def _actor_fields(actor: Any) -> tuple[str, int | None, str | None]:
    """解析操作方 → (actor_type, actor_user_id, actor_username)。"""
    if actor is None:
        return "user", None, None
    if isinstance(actor, SystemActor):
        return "system", None, actor.username
    # ORM User（鸭子类型）
    uid = getattr(actor, "id", None)
    uname = getattr(actor, "username", None)
    return "user", uid, uname


def _build_row(
    *,
    actor: Any,
    action: str,
    summary: str,
    target_type: str | None,
    target_id: Any,
    target_name: str | None,
    source: str | None,
    detail: str | None,
    success: bool,
    error_message: str | None,
    ip: str | None,
) -> AuditLog:
    actor_type, actor_user_id, actor_username = _actor_fields(actor)
    return AuditLog(
        actor_type=actor_type,
        actor_user_id=actor_user_id,
        actor_username=_clean(actor_username, 64),
        source=_clean(source, 32),
        category=_clean(category_of(action), 32),
        action=_clean(action, 96),
        target_type=_clean(target_type, 64),
        target_id=_clean(target_id, 64),
        target_name=_clean(target_name or target_label(target_type, target_id), 255),
        summary=_clean(summary, 512),
        detail=_truncate_detail(detail),
        ip=_clean(ip, 64),
        success=bool(success),
        error_message=_clean(error_message, 512),
    )


def audit_log(
    db: Session,
    *,
    actor: Any = None,
    action: str,
    summary: str = "",
    target_type: str | None = None,
    target_id: Any = None,
    target_name: str | None = None,
    source: str | None = None,
    detail: str | None = None,
    success: bool = True,
    error_message: str | None = None,
    ip: str | None = None,
    enabled: bool | None = None,
) -> None:
    """在给定事务内写入一条审计（不提交，由调用方提交）。"""
    if target_type and target_name in (target_type, f"{target_type} #{target_id}"):
        target_name = None
    if not summary:
        summary = _summary(action, target_name, success, enabled)
    db.add(
        _build_row(
            actor=actor,
            action=action,
            summary=summary,
            target_type=target_type,
            target_id=target_id,
            target_name=target_name,
            source=source,
            detail=detail,
            success=success,
            error_message=error_message,
            ip=ip,
        )
    )


def audit_log_standalone(
    *,
    actor: Any = None,
    action: str,
    summary: str = "",
    target_type: str | None = None,
    target_id: Any = None,
    target_name: str | None = None,
    source: str | None = None,
    detail: str | None = None,
    success: bool = True,
    error_message: str | None = None,
    ip: str | None = None,
) -> None:
    """在独立 Session 中写入一条审计并提交（供请求上下文之外的运行时使用）。"""
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            audit_log(
                db,
                actor=actor,
                action=action,
                summary=summary,
                target_type=target_type,
                target_id=target_id,
                target_name=target_name,
                source=source,
                detail=detail,
                success=success,
                error_message=error_message,
                ip=ip,
            )
            db.commit()
    except Exception as exc:  # 审计失败绝不影响主流程
        logger.warning("写入审计日志失败 action=%s err=%s", action, str(exc) or type(exc).__name__)


def actor_for_source(actor: Any, source: str | None) -> Any:
    """运行时兜底：未显式传 actor 时，按 source 选用对应系统操作方。"""
    if actor is not None:
        return actor
    return _SOURCE_ACTOR.get(source or "", AUTO_ACTOR)


class _UserActor:
    """轻量用户操作方：仅有 user_id/username（如流式 worker 中无 ORM 对象时）。"""

    def __init__(self, user_id: int | None, username: str | None) -> None:
        self.id = user_id
        self.username = username


def user_actor(user_id: int | None, username: str | None = None) -> _UserActor:
    return _UserActor(user_id, username)


# ==================== 兼容旧接口 ====================
def write_audit_log(
    db: Session,
    *,
    actor_user_id: int | None,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    target_name: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,  # v2 已不再持久化，保留形参兼容旧调用
    success: bool = True,
    detail: str | None = None,
) -> None:
    actor_username: str | None = None
    if actor_user_id is not None:
        try:
            from app.models.user import User

            user = db.get(User, actor_user_id)
            if user is not None:
                actor_username = getattr(user, "username", None)
        except Exception as exc:
            logger.warning("审计记录读取操作人失败，用户编号 %s，异常类型 %s", actor_user_id, type(exc).__name__)

    audit_log(
        db, actor=user_actor(actor_user_id, actor_username), action=action,
        target_type=target_type, target_id=target_id, target_name=target_name,
        detail=detail, ip=ip, success=success, error_message=None if success else detail or None,
    )
