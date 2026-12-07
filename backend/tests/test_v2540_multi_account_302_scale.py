"""v2.54.0 回归测试：数十个 115/123 账号 × 30-50 并发 302 播放高性能引擎、Sticky-IP 副本均衡与批量运维。"""

from __future__ import annotations

import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.extensions.adapters.adapter_factory import AccountManager, AdapterFactory
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.extensions.runtime.drive_op import PRIORITY_PLAYBACK, PriorityDrivePacer
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl2_redirect, dl302_settings
from app.services.dl2_redirect_parts.pool_cache import (
    dl2_account_snapshot,
    dl2_path_meta_cache,
    get_dl2_playback_thread_count,
    mask_proxy_url,
    normalize_account_proxy_url,
)
from app.services.dl2_redirect_parts.primitives import (
    DirectLink,
    _compute_link_expires_at,
    _parse_url_expiry,
    dl2_adapter_cache,
    dl2_link_cache,
)
from app.services.dl2_redirect_parts.router import _Dl2AccountRouter
from app.services.dl2_reverse_proxy import extract_dl_target_with_anchors_from_url
from app.services.drive_account_lsdir_cache import (
    get_all_drive_accounts_lsdir_cache_stats_batch,
    upsert_drive_account_lsdir_items,
)
from app.services.drive_accounts import (
    batch_import_drive_accounts,
    batch_update_drive_accounts,
    serialize_drive_account,
)
from app.services.playback_sync import PlaybackStateWatcher


REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_acc(
    db,
    name: str,
    *,
    drive_type: str = "115",
    priority: int = 100,
    is_default: bool = False,
    cfg: dict[str, Any] | None = None,
) -> DriveAccount:
    base_cfg = {"cookie": f"UID={name}_A_1; CID=c_{name}; SEID=s_{name}", "dl2_weight": 100}
    if drive_type == "123pan":
        base_cfg = {"open_client_id": f"cid_{name}", "open_client_secret": f"sec_{name}", "dl2_weight": 100}
    if cfg:
        base_cfg.update(cfg)
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie=str(base_cfg.get("cookie") or ""),
        config_json=json.dumps(base_cfg, ensure_ascii=False),
        enabled=True,
        is_default=is_default,
        priority=priority,
        runtime_status="active",
    )
    db.add(acc)
    db.flush()
    return acc


def test_gateway_playback_pool_and_nginx_config_v2540() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    nginx_conf = (REPO_ROOT / "default").read_text(encoding="utf-8")

    assert 'DB_POOL_SIZE="10",DB_MAX_OVERFLOW="20",DL2_PLAYBACK_THREADS="64"' in dockerfile
    assert "keepalive 64;" in nginx_conf
    assert "buffer=32k flush=5s;" in nginx_conf
    assert get_dl2_playback_thread_count() >= 16


def test_adapter_cache_capacity_link_expiry_and_per_account_eviction() -> None:
    assert dl2_adapter_cache._maxsize >= 256
    assert dl2_link_cache._maxsize >= 8192

    # 123pan auth_key 与 115 t= 过期时间戳提取并预留 60s 安全缓冲
    now_ts = 1_800_000_000.0
    exp_123 = now_ts + 900.0
    url_123 = f"https://cdn.123pan.cn/file.mkv?auth_key={int(exp_123)}-abc-0-def"
    assert _parse_url_expiry(url_123) == pytest.approx(exp_123)
    computed = _compute_link_expires_at(url_123, ttl_seconds=1200.0, now_ts=now_ts)
    assert computed == pytest.approx(exp_123 - 60.0)

    url_115 = f"https://cdnfhnfile.115cdn.net/video.mkv?t={int(now_ts + 600)}&k=xyz"
    assert _parse_url_expiry(url_115) == pytest.approx(now_ts + 600.0)

    # 单账号精确逐出不伤及其他账号热缓存
    dl2_link_cache.clear()
    l1 = DirectLink(url="https://cdn/1", fid="f1", account_name="a1", account_id=101, resolve_ms=1, hop_ms=0)
    l2 = DirectLink(url="https://cdn/2", fid="f2", account_name="a2", account_id=102, resolve_ms=1, hop_ms=0)
    dl2_link_cache.set((101, "m.mkv", "f1"), l1, ttl_seconds=300.0)
    dl2_link_cache.set((102, "m.mkv", "f2"), l2, ttl_seconds=300.0)
    removed = dl2_link_cache.evict_account(101)
    assert removed == 1
    assert dl2_link_cache.get((101, "m.mkv", "f1")) is None
    assert dl2_link_cache.get((102, "m.mkv", "f2")) is not None


def test_playback_state_watcher_per_account_invalidation_no_wipe_storm(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = PlaybackStateWatcher(interval_sec=5.0)
    calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        "app.services.playback_sync.apply_local_playback_invalidation",
        lambda **kw: calls.append(kw) or {"ok": True},
    )

    state = {
        "dl": "1:aaaa",
        "accs": {
            1: ("115-1", "115", 1, 10, "sig1"),
            2: ("115-2", "115", 1, 20, "sig2"),
            3: ("115-3", "115", 1, 30, "sig3"),
        },
    }
    monkeypatch.setattr(watcher, "_read_db_stamps", lambda: (state["dl"], dict(state["accs"])))

    # 首次初始化不触发清缓存
    r0 = watcher.poll_once()
    assert r0 == {"dl_changed": False, "acc_changed": False}
    assert calls == []

    # 仅 1 号账号 2h 令牌刷新：只精准失效 1 号，绝不清全库直链缓存（clear_dl2_cache=False, evict_account_links=False）
    state["accs"][1] = ("115-1", "115", 1, 10, "sig1_rotated")
    r1 = watcher.poll_once()
    assert r1 == {"dl_changed": False, "acc_changed": True}
    assert len(calls) == 1
    assert calls[0]["account_id"] == 1
    assert calls[0]["clear_dl2_cache"] is False
    assert calls[0]["evict_account_links"] is False

    # 禁用 2 号账号：精准逐出 2 号直链，不影响 1/3 号
    state["accs"][2] = ("115-2", "115", 0, 20, "sig2")
    r2 = watcher.poll_once()
    assert r2["acc_changed"] is True
    assert calls[-1]["account_id"] == 2
    assert calls[-1]["evict_account_links"] is True


def test_sticky_ip_weighted_routing_priority_cooldown_and_daily_quota() -> None:
    router = _Dl2AccountRouter()
    accs = [
        SimpleNamespace(id=i, name=f"115-{i}", drive_type="115", dl2_weight=100, dl2_max_qps=0.0, dl2_daily_redirect_limit=0)
        for i in range(1, 6)
    ]

    # 1) Sticky-IP：同一客户端 IP 对同一影片 100% 粘性；30 个不同观众 IP 均匀打散到多副本
    picked_same = [
        router.order_candidates("115", accs, strategy="sticky_ip", client_ip="203.0.113.10", sticky_key="movies/hot.mkv")[0].id
        for _ in range(5)
    ]
    assert len(set(picked_same)) == 1

    distinct_targets = {
        router.order_candidates("115", accs, strategy="sticky_ip", client_ip=f"203.0.113.{ip}", sticky_key="movies/hot.mkv")[0].id
        for ip in range(1, 35)
    }
    assert len(distinct_targets) >= 4  # 5 副本下 34 个 IP 均匀分布到至少 4 个不同账号

    # 2) priority 模式尊重 123 每日流量耗尽冷却，自动把 1 号降级到健康备号之后
    router.record_outcome(1, "115-1", "115", ok=False, error_text="今日流量已达上限，请明日再试", weight=100)
    assert router.is_in_cooldown(1) is True
    ordered_prio = router.order_candidates("115", accs, strategy="priority")
    assert ordered_prio[0].id == 2
    assert ordered_prio[-1].id == 1

    # 3) 单账号每日 302 取链上限（dl2_daily_redirect_limit）达到后自动切备号
    limited_accs = [
        SimpleNamespace(id=10, name="123-A", drive_type="123pan", dl2_weight=100, dl2_max_qps=0.0, dl2_daily_redirect_limit=2),
        SimpleNamespace(id=11, name="123-B", drive_type="123pan", dl2_weight=100, dl2_max_qps=0.0, dl2_daily_redirect_limit=2),
    ]
    router.record_redirect_served(10, "123-A", "123", daily_limit=2)
    router.record_redirect_served(10, "123-A", "123", daily_limit=2)
    assert router.is_in_cooldown(10) is True
    assert router.order_candidates("123", limited_accs, strategy="priority")[0].id == 11


def test_mixed_sharded_and_replicated_302_no_49_account_cascade(db_session) -> None:
    dl2_link_cache.clear()
    dl2_redirect.dl2_account_router.reset()
    dl2_account_snapshot.invalidate()
    dl2_path_meta_cache.clear()

    dl302_settings.update_dl302_setting(
        db_session,
        payload={"dl2_route_strategy": "sticky_ip", "dl2_prefer_cached_account": True},
    )

    # 创建 12 个 115 账号：1..4 号存热门副本 /Emby/Hot.mkv，仅 10 号存独有分片 /Emby/ShardOnly.mkv
    accs = [_make_acc(db_session, f"p115_{i:02d}", drive_type="115", priority=i) for i in range(1, 13)]
    for acc in accs[:4]:
        upsert_drive_account_lsdir_items(
            db_session,
            account_id=acc.id,
            drive_type="115",
            parent_fid="0",
            parent_path="/Emby",
            items=[{"fid": f"fid_hot_{acc.id}", "name": "Hot.mkv", "is_dir": False, "size": 4096, "pick_code": f"pc_{acc.id}"}],
            prune_missing=True,
        )
    shard_acc = accs[9]
    upsert_drive_account_lsdir_items(
        db_session,
        account_id=shard_acc.id,
        drive_type="115",
        parent_fid="0",
        parent_path="/Emby",
        items=[{"fid": "fid_shard_10", "name": "ShardOnly.mkv", "is_dir": False, "size": 2048, "pick_code": "pc_shard_10"}],
        prune_missing=True,
    )
    db_session.commit()

    resolved_calls: list[tuple[int, str]] = []

    def fake_resolve(db, acc, drive_key, clean_path, **kwargs):
        resolved_calls.append((int(acc.id), clean_path))
        if clean_path == "Emby/ShardOnly.mkv":
            raise dl2_redirect.Dl2UpstreamError("HTTP 429 Too Many Requests")
        return DirectLink(
            url=f"https://cdn.example.com/{acc.id}/{clean_path}",
            fid=str(kwargs.get("cached_fid") or f"f_{acc.id}"),
            account_id=int(acc.id),
            account_name=str(acc.name),
            size=4096,
            resolve_ms=12.0,
            hop_ms=0.0,
            mode="redirect",
        )

    with patch.object(dl2_redirect, "_resolve_drive_link", side_effect=fake_resolve):
        # 1) 20 个不同观众 IP 播放热门副本：应分散到 1..4 号多副本，且每观众二次 Range 必命中热缓存
        used_aids: set[int] = set()
        for ip_idx in range(1, 21):
            ip = f"198.51.100.{ip_idx}"
            link1, _st1, _, _ = dl2_redirect.resolve_for_redirect(
                db_session, "115", "Emby/Hot.mkv", user_agent="Infuse/8", client_ip=ip
            )
            link2, st2, _, _ = dl2_redirect.resolve_for_redirect(
                db_session, "115", "Emby/Hot.mkv", user_agent="Infuse/8", client_ip=ip
            )
            assert link1.account_id == link2.account_id
            assert st2 == "hit"
            used_aids.add(link1.account_id)
        assert used_aids.issubset({a.id for a in accs[:4]})
        assert len(used_aids) >= 3

        # 2) 分片独有文件（仅 10 号持有）遇 429：绝对不能级联探测其余 11 个无关账号！
        resolved_calls.clear()
        with pytest.raises(dl2_redirect.Dl2UpstreamError):
            dl2_redirect.resolve_for_redirect(
                db_session, "115", "Emby/ShardOnly.mkv", user_agent="Infuse/8", client_ip="198.51.100.99"
            )
        assert resolved_calls == [(shard_acc.id, "Emby/ShardOnly.mkv")]


def test_pan123_failed_token_proxy_binding_and_cloud115_fast_fail() -> None:
    # 1) 单账号代理规范化与脱敏 + AdapterFactory 精准绑定到该账号 Session（不影响无代理账号）
    assert normalize_account_proxy_url("socks5://u:p@1.2.3.4:1080") == "socks5h://u:p@1.2.3.4:1080"
    assert mask_proxy_url("socks5h://u:p@1.2.3.4:1080") == "socks5h://****@1.2.3.4:1080"

    AdapterFactory.clear_cache(drive_type="115", account_name="proxy_acc_test")
    AdapterFactory.clear_cache(drive_type="115", account_name="direct_acc_test")
    a_proxy = AdapterFactory.create_adapter(
        "115",
        "UID=1_A_1; CID=c1; SEID=s1",
        config={"cookie": "UID=1_A_1; CID=c1; SEID=s1", "proxy_url": "socks5://u:p@10.0.0.5:1080"},
        account_name="proxy_acc_test",
    )
    a_direct = AdapterFactory.create_adapter(
        "115",
        "UID=2_A_1; CID=c2; SEID=s2",
        config={"cookie": "UID=2_A_1; CID=c2; SEID=s2"},
        account_name="direct_acc_test",
    )
    assert a_proxy is not None and a_direct is not None
    assert a_proxy.auth_session.proxies.get("https") == "socks5h://u:p@10.0.0.5:1080"
    assert a_proxy.auth_session.trust_env is False
    assert not a_direct.auth_session.proxies

    # 2) Pan123Adapter 401 刷新透传 failed_token=token，且不走裸 requests.get
    p123 = Pan123Adapter(config={"open_client_id": "cid", "open_client_secret": "sec", "open_access_token": "tok_old", "open_token_expires_at": int(time.time()) + 3600})
    recorded_failed_tokens: list[str] = []

    def fake_ensure_token(force_refresh: bool = False, *, failed_token: str = "") -> str:
        if force_refresh:
            recorded_failed_tokens.append(failed_token)
            return "tok_new"
        return "tok_old"

    req_calls = {"n": 0}

    def fake_req_with_retry(method, url, **kwargs):
        req_calls["n"] += 1
        if req_calls["n"] == 1:
            return SimpleNamespace(status_code=401, json=lambda: {"code": 401, "message": "expired"})
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": {"downloadUrl": "https://cdn.123pan.cn/ok"}})

    p123._ensure_open_api_token = fake_ensure_token  # type: ignore[method-assign]
    p123._request_with_retry = fake_req_with_retry  # type: ignore[method-assign]
    res = p123._openapi_request("GET", "/api/v1/file/download_info", params={"fileId": 123})
    assert res["code"] == 0
    assert recorded_failed_tokens == ["tok_old"]

    # 3) Cloud115Adapter OpenAPI 遇 405 风控不再盲撞两次 Web m115
    c115 = Cloud115Adapter(cookie="UID=1_A_1; CID=c1; SEID=s1", config={"cookie": "UID=1_A_1; CID=c1; SEID=s1", "open_access_token": "otok"})
    c115._get_downurl_openapi = lambda pc, ua: (_ for _ in ()).throw(RuntimeError("HTTP 405 风控拦截"))  # type: ignore[method-assign]
    web_hits = {"n": 0}

    def fail_if_web_called(*args, **kwargs):
        web_hits["n"] += 1
        raise AssertionError("Should not hammer Web m115 after OpenAPI 405 risk-control!")

    c115._request = fail_if_web_called  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="风控"):
        c115.get_download_url_by_fid("999", user_agent="Infuse", pickcode="pc999")
    assert web_hits["n"] == 0

    # 4) AccountManager.init_adapters_for_tasks 指定 account_name 时不串行初始化其余 39 个同类型号，且跳过已活跃实例
    init_log: list[str] = []

    class DummyAdapter:
        DRIVE_TYPE = "115"
        nickname = "ok"
        last_init_error = None

        def __init__(self, label: str, active: bool = False) -> None:
            self.label = label
            self.is_active = active

        def init(self) -> bool:
            init_log.append(self.label)
            self.is_active = True
            return True

    mgr = AccountManager.__new__(AccountManager)
    mgr.adapters = {
        "115-A": DummyAdapter("115-A", active=False),
        "115-B": DummyAdapter("115-B", active=False),
        "115-C": DummyAdapter("115-C", active=True),
    }
    cnt = mgr.init_adapters_for_tasks([{"account_name": "115-A", "shareurl": "https://115cdn.com/s/abc"}])
    assert cnt == 1
    assert init_log == ["115-A"]
    # 再次调用时 115-A 已 is_active=True，不应重复 init
    cnt2 = mgr.init_adapters_for_tasks([{"account_name": "115-A", "shareurl": "https://115cdn.com/s/abc"}])
    assert cnt2 == 1
    assert init_log == ["115-A"]

    # 5) PriorityDrivePacer 在播放车道遵守活跃 429 冷却封顶
    pacer = PriorityDrivePacer(base_rps=1.0, min_rps=0.2, max_rps=2.0, jitter_ratio=0.0)
    pacer.record_rate_limit(retry_after=0.05, cooldown_floor=0.05)
    t0 = time.monotonic()
    assert pacer.acquire(priority=PRIORITY_PLAYBACK) is True
    assert (time.monotonic() - t0) >= 0.03


def test_reverse_proxy_anchor_preserve_and_batch_drive_ops(db_session) -> None:
    # 1) :8097 保留 .strm 签名锚点参数
    parsed = extract_dl_target_with_anchors_from_url(
        "http://127.0.0.1:5115/dl2/115/Emby/Movie.mkv?fid=12345&pc=abcd&aid=7&sz=9999&sig=0123456789abcdef0123"
    )
    assert parsed is not None
    dkey, rel, anchors = parsed
    assert dkey == "115" and rel == "Emby/Movie.mkv"
    assert anchors == {"fid": "12345", "pc": "abcd", "aid": "7", "sz": "9999", "sig": "0123456789abcdef0123"}

    # 2) 批量导入 + 批量路由/限额/代理修改 + 脱敏序列化 + 批量缓存统计
    imp = batch_import_drive_accounts(
        db_session,
        items=[
            {"name": "bulk_115_1", "drive_type": "115", "cookie": "UID=11_A_1; CID=c1; SEID=s1", "config": {"cookie": "UID=11_A_1; CID=c1; SEID=s1", "account_group": "热片池"}},
            {"name": "bulk_115_2", "drive_type": "115", "cookie": "UID=12_A_1; CID=c2; SEID=s2", "config": {"cookie": "UID=12_A_1; CID=c2; SEID=s2", "account_group": "热片池"}},
        ],
        skip_existing=True,
    )
    assert imp["created_count"] == 2
    ids = imp["created_ids"]

    upd = batch_update_drive_accounts(
        db_session,
        account_ids=ids,
        action="update_routing",
        dl2_weight=80,
        dl2_max_qps=2.5,
        dl2_daily_redirect_limit=300,
        account_group="115主力池",
        proxy_url="socks5://user:secret@10.1.1.2:1080",
    )
    assert upd["updated_count"] == 2

    acc1 = db_session.get(DriveAccount, ids[0])
    assert acc1 is not None
    ser = serialize_drive_account(acc1)
    assert ser["account_group"] == "115主力池"
    assert ser["dl2_weight"] == 80
    assert ser["dl2_max_qps"] == pytest.approx(2.5)
    assert ser["dl2_daily_redirect_limit"] == 300
    assert ser["has_proxy"] is True
    assert ser["proxy_url_masked"] == "socks5h://****@10.1.1.2:1080"
    assert "secret" not in json.dumps(ser, default=str)

    # 批量清空代理
    clr = batch_update_drive_accounts(db_session, account_ids=ids, action="update_routing", clear_proxy=True)
    assert clr["updated_count"] == 2
    db_session.refresh(acc1)
    assert serialize_drive_account(acc1)["has_proxy"] is False

    # 批量 lsdir_cache 聚合查询
    upsert_drive_account_lsdir_items(
        db_session,
        account_id=ids[0],
        drive_type="115",
        parent_fid="0",
        parent_path="/Emby",
        items=[{"fid": "fx1", "name": "A.mkv", "is_dir": False, "size": 100}, {"fid": "fx2", "name": "B.mkv", "is_dir": False, "size": 200}],
        prune_missing=True,
    )
    db_session.commit()
    batch_stats = get_all_drive_accounts_lsdir_cache_stats_batch(db_session, ids)
    assert batch_stats[ids[0]]["file_total"] == 2
    assert ids[1] not in batch_stats
