"""v2.9.2 定向回归测试：R2-61（内置聚合裸数组解析与过滤计数透明）+ R2-62（搜索异常脱敏控长）+ R2-64（库内重整综艺保护与双端重名冲突防护）。"""

from __future__ import annotations

import logging
import requests

from app.models.drive_account import DriveAccount
from app.services import resource_search, resource_search_providers as rsp
from app.services.library_repair import service as lr_service
from app.services.monitor_organize import identify


def test_r2_61_net_provider_bare_list_health_and_transparent_filter(db_session, monkeypatch) -> None:
    """R2-61: 内置聚合兼容裸数组/包装列表；探活返回 ok=true 与条数；搜索透明汇报无对应网盘账号的过滤条数。"""
    # 1. 三种形状兼容性
    raw_items = [
        {"taskname": "夜曲(2026) 更06集", "shareurl": "https://pan.quark.cn/s/d1bcfe07d708", "type": "quark", "verify": False},
        {"taskname": "夜曲(2026) 4K", "shareurl": "https://pan.quark.cn/s/d1bcfe07d709", "type": "quark", "verify": False},
        {"taskname": "夜曲 百度", "shareurl": "https://pan.baidu.com/s/1abc?pwd=Qiye", "type": "baidupan", "verify": False},
        {"taskname": "夜曲 迅雷", "shareurl": "https://pan.xunlei.com/s/1xyz", "type": "xunlei", "verify": False},
    ]
    parsed_bare = rsp.extract_net_search_items(raw_items)
    assert parsed_bare is not None and len(parsed_bare) == 4
    assert parsed_bare[2]["drive_type"] == "baidu"
    assert rsp.extract_net_search_items({"data": raw_items}) is not None
    assert rsp.extract_net_search_items({"items": raw_items}) is not None
    assert rsp.extract_net_search_items({"code": 0, "data": {"list": raw_items}}) is not None
    assert rsp.extract_net_search_items({"code": 500, "msg": "error"}) is None

    # 2. 探活 + 实际搜索闭环
    import json as _json

    raw_bytes = _json.dumps(raw_items, ensure_ascii=False).encode("utf-8")

    class _FakeResp:
        status_code = 200
        text = raw_bytes.decode("utf-8")
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return raw_items

        def iter_content(self, chunk_size: int = 65536):
            yield raw_bytes

        def close(self) -> None:
            return None

    rows = resource_search.ensure_default_sources(db_session)
    for k, r in rows.items():
        r.enabled = k == "net"
    db_session.add(DriveAccount(name="夸克主力", drive_type="quark", cookie="k=v", enabled=True, runtime_status="active"))
    db_session.commit()
    resource_search.clear_suggestions_cache()
    resource_search.reset_search_circuit_breakers()

    monkeypatch.setattr(rsp.requests, "get", lambda *a, **k: _FakeResp())
    monkeypatch.setattr(rsp.requests, "request", lambda *a, **k: _FakeResp())
    monkeypatch.setattr(resource_search.requests, "get", lambda *a, **k: _FakeResp())
    monkeypatch.setattr(resource_search.requests, "request", lambda *a, **k: _FakeResp())
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda url, **k: url)

    health = resource_search.probe_resource_search_health(db_session)
    net_h = next(s for s in health["sources"] if s["key"] == "net")
    assert net_h["ok"] is True
    assert net_h["item_count"] == 4
    assert "4 条" in str(net_h.get("message") or "")

    items, _updated, msg = resource_search.fetch_task_suggestions(db_session, "夜曲", 0, refresh=True)
    assert len(items) == 2
    assert all(it.get("source") == "内置聚合" for it in items)
    assert msg is not None
    assert "已过滤 2 条（无对应网盘账号）" in msg
    assert "搜索源异常" not in msg


def test_r2_62_search_errors_never_leak_urls_json_or_pwd(db_session, monkeypatch, caplog) -> None:
    """R2-62: 异常响应/死端口绝不把 URL、JSON 片段或 ?pwd= 拼进用户可见文案，调试日志可查且总长受控。"""
    caplog.set_level(logging.DEBUG, logger="app.services.resource_search_providers")

    class _LeakResp:
        status_code = 200
        text = '{"unexpected": true, "url": "https://pan.baidu.com/s/1xxx?pwd=Qiye"}'
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {"unexpected": True, "url": "https://pan.baidu.com/s/1xxx?pwd=Qiye"}

        def iter_content(self, chunk_size: int = 65536):
            yield self.text.encode("utf-8")

        def close(self) -> None:
            return None

    rows = resource_search.ensure_default_sources(db_session)
    for k, r in rows.items():
        r.enabled = k in ("net", "pansou")
    rows["pansou"].config_json = '{"server": "http://192.168.1.50:59999"}'
    db_session.add(DriveAccount(name="夸克主力", drive_type="quark", cookie="k=v", enabled=True, runtime_status="active"))
    db_session.commit()
    resource_search.clear_suggestions_cache()
    resource_search.reset_search_circuit_breakers()

    def _fake_get(url, *args, **kwargs):
        if "192.168.1.50:59999" in str(url):
            raise requests.ConnectionError("HTTPConnectionPool(host='192.168.1.50', port=59999): Max retries exceeded with url: /api/search?pwd=Secret")
        return _LeakResp()

    def _fake_request(method, url, *args, **kwargs):
        return _fake_get(url, *args, **kwargs)

    monkeypatch.setattr(rsp.requests, "get", _fake_get)
    monkeypatch.setattr(rsp.requests, "request", _fake_request)
    monkeypatch.setattr(resource_search.requests, "get", _fake_get)
    monkeypatch.setattr(resource_search.requests, "request", _fake_request)
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda url, **k: url)

    _items, _updated, msg = resource_search.fetch_task_suggestions(db_session, "末世行者", 0, refresh=True)
    assert msg is not None
    assert "https://" not in msg and "http://" not in msg
    assert "pwd=" not in msg and "Qiye" not in msg
    assert "{" not in msg and "[" not in msg
    assert len(msg) <= 220

    # 探活错误同样不得泄露敏感信息
    health = resource_search.probe_resource_search_health(db_session)
    net_h = next(s for s in health["sources"] if s["key"] == "net")
    assert net_h["ok"] is False
    err_text = str(net_h.get("error") or "")
    assert "pwd=" not in err_text and "https://" not in err_text and "{" not in err_text
    assert any("search_provider_error" in rec.message for rec in caplog.records)


def test_r2_64_variety_protection_and_dual_end_conflict_guard(fake_adapter, db_session, monkeypatch) -> None:
    """R2-64: 默认跳过综艺；显式 include_variety=true 保留原文件名防多版本撞车；双端重名冲突一律降级/拦截不丢数据。"""
    # 构造《后会友期》多版本综艺 + 正常剧集《夜曲 (2026)》
    variety_files = [
        "/媒体库/电视剧/综艺/后会友期/2026.10.22_沉浸版第1期_4K.mp4",
        "/媒体库/电视剧/综艺/后会友期/2026.10.22_第1期_4K.mp4",
        "/媒体库/电视剧/综艺/后会友期/2026.10.22_加更版第1期_4K.mp4",
        "/媒体库/电视剧/综艺/后会友期/2026.10.22_抢鲜版第1期_4K.mp4",
        "/媒体库/电视剧/综艺/后会友期/第3期（上）.mp4",
        "/媒体库/电视剧/综艺/后会友期/第3期（下）.mp4",
        "/媒体库/电视剧/综艺/后会友期/11.26上.mp4",
        "/媒体库/电视剧/综艺/后会友期/11.26下.mp4",
    ]
    for p in variety_files:
        fake_adapter.add_file(p, size=4096)
    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E01.mkv", size=4096)

    monkeypatch.setattr(
        identify,
        "tmdb_search",
        lambda db, q, search_type="multi", year=None: (
            True,
            (
                [{"id": 292741, "media_type": "tv", "name": "夜曲", "first_air_date": "2026-01-01"}]
                if "夜曲" in q
                else [{"id": 300001, "media_type": "tv", "name": "后会友期", "first_air_date": "2026-01-01"}]
            ),
            1,
            1,
            1,
        ),
    )
    monkeypatch.setattr(
        identify,
        "_fetch_details",
        lambda db, media_type, tmdb_id: (
            {"name": "夜曲", "first_air_date": "2026-01-01", "genres": []}
            if int(tmdb_id) == 292741
            else {"name": "后会友期", "first_air_date": "2026-01-01", "genres": [{"id": 10764}]}
        ),
    )

    # 1. 默认 preview（include_variety=False）：综艺全部跳过，0 move，无任何重复 dst_path，连续两次幂等
    p1 = lr_service.preview_library_repair(db_session, root="/媒体库", adapter_override=fake_adapter, ai_enabled=False)
    p2 = lr_service.preview_library_repair(db_session, root="/媒体库", adapter_override=fake_adapter, ai_enabled=False)
    assert p1["include_variety"] is False
    assert p1["skipped_variety"] == len(variety_files)
    assert p1["summary"]["move"] == 0
    assert p1["summary"]["same"] == len(variety_files) + 1
    assert p1["summary"] == p2["summary"]

    # 对默认计划执行 apply：综艺零改动
    applied_default = lr_service.apply_library_repair(
        db_session, plan_id=p1["plan_id"], refresh_strm=False, adapter_override=fake_adapter
    )
    assert applied_default["moved"] == 0
    assert applied_default["renamed"] == 0

    # 2. 显式 include_variety=True：保留原文件名（8 个文件 8 个不同目标名，绝不撞成 1 个），0 重复 dst_path
    p_inc = lr_service.preview_library_repair(
        db_session, root="/媒体库", include_variety=True, adapter_override=fake_adapter, ai_enabled=False
    )
    assert p_inc["include_variety"] is True
    assert p_inc["skipped_variety"] == 0
    actionable_dsts = [it["dst_path"] for it in p_inc["items"] if it["action"] in ("rename_only", "move", "merge")]
    assert len(actionable_dsts) == len(set(actionable_dsts))

    # 3. 预览端 + 执行端双端重名冲突防护：两个不同源文件映射到完全相同的 dst_path → 预览全部降级 conflict，执行端直接拦截不落盘
    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲/Season 01/夜曲.S01E05.1080p.mkv", size=2048)
    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲 (Nocturne)/Season 01/夜曲.S01E05.2160p.mkv", size=4096)
    p_dup = lr_service.preview_library_repair(
        db_session, root="/媒体库", scope="电视剧/未分类", adapter_override=fake_adapter, ai_enabled=False
    )
    dup_items = [it for it in p_dup["items"] if "S01E05" in it["old_name"]]
    assert len(dup_items) == 2
    assert all(it["action"] == "conflict" and it["selected"] is False for it in dup_items)
    assert all("目标名冲突" in it["reason"] for it in dup_items)

    # 即使绕过 preview 直接向 apply 传入两条指向同一 dst_path 的 move，执行端也必须全部拦截
    calls_before = len(fake_adapter.calls)
    crafted = [
        {
            "src_fid": dup_items[0]["src_fid"],
            "src_path": dup_items[0]["src_path"],
            "dst_path": "/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E05.mkv",
            "action": "move",
        },
        {
            "src_fid": dup_items[1]["src_fid"],
            "src_path": dup_items[1]["src_path"],
            "dst_path": "/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E05.mkv",
            "action": "move",
        },
    ]
    applied_dup = lr_service.apply_library_repair(
        db_session, items=crafted, root="/媒体库", refresh_strm=False, adapter_override=fake_adapter
    )
    assert applied_dup["moved"] == 0
    assert applied_dup["conflicts"] == 2
    assert applied_dup["failed"] == 2
    assert len(fake_adapter.calls) == calls_before
