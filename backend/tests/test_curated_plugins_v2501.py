"""v2.50.1 官方精选插件配方全量 AST 安全白名单、分类覆盖与实例化回归测试。"""

from __future__ import annotations

import ast
import types

from app.services.custom_plugins import scan_ast_security, validate_custom_plugin_source
from app.services.plugin_hub import _CURATED_RECIPES
from app.services.plugin_triggers import PLUGIN_CATEGORIES


def test_all_13_curated_recipes_pass_strict_ast_and_cover_all_6_categories():
    assert len(_CURATED_RECIPES) == 13
    keys = [str(r["plugin_key"]) for r in _CURATED_RECIPES]
    assert len(keys) == len(set(keys)), f"Duplicate curated plugin_key: {keys}"

    categories_seen = {str(r["category"]) for r in _CURATED_RECIPES}
    for cat in PLUGIN_CATEGORIES:
        assert cat in categories_seen, f"Missing curated recipe for category: {cat}"

    for recipe in _CURATED_RECIPES:
        code = str(recipe["code"])
        filename = str(recipe["filename"])

        tree = ast.parse(code)
        issues = scan_ast_security(tree)
        assert issues == [], f"{recipe['plugin_key']} failed strict AST scan: {issues}"

        meta = validate_custom_plugin_source(
            filename,
            code.encode("utf-8"),
            builtin_modules={"auto_unarchive", "openlist"},
            builtin_keys={"auto_unarchive", "openlist"},
        )
        assert meta.plugin_key == recipe["plugin_key"]
        assert meta.class_name, f"Missing class_name for {recipe['plugin_key']}"

        # 离线实例化校验：空配置应默认未激活（is_active == False）
        ns: dict = {}
        exec(compile(code, filename, "exec"), ns)
        cls = ns[meta.class_name]
        inst = cls()
        assert inst.is_active is False, f"{recipe['plugin_key']} should stay inactive on empty config"


def test_new_v2501_curated_recipes_smoke_run_with_mocked_requests(monkeypatch):
    calls: list[tuple[str, str]] = []

    class _Resp:
        ok = True
        status_code = 200
        text = "ok"

        def json(self):
            return {"MovieCount": 12, "SeriesCount": 5, "EpisodeCount": 88, "Items": [{"Name": "测试电影"}], "data": {"token": "ql-tok"}}

    def _fake_req(method, url, **kw):
        calls.append((method, str(url)))
        return _Resp()

    fake_requests = types.SimpleNamespace(
        get=lambda url, **kw: _fake_req("GET", url, **kw),
        post=lambda url, **kw: _fake_req("POST", url, **kw),
        put=lambda url, **kw: _fake_req("PUT", url, **kw),
        request=lambda m, url, **kw: _fake_req(m, url, **kw),
    )

    configs = {
        "emby_daily_digest": (
            {"server_url": "http://emby.local:8096", "api_key": "k1", "notify_webhook": "https://hook.example/1"},
            None,
        ),
        "subtitle_trigger_bridge": (
            {"provider": "bazarr", "server_url": "http://bazarr.local:6767", "api_key": "k2"},
            {"items": [{"title": "庆余年", "media_type": "tv", "dest_path": "/strm/tv/ep1.mkv"}]},
        ),
        "kodi_library_refresh": (
            {"server_url": "http://kodi.local:8080", "username": "kodi", "password": "pw"},
            {"items": [{"title": "测试"}]},
        ),
        "dingtalk_feishu_bot": (
            {"platform": "dingtalk", "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=abc", "secret": "SEC123"},
            {"applied_count": 1, "items": [{"title": "庆余年", "season": 1, "episode": 2}]},
        ),
        "gotify_ntfy_push": (
            {"provider": "gotify", "server_url": "http://gotify.local:8080", "access_token": "tok"},
            {"taskname": "庆余年", "savepath": "/影视/庆余年"},
        ),
        "homeassistant_announce": (
            {"ha_url": "http://ha.local:8123", "long_lived_token": "llt", "service_path": "notify/tv"},
            {"applied_count": 1, "items": [{"title": "庆余年"}]},
        ),
        "notion_media_database": (
            {"notion_token": "secret_123", "database_id": "db-1", "detail_property": "Detail"},
            {"items": [{"title": "庆余年", "season": 1, "episode": 1, "tmdb_id": 999, "dest_path": "/影视/庆余年"}]},
        ),
        "qinglong_batch_runner": (
            {
                "ql_url": "http://ql.local:5700",
                "ql_client_id": "cid",
                "ql_client_secret": "csec",
                "ql_cron_ids": "1,2",
                "checkin_urls": "https://site.example/sign",
                "notify_webhook": "https://hook.example/ql",
            },
            None,
        ),
    }

    by_key = {str(r["plugin_key"]): r for r in _CURATED_RECIPES}
    for key, (cfg, payload) in configs.items():
        recipe = by_key[key]
        ns: dict = {}
        exec(compile(str(recipe["code"]), str(recipe["filename"]), "exec"), ns)
        ns["requests"] = fake_requests
        cls_name = "".join(p.capitalize() for p in key.split("_"))
        inst = ns[cls_name](**cfg)
        assert inst.is_active is True, f"{key} should activate with config"
        before = len(calls)
        inst.run(payload)
        assert len(calls) > before, f"{key} did not emit expected outbound call"
