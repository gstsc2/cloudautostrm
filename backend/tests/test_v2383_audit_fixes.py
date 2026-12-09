"""回归测试：v2.38.3 审计全量 P1 + P2 + P3 修复验证。"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core import outbound
from app.core.errors import ApiError
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl2_redirect, dl2_reverse_proxy, dl302_strm, library_health, library_migrate, native_cas
from app.services.dl302_settings import update_dl302_setting
from app.services.notifications import legacy_notify
from app.services.telegram_bot.config import humanize_telegram_error


def test_p1_1_quark_wan_m3u8_head_and_fallback_raw(db_session, monkeypatch):
    # 1) 纯 Cookie 夸克账号请求外网转码流（q=super）自动平滑降级原画（quality=fallback-raw），绝不 502
    ad = QuarkAdapter(cookie="pc_cookie=1", config={"cookie": "pc_cookie=1"}, no_login=True)
    monkeypatch.setattr(
        ad,
        "download",
        lambda fids: ({"code": 0, "data": [{"download_url": "https://cdn.quark.test/raw.mkv", "size": 15_000_000_000}]}, ""),
    )
    info = ad.get_download_info_by_fid("fid_raw", quality="super")
    assert info["url"] == "https://cdn.quark.test/raw.mkv"
    assert info["quality"] == "fallback-raw"
    assert info["api_source"] == "web"

    # 2) 有 TV 凭据但视频未转码（tv_get_streaming_info 报无转码流）也自动降级原画 TV 302
    ad_tv = QuarkAdapter(
        cookie="pc_cookie=1",
        config={"cookie": "pc_cookie=1", "device_id": "dev1", "refresh_token": "rt1", "access_token": "at1"},
        no_login=True,
    )
    monkeypatch.setattr(ad_tv, "tv_get_streaming_info", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("未返回可用转码流")))
    monkeypatch.setattr(
        ad_tv,
        "tv_get_download_info",
        lambda fid: {"fid": fid, "url": "https://tv.quark.test/raw.mkv", "size": 15_000_000_000, "headers": {}, "mode": "redirect", "api_source": "tv"},
    )
    info2 = ad_tv.get_download_info_by_fid("fid_raw", quality="super")
    assert info2["mode"] == "redirect"
    assert info2["quality"] == "fallback-raw"
    assert info2["api_source"] == "tv"

    # 3) m3u8 转码流在 _resolve_drive_link 中绝不回填原片 15 GB cached_size
    acc = DriveAccount(
        name="夸克TV测试",
        drive_type="quark",
        cookie="pc_cookie=1",
        config_json=json.dumps({"cookie": "pc_cookie=1", "device_id": "d1", "refresh_token": "rt1"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            full_path="/Movies/Big15G.mkv",
            name="Big15G.mkv",
            fid="fid_15g",
            is_dir=False,
            size=16_106_127_360,
        )
    )
    db_session.commit()

    fake_ad = MagicMock()
    fake_ad.get_download_info_by_fid.return_value = {
        "fid": "fid_15g",
        "url": "https://stream.quark.test/hls/index.m3u8?sign=ok",
        "size": 0,
        "headers": {},
        "mode": "redirect",
        "api_source": "tv_streaming",
        "quality": "super",
    }
    monkeypatch.setattr(dl2_redirect, "_get_or_init_adapter", lambda *_a, **_kw: fake_ad)
    link = dl2_redirect._resolve_drive_link(
        db_session,
        acc,
        "quark",
        "Movies/Big15G.mkv",
        cached_fid="fid_15g",
        cached_size=16_106_127_360,
        quality="super",
    )
    assert link.size == 0
    assert link.api_source == "tv_streaming"


def test_p1_2_dl2_url_token_strips_query_and_injects_migrate_header(tmp_path, monkeypatch):
    # 1) _STRM_DL_RE 正确剥离 ?token=... 不泄露明文也不 404
    targets = dl2_redirect.extract_dl2_prewarm_targets(
        ["http://192.168.9.117:5116/dl2/189/Movies/Test.mkv?token=super_secret_tok"]
    )
    assert targets == [("189", "Movies/Test.mkv")]

    strm_file = tmp_path / "Test.strm"
    strm_file.write_text("http://192.168.9.117:5116/dl2/189/Movies/Test.mkv?token=super_secret_tok\n", encoding="utf-8")
    assert dl2_reverse_proxy.extract_dl_target_from_strm_file(str(strm_file)) == ("189", "Movies/Test.mkv")

    # 2) library_migrate 拉本机 /dl/ 时自动携带 X-DL2-Token
    seen_headers: list[dict] = []
    monkeypatch.setattr(library_migrate, "_load_local_dl2_token", lambda: "my_dl2_tok")
    monkeypatch.setattr(library_migrate, "_build_source_dl_urls", lambda *_a, **_kw: ["http://127.0.0.1:8000/dl/quark/a.mkv"])

    def _fake_get(url, stream=True, timeout=None, headers=None):
        seen_headers.append(dict(headers or {}))
        return SimpleNamespace(status_code=200, close=lambda: None)

    monkeypatch.setattr(library_migrate.requests, "get", _fake_get)
    resp = library_migrate._open_source_stream(SimpleNamespace(), SimpleNamespace(), full_path="/a.mkv", fid="f1")
    assert resp.status_code == 200
    assert seen_headers and seen_headers[0].get("X-DL2-Token") == "my_dl2_tok"


def test_p1_3_and_p1_4_cas_single_prefix_and_concurrent_dedup(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=True: tmp_path)

    # 1) P1-3: 无论 cas_root_dir 大小写或 rel_path 自带 cas/CAS 前缀，绝不生成双前缀
    p1 = native_cas._safe_local_cas_path("cas", "cas/电影/007.mkv.cas")
    assert p1 == tmp_path / "cas" / "电影" / "007.mkv.cas"
    p2 = native_cas._safe_local_cas_path("CAS", "CAS/电影/007.mkv.cas")
    assert p2 == tmp_path / "CAS" / "电影" / "007.mkv.cas"

    # 2) P1-4: 并发惰性转换同一旧版 .cas，仅执行一次秒传，后续线程命中锁内本地缓存
    acc = DriveAccount(
        name="移动139并发",
        drive_type="cloud139",
        cookie="authorization=Basic abc",
        config_json=json.dumps({"authorization": "Basic abc", "strm_scan_path": "/影视"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()

    legacy_bytes = base64.b64encode(
        json.dumps({"name": "Concurrent.mkv", "size": 5_000_000_000, "sha256": "b" * 64}).encode("utf-8")
    )
    rapid_calls = 0
    rapid_lock = threading.Lock()

    def _fake_download(_db, clean_path, preferred_drive=""):
        return legacy_bytes, acc, "/影视/cas/电影/Concurrent.mkv.cas"

    def _fake_rapid(ad, drive_type, *, parent_path, file_name, hashes):
        nonlocal rapid_calls
        time.sleep(0.05)
        with rapid_lock:
            rapid_calls += 1
        assert "/_legacy_casx/cas/" not in parent_path
        return native_cas.cas_rapid_upload.RapidUploadResult(
            drive_type="cloud139",
            matched=True,
            file_id="139_vid_once",
            remote_path=f"{parent_path}/{file_name}",
        )

    monkeypatch.setattr(native_cas, "_download_small_cloud_cas_bytes", _fake_download)
    monkeypatch.setattr(native_cas.cas_rapid_upload, "attempt_rapid_upload", _fake_rapid)
    monkeypatch.setattr(native_cas.AdapterFactory, "create_adapter", lambda *a, **kw: SimpleNamespace(is_active=True))

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(
                native_cas.resolve_or_convert_legacy_cas_from_cloud,
                db_session,
                "cas/电影/Concurrent.mkv.cas",
                cas_root_dir="cas",
                preferred_drive="139",
            )
            for _ in range(4)
        ]
        results = [f.result() for f in futs]

    assert all(r["ok"] for r in results)
    assert rapid_calls == 1
    assert native_cas.read_local_cas_manifest("cas/电影/Concurrent.mkv.cas", cas_root_dir="cas") is not None
    assert not list((tmp_path / "cas" / "电影").glob("*.tmp"))


def test_p1_5_ipv4_mapped_ipv6_intranet_detection():
    assert dl2_redirect.is_ip_intranet("::ffff:192.168.9.50", ["192.168.0.0/16"]) is True
    assert dl2_redirect.is_ip_intranet("::ffff:8.8.8.8", ["192.168.0.0/16"]) is False
    nets = [ipaddress.ip_network("192.168.0.0/16")]
    assert dl2_reverse_proxy.is_client_intranet("::ffff:192.168.9.50", nets) is True


def test_p1_6_quark_tv_refresh_lock_and_chinese_error_retry(monkeypatch):
    ad = QuarkAdapter(
        cookie="c=1",
        config={"cookie": "c=1", "device_id": "dev1", "refresh_token": "rt_init", "access_token": "at_old"},
        account_name="quark_p1_6_isolated",
        no_login=True,
    )
    exchange_calls = 0

    def _fake_exchange(*, device_id, value, is_refresh, **_kw):
        nonlocal exchange_calls
        time.sleep(0.05)
        exchange_calls += 1
        return {"access_token": f"at_new_{exchange_calls}", "refresh_token": f"rt_new_{exchange_calls}"}

    monkeypatch.setattr(ad, "_tv_exchange_token", _fake_exchange)
    monkeypatch.setattr(ad, "_persist_tv_runtime_config", lambda: None)

    # 并发 4 线程用同一旧 token 触发续期，仅换票 1 次
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(ad._ensure_tv_access_token, force_refresh=True, failed_access_token="at_old") for _ in range(4)]
        tokens = [f.result()[1] for f in futs]
    assert exchange_calls == 1
    assert set(tokens) == {"at_new_1"}

    # 中文报错（如“令牌过期”）也能触发自动续期重试
    call_seq = {"n": 0}

    def _fake_tv_req(method, pathname, *, device_id, access_token="", params=None, json_body=None, **_kw):
        call_seq["n"] += 1
        if call_seq["n"] == 1:
            raise RuntimeError("[errno=40001] 令牌过期，请重新登录")
        return {"errno": 0, "data": {"download_url": "https://tv.quark.test/ok.mkv"}}

    monkeypatch.setattr(ad, "_tv_api_request", _fake_tv_req)
    res = ad.tv_get_download_info("fid_cn")
    assert res["url"] == "https://tv.quark.test/ok.mkv"
    assert call_seq["n"] == 2


def test_p2_and_p3_security_and_robustness(db_session, tmp_path, monkeypatch):
    # P2-1: library_health 拒绝 /../../etc 路径穿越
    with pytest.raises(ApiError) as exc_info:
        library_health.validate_library_health_root(db_session, root="/../../etc", strm_root_override=str(tmp_path))
    assert exc_info.value.code == "LIBRARY_HEALTH_ROOT_NOT_FOUND"

    # P2-2: test_outbound_proxy 还原脱敏代理 URL 里的密码
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": True, "url": "http://alice:realpass@192.168.9.10:7890", "scope": ["tmdb"]},
    )
    db_session.commit()
    used_proxies: list[dict] = []

    def _fake_get(url, proxies=None, **kwargs):
        used_proxies.append(dict(proxies or {}))
        return SimpleNamespace(status_code=200, text="1.2.3.4", raise_for_status=lambda: None)

    monkeypatch.setattr(outbound.requests, "get", _fake_get)
    monkeypatch.setattr(outbound, "validate_outbound_url", lambda u, **kw: u)
    masked_cfg = outbound.mask_outbound_proxy_config(outbound.load_outbound_proxy_config(db_session))
    assert masked_cfg["url"] == "http://***:***@192.168.9.10:7890"
    probe = outbound.test_outbound_proxy(
        db_session,
        override={"enabled": True, "url": masked_cfg["url"]},
    )
    assert probe["ok"] is True
    assert used_proxies and used_proxies[0]["https"] == "http://alice:realpass@192.168.9.10:7890"

    # P2-3: preview_strm_file 拒绝隐藏子目录
    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda _db: {"strm_root_dir": str(tmp_path), "strm_prefix_url": "http://127.0.0.1:5115"},
    )
    hidden = tmp_path / ".trash" / "secret.strm"
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_text("http://127.0.0.1:5115/dl2/189/a.mkv", encoding="utf-8")
    with pytest.raises(ApiError) as prev_exc:
        dl302_strm.preview_strm_file(db_session, rel_path=".trash/secret.strm")
    assert prev_exc.value.code == "STRM_PREVIEW_UNSUPPORTED_FILE"

    # P2-5: get_dl2_playback_options 瞬时 DB 异常不覆盖已有 dl2_url_token 缓存（防 Fail-Open）
    update_dl302_setting(db_session, payload={"dl2_url_token": "keep_me_safe"})
    db_session.commit()
    dl2_redirect.invalidate_dl2_routing_policy_cache()
    opts1 = dl2_redirect.get_dl2_playback_options(db_session)
    assert opts1["dl2_url_token"] == "keep_me_safe"
    # 令缓存过期并模拟 DB 异常
    dl2_redirect._DL2_PLAYBACK_OPTS_CACHE = (0.0, dict(opts1))
    monkeypatch.setattr(
        "app.services.dl302_settings.get_or_create_dl302_setting",
        lambda _db: (_ for _ in ()).throw(RuntimeError("sqlite locked")),
    )
    opts2 = dl2_redirect.get_dl2_playback_options(db_session)
    assert opts2["dl2_url_token"] == "keep_me_safe"

    # P2-8: wecom_bot / feishu_bot 异常脱敏不泄露 key
    monkeypatch.setattr(legacy_notify, "_check_outbound_url", lambda _u: None)
    monkeypatch.setattr(
        legacy_notify.requests,
        "post",
        lambda url, **kw: (_ for _ in ()).throw(RuntimeError(f"ConnectTimeout for {url}")),
    )
    monkeypatch.setitem(legacy_notify.push_config, "QYWX_KEY", "secret-wecom-uuid-9999")
    r_wc = legacy_notify.wecom_bot("t", "c")
    assert r_wc["ok"] is False
    assert "secret-wecom-uuid-9999" not in str(r_wc["error"])

    monkeypatch.setitem(legacy_notify.push_config, "FSKEY", "secret-feishu-hook-8888")
    r_fs = legacy_notify.feishu_bot("t", "c")
    assert r_fs["ok"] is False
    assert "secret-feishu-hook-8888" not in str(r_fs["error"])

    # P3-1: ProxyError 含端口 14090 判为代理错误而非 409 Conflict
    msg = humanize_telegram_error("ProxyError: Cannot connect to proxy 127.0.0.1:14090")
    assert "代理服务器连接失败" in msg
    assert "409 Conflict" not in msg
    assert "轮询冲突" not in msg

    # P3-2: 畸形端口 HTTP_PROXY 不崩 describe_telegram_proxy
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:notaport")
    monkeypatch.setattr(outbound, "build_telegram_proxy_url", lambda *a, **kw: "")
    src, _summary = outbound.describe_telegram_proxy(None)
    assert src == "direct"


def test_ai_agent_notification_and_wecom_tools_with_secret_masking(db_session, monkeypatch):
    from app.core.deps import CurrentUser
    from app.core.permissions import NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE
    from app.models.ai_agent import AgentActionApproval
    from app.models.user import User
    from app.services.ai_agent import runtime as agent_runtime
    from app.services.ai_agent.tools import TOOL_MAP, execute_tool
    from app.services.notifications import sender as notif_sender

    # 确保 6 个新工具均已注册（总工具数 30）
    for tname in (
        "get_notification_config",
        "update_notification_config",
        "test_notification_channel",
        "get_wecom_agent_config",
        "update_wecom_agent_config",
        "test_wecom_agent_connection",
    ):
        assert tname in TOOL_MAP

    user = User(username="agent_notify_admin", email="agent_notify@test.local", hashed_password="x", is_active=True)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    current = CurrentUser(user=user, roles={"admin"}, permissions={NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE})

    # 1) 缺权限时 Fail-Closed 拒绝
    no_perm = CurrentUser(user=user, roles={"viewer"}, permissions={TASK_READ})
    denied = execute_tool(db_session, no_perm, "update_notification_config", {"updates": {"QYWX_KEY": "abc"}})
    assert denied["ok"] is False
    assert "权限" in denied["error"]

    # 2) 更新通知配置并脱敏返回（绝不泄露明文密钥）
    upd = execute_tool(
        db_session,
        current,
        "update_notification_config",
        {
            "updates": {"QYWX_KEY": "04f4938d-1111-2222-3333-444455556666"},
            "channel_enabled": {"wecom_bot": True},
        },
    )
    assert upd["ok"] is True
    assert "04f4938d-1111-2222-3333-444455556666" not in json.dumps(upd, ensure_ascii=False)

    got = execute_tool(db_session, current, "get_notification_config", {})
    assert got["ok"] is True
    assert "QYWX_KEY" in got["configured_keys"]
    assert "04f4938d-1111-2222-3333-444455556666" not in json.dumps(got, ensure_ascii=False)

    # 3) 测试通知渠道
    monkeypatch.setattr(
        notif_sender,
        "send_test",
        lambda title, content, *, config, channels=None: [{"channel": "wecom_bot", "ok": True, "error": None}],
    )
    t_res = execute_tool(db_session, current, "test_notification_channel", {"channels": ["wecom_bot"]})
    assert t_res["ok"] is True
    assert t_res["success_count"] == 1

    # 4) 更新企业微信双向智能体配置并验证脱敏与审批序列化脱敏
    aes43 = "A" * 43
    w_upd = execute_tool(
        db_session,
        current,
        "update_wecom_agent_config",
        {
            "enabled": True,
            "corp_id": "ww123456",
            "agent_id": "1000002",
            "corp_secret": "super_secret_corp_xyz",
            "token": "callback_tok_xyz",
            "encoding_aes_key": aes43,
            "allowed_users": ["chao"],
        },
    )
    assert w_upd["ok"] is True
    assert "super_secret_corp_xyz" not in json.dumps(w_upd, ensure_ascii=False)
    assert aes43 not in json.dumps(w_upd, ensure_ascii=False)
    assert w_upd["config"]["callback_path"] == "/api/inbound/wecom"
    assert w_upd["config"]["allowed_users"] == ["chao"]

    # 5) 审批卡片序列化自动脱敏敏感参数
    fake_ap = AgentActionApproval(
        id=1,
        session_id=1,
        user_id=user.id,
        tool_call_id="call_1",
        tool_name="update_wecom_agent_config",
        risk_level="medium",
        title="更新企业微信双向智能体配置",
        summary="脱敏摘要",
        arguments_json=json.dumps({"corp_id": "ww1", "corp_secret": "plain_secret_999", "encoding_aes_key": aes43}),
        status="pending",
    )
    ser = agent_runtime._serialize_approval(fake_ap)
    assert ser["arguments"]["corp_id"] == "ww1"
    assert ser["arguments"]["corp_secret"] == "***"
    assert ser["arguments"]["encoding_aes_key"] == "***"


def test_renumber_variety_accepts_account_name_without_attribute_error(db_session, monkeypatch):
    """回归：renumber_variety 传 account_name 不应因 DatabaseAccountManager 缺少 get_adapter 崩溃。"""
    from app.services.monitor_organize import applier, renumber

    class _FakeAdapter:
        account_name = "我的夸克"
        is_active = True

        def init(self):
            return True

        def ls_dir(self, fid, max_items=500):
            return {"data": {"list": []}}

    fake_adapter = _FakeAdapter()

    class _FakeInnerMgr:
        def get_adapter(self, name):
            return fake_adapter if name == "我的夸克" else None

        def get_default_adapter(self):
            return fake_adapter

    class _FakeDbMgr:
        def __init__(self, db, no_login=False):
            self.manager = _FakeInnerMgr()

        def get_adapter_for_task(self, task, allow_inactive=False):
            return None

    monkeypatch.setattr(renumber, "DatabaseAccountManager", _FakeDbMgr)
    monkeypatch.setattr(applier, "path_to_fid", lambda adapter, root: "fid_root")

    res = renumber.renumber_variety(db_session, root="/综艺/奔跑吧", account_name="我的夸克", dry_run=True)
    assert res["account_name"] == "我的夸克"
    assert res["root"] == "/综艺/奔跑吧"
    assert res["dirs_scanned"] == 1


def test_ai_opencode_zen_400_and_responses_fallback(monkeypatch):
    """Issue #3：兼容 OpenCode Zen / 推理模型（/responses 回退、max_completion_tokens、去 temperature 及 400 明细透出）。"""
    from app.services.monitor_organize import ai_provider

    assert ai_provider.normalize_base_url("https://opencode.ai/zen/v1/responses/") == "https://opencode.ai/zen/v1"
    assert ai_provider.normalize_base_url("https://opencode.ai/zen/v1/chat/completions") == "https://opencode.ai/zen/v1"

    class _FakeResp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)

        def json(self):
            if isinstance(self._body, dict):
                return self._body
            raise ValueError("not json")

    # 1) chat/completions 报 max_tokens + temperature 400 -> 自动重试成功
    calls_1 = []

    def _fake_post_param_retry(url, headers=None, json=None, timeout=None, allow_redirects=False):
        calls_1.append((url, dict(json or {})))
        if "max_tokens" in (json or {}):
            return _FakeResp(400, {"error": {"message": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead.", "param": "max_tokens"}})
        if "temperature" in (json or {}):
            return _FakeResp(400, {"error": {"message": "Unsupported value: 'temperature' does not support 0.0", "param": "temperature"}})
        return _FakeResp(200, {"model": "o3-mini", "choices": [{"message": {"content": '{"ping":1}'}}]})

    monkeypatch.setattr(ai_provider, "validate_base_url", lambda u: ai_provider.normalize_base_url(u))
    monkeypatch.setattr(ai_provider.requests, "post", _fake_post_param_retry)

    cfg = ai_provider.AIConfig(enabled=True, base_url="https://opencode.ai/zen/v1", model="o3-mini", api_key="sk-test-123456")
    res = ai_provider.test_ai_connection(cfg)
    assert res["ok"] is True
    assert len(calls_1) == 3
    assert "max_completion_tokens" in calls_1[1][1]
    assert "temperature" not in calls_1[2][1]

    # 2) chat/completions 提示仅支持 /responses -> 自动切到 POST /responses 并规范化 tool_calls 与 text
    calls_2 = []

    def _fake_post_responses(url, headers=None, json=None, timeout=None, allow_redirects=False):
        calls_2.append((url, dict(json or {})))
        if url.endswith("/chat/completions"):
            return _FakeResp(400, {"error": {"message": "This model is not supported in the v1/chat/completions endpoint. Please use /v1/responses."}})
        return _FakeResp(
            200,
            {
                "model": "gpt-5-codex",
                "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": '{"ping":1}'}]},
                    {"type": "function_call", "call_id": "fc_1", "name": "ping_tool", "arguments": "{}"},
                ],
            },
        )

    monkeypatch.setattr(ai_provider.requests, "post", _fake_post_responses)
    body, err, meta = ai_provider.post_openai_compatible(
        base_url="https://opencode.ai/zen/v1",
        api_key="sk-test-123456",
        model="gpt-5-codex",
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "ping_tool", "description": "d", "parameters": {"type": "object", "properties": {}}}}],
        tool_choice="auto",
        max_tokens=64,
        temperature=0.0,
    )
    assert err == ""
    assert meta["api_mode"] == "responses"
    assert calls_2[-1][0].endswith("/responses")
    assert body["choices"][0]["message"]["content"] == '{"ping":1}'
    assert body["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "ping_tool"

    # 3) 真实不可恢复的 400 必须透出具体 error.message 明细（不吞错）
    monkeypatch.setattr(
        ai_provider.requests,
        "post",
        lambda *a, **kw: _FakeResp(400, {"error": {"message": "Invalid model id: bad-model-xyz", "code": "model_not_found"}}),
    )
    bad = ai_provider.test_ai_connection(cfg)
    assert bad["ok"] is False
    assert "Invalid model id: bad-model-xyz" in bad["message"]


def test_guessit_variety_tmdb_air_date_and_multiversion_fallback():
    """TMDB 增强兜底：综艺播出日期(±2天)精准匹配、先导片 S00、期数偏移匹配、中文数字、多版本防覆盖、预告跳过。"""
    from app.extensions.runtime.guessit_fallback import guessit_episode_numbers, guessit_episode_target

    tv_seasons = [
        {"season_number": 0, "episode_count": 2},
        {"season_number": 4, "episode_count": 20},
    ]
    tv_seasons_full = [
        {
            "season_number": 0,
            "episodes": [
                {"episode_number": 1, "air_date": "2025-04-05", "name": "先导片：春日集结"},
            ],
        },
        {
            "season_number": 4,
            "episodes": [
                {"episode_number": 1, "air_date": "2025-04-06", "name": "超前企划"},
                {"episode_number": 2, "air_date": "2025-04-12", "name": "第1期 春日游园会"},
                {"episode_number": 15, "air_date": "2025-07-12", "name": "第14期 暑期狂欢"},
            ],
        },
    ]

    # 1) 播出日期精确匹配 -> 真实 S04E15
    assert (
        guessit_episode_target(
            "你好星期六.2025-07-12.4K.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S04E15.mp4"
    )
    assert guessit_episode_numbers(
        "你好星期六.20250712.4K.mp4",
        tv_seasons=tv_seasons,
        tv_seasons_full=tv_seasons_full,
    ) == (4, 15)

    # 2) 网播 VIP 提前 1 天（±2天容差窗口）-> 仍精确命中 S04E15
    assert (
        guessit_episode_target(
            "20250711.你好星期六.1080p.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S04E15.mp4"
    )

    # 3) 多版本防覆盖（Emby 原生多版本格式 - 上 / - 下 / - 加更版）
    assert (
        guessit_episode_target(
            "你好星期六.20250712.第14期(上).4K.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S04E15 - 上.mp4"
    )
    assert (
        guessit_episode_target(
            "你好星期六.20250712.第14期(下).4K.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S04E15 - 下.mp4"
    )
    assert (
        guessit_episode_target(
            "你好星期六.20250712.加更版.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S04E15 - 加更版.mp4"
    )

    # 4) TMDB 单集标题期数反查（E01 为超前企划，第1期实为 E02）+ 先导片命中 S00E01
    assert (
        guessit_episode_target(
            "你好星期六 第1期 4K.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S04E02.mp4"
    )
    assert (
        guessit_episode_target(
            "你好星期六 先导片 4K.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        == "你好，星期六.S00E01.mp4"
    )

    # 5) 中文数字季集与期数 + 预告花絮不误占正片集号
    assert (
        guessit_episode_target(
            "庆余年 第二季 第十二集 4K.mp4",
            series_title="庆余年",
            tv_seasons=[{"season_number": 1, "episode_count": 46}, {"season_number": 2, "episode_count": 36}],
        )
        == "庆余年.S02E12.mp4"
    )
    assert (
        guessit_episode_target(
            "你好星期六 第14期 预告.mp4",
            series_title="你好，星期六",
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
        )
        is None
    )


def test_cloud139_market_jwt_v2_signature_and_no_false_green(monkeypatch):
    """验证移动云盘签到优先走 2026 新版 /ycloud/auth-service/auth/tyrzLogin（带 MD5 签名）且失败不伪绿。"""
    import hashlib
    from app.extensions.adapters.cloud139_adapter import Cloud139Adapter

    ad = Cloud139Adapter(config={"authorization": "Basic dGVzdDoxMjM0NTY=", "username": "13800138000"})
    calls: list[dict] = []

    def _fake_market_req(method, url, *, headers=None, params=None, json_body=None, cookies=None, timeout=20):
        calls.append({"method": method, "url": url, "headers": headers or {}, "json_body": json_body})
        if url.endswith("/ycloud/api/timestamp"):
            return {"code": 0, "result": 1796200000123}
        if url.endswith("/ycloud/auth-service/auth/tyrzLogin"):
            h = headers or {}
            salt = ad.MARKET_AUTH_SIGN_SALT
            expected_sig = hashlib.md5(
                f"{salt}{h['x-request-id']}{h['x-timestamp']}{h['x-nonce']}{salt}".encode("utf-8")
            ).hexdigest()
            assert h["x-signature"] == expected_sig
            assert h["activityId"] == ad.SIGNIN_ACTIVITY_ID
            assert h["appVersion"] == ad.MARKET_APP_VERSION
            assert json_body["token"] == "sso_abc"
            return {"code": 0, "result": {"token": "jwt_new_v2", "userDomainId": "ud_999"}}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(ad, "_market_request_json", _fake_market_req)
    jwt = ad._query_market_jwt_token("sso_abc")
    assert jwt == "jwt_new_v2"
    assert ad._user_domain_id == "ud_999"
    assert any(c["url"].endswith("/ycloud/auth-service/auth/tyrzLogin") for c in calls)

    # 上下文完全失败时不应返回伪绿 ok=True，且 message 应包含真实原因
    ad2 = Cloud139Adapter(config={"authorization": "Basic dGVzdDoxMjM0NTY=", "username": "13800138000"})
    monkeypatch.setattr(ad2, "_ensure_authenticated", lambda: None)
    monkeypatch.setattr(ad2, "_get_user_info", lambda: {})
    monkeypatch.setattr(ad2, "_prepare_market_context", lambda: (_ for _ in ()).throw(RuntimeError("502 Bad Gateway")))
    monkeypatch.setattr(ad2, "_run_fruit_stage", lambda: ad2._skip_sign_stage("skip"))
    monkeypatch.setattr(ad2, "_run_red_packet_stage", lambda: ad2._skip_sign_stage("skip"))
    res = ad2.sign_in()
    assert res["ok"] is False
    assert "502 Bad Gateway" in res["message"]


def test_drive_account_logs_and_agent_tools(db_session, monkeypatch):
    """验证网盘账号操作自动写入脱敏 drive_account 日志、按 target_id 精确查询及内置 Agent 查看/管理工具。"""
    from app.core.deps import CurrentUser
    from app.models.user import User
    from app.services import drive_accounts, operation_logs
    from app.services.ai_agent.tools import TOOL_MAP, execute_tool

    # 1) 创建 / 启停 / 设默认自动落 drive_account 日志
    acc = drive_accounts.create_drive_account(
        db_session,
        name="日志测试夸克",
        drive_type="quark",
        cookie="super_secret_cookie_value_999",
        enabled=True,
    )
    drive_accounts.set_drive_account_enabled(db_session, int(acc.id), False)
    drive_accounts.set_drive_account_enabled(db_session, int(acc.id), True)
    drive_accounts.set_default_drive_account(db_session, int(acc.id))
    db_session.commit()

    listed = operation_logs.list_operation_logs(
        db_session,
        module="drive_account",
        target_id=str(acc.id),
        page=1,
        page_size=20,
    )
    actions = [row.action for row in listed["items"]]
    assert "create" in actions
    assert "set_status" in actions
    assert "set_default" in actions
    # 凭据严格脱敏
    for row in listed["items"]:
        assert "super_secret_cookie_value_999" not in (row.summary or "")
        assert "super_secret_cookie_value_999" not in (row.detail_json or "")

    # 2) 内置 Agent 工具 query_drive_account_logs & manage_drive_account 已注册且可运行（workflows 2 工具移除后共 30 项）
    assert "query_drive_account_logs" in TOOL_MAP
    assert "manage_drive_account" in TOOL_MAP
    assert len(TOOL_MAP) == 30

    user = User(username="agent_drv_tester", email="agent_drv@test.local", hashed_password="x", is_active=True)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    current = CurrentUser(user=user, roles={"admin"}, permissions={"drive_account:read", "drive_account:write", "task:read"})

    q_res = execute_tool(
        db_session,
        current,
        "query_drive_account_logs",
        {"account_name": "日志测试夸克", "limit": 10},
    )
    assert q_res["ok"] is True
    assert q_res["total"] >= 3
    assert q_res["account"]["name"] == "日志测试夸克"

    m_res = execute_tool(
        db_session,
        current,
        "manage_drive_account",
        {"operation": "disable", "account_name": "日志测试夸克"},
    )
    assert m_res["ok"] is True
    assert m_res["enabled"] is False


def test_wecom_menu_moviepilot_proxy_404_graceful(db_session, monkeypatch):
    """回归：MoviePilot 类企微代理未转发 /cgi-bin/menu/get 与 delete 时不误报 404 错误，且保留本地同步快照。"""
    from app.services import wecom_agent

    wecom_agent.save_wecom_agent_config(
        db_session,
        {
            "enabled": True,
            "corp_id": "ww_mp_test",
            "agent_id": "1000006",
            "corp_secret": "secret_mp_test",
            "api_origin": "http://203.0.113.49:8080",
        },
    )
    db_session.commit()

    monkeypatch.setattr(wecom_agent, "_get_wecom_access_token", lambda *a, **kw: "fake_tok")

    class _Resp:
        def __init__(self, status_code: int, body: dict | None = None):
            self.status_code = status_code
            self._body = body or {}
            self.text = json.dumps(self._body)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._body

    monkeypatch.setattr(wecom_agent.requests, "get", lambda url, **kw: _Resp(404))
    monkeypatch.setattr(wecom_agent.requests, "post", lambda url, **kw: _Resp(200, {"errcode": 0, "errmsg": "ok"}))

    # 1) 首次查询：menu/get 返回 404 → remote_unsupported=True 且无 remote_error
    info1 = wecom_agent.get_wecom_agent_menu(db_session)
    assert info1["ok"] is True
    assert info1["remote_unsupported"] is True
    assert info1["remote_error"] is None
    assert "MoviePilot" in (info1["remote_note"] or "")
    assert info1["local_synced_buttons"] is None

    # 2) 下发菜单：menu/create 200 成功并写入本地快照
    synced = wecom_agent.sync_wecom_agent_menu(db_session)
    assert synced["ok"] is True
    assert synced["synced_at"] and synced["synced_at"].endswith("Z")

    # 3) 再次查询：仍识别为 remote_unsupported，但带回本地最近已同步菜单快照
    info2 = wecom_agent.get_wecom_agent_menu(db_session)
    assert info2["remote_unsupported"] is True
    assert info2["remote_error"] is None
    assert isinstance(info2["local_synced_buttons"], list) and len(info2["local_synced_buttons"]) == 3

    # 4) 清空菜单遇到 404 给出友好中文提示而非原始 traceback
    with pytest.raises(RuntimeError, match="未转发 /cgi-bin/menu/delete"):
        wecom_agent.delete_wecom_agent_menu(db_session)


def test_strm_sync_static_archive_skip_and_pause_checkpoint(db_session, tmp_path, monkeypatch):
    """回归：80T 纯静态归档库支持手动安全暂停存断点续扫，且增量同步不再误回退重扫已完成静态库。"""
    from app.services import dl302_strm, drive_account_lsdir_scan, drive_account_lsdir_static_state

    # 1) 测试静态目录扫描支持手动 pause 存断点 + 下次自动从断点续扫完成
    acc = DriveAccount(
        name="115大库测试",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "static_lsdir_cache_path": "/媒体库", "strm_scan_path": "/媒体库"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    from app.services.lsdir_engine import pipeline as lsdir_pipeline

    monkeypatch.setenv("XXM_TESTING", "1")
    monkeypatch.setattr(drive_account_lsdir_scan, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(lsdir_pipeline, "SessionLocal", lambda: db_session)
    # 防止测试内 close 关闭共享 db_session
    orig_close = db_session.close
    monkeypatch.setattr(db_session, "close", lambda: None)

    ls_calls: list[str] = []

    class _Fake115Adapter:
        def ls_dir(self, fid: str, max_items: int = 0):
            ls_calls.append(str(fid))
            if str(fid) == "fid_root":
                return {
                    "data": {
                        "list": [
                            {"fid": "fid_d1", "file_name": "电影", "dir": True},
                            {"fid": "fid_d2", "file_name": "剧集", "dir": True},
                        ]
                    }
                }
            if str(fid) == "fid_d1":
                return {"data": {"list": [{"fid": "f1", "file_name": "A.mkv", "dir": False, "size": 100}]}}
            if str(fid) == "fid_d2":
                return {"data": {"list": [{"fid": "f2", "file_name": "B.mkv", "dir": False, "size": 200}]}}
            return {"data": {"list": []}}

    monkeypatch.setattr(drive_account_lsdir_scan, "_resolve_dir_fid", lambda ad, p: "fid_root")
    cancel_ev = threading.Event()

    def _pause_after_first(st, cur_path, pending_q):
        if st.scanned_dirs >= 1:
            cancel_ev.set()

    scope = {
        "cache_base_path": None,
        "static_cache_base_path": "/媒体库",
        "static_signature": "sig_80t",
        "lsdir_signature": None,
    }
    target = drive_account_lsdir_scan.TargetPathSpec(full_path="/媒体库", recursive=True, is_static=True)

    # 第一次扫描：扫完根目录（发现 电影/剧集 2 个待扫子目录）后触发安全暂停
    st1 = drive_account_lsdir_scan._refresh_account_paths(
        account_id=int(acc.id),
        drive_type="115",
        adapter=_Fake115Adapter(),
        target_paths=[target],
        lsdir_scope=scope,
        progress_hook=_pause_after_first,
        request_interval_sec=0.2,
        cancel_event=cancel_ev,
    )
    assert st1.paused is True
    assert st1.scanned_dirs == 1
    assert st1.pending_dirs == 2
    assert drive_account_lsdir_scan.scan_is_complete(st1, account_id=int(acc.id), drive_type="115") is False

    cp_summary = drive_account_lsdir_static_state.get_lsdir_checkpoint_summary(int(acc.id), "115")
    assert cp_summary is not None
    assert cp_summary["status"] == "paused"
    assert cp_summary["pending_dirs"] == 2

    # 第二次扫描（无暂停信号）：命中静态断点续扫，不重复扫 fid_root，直接扫完 fid_d1 与 fid_d2
    ls_calls.clear()
    st2 = drive_account_lsdir_scan._refresh_account_paths(
        account_id=int(acc.id),
        drive_type="115",
        adapter=_Fake115Adapter(),
        target_paths=[target],
        lsdir_scope=scope,
        request_interval_sec=0.2,
    )
    assert st2.paused is False
    assert st2.resumed_from_checkpoint is True
    assert "fid_root" not in ls_calls
    assert set(ls_calls) == {"fid_d1", "fid_d2"}
    assert drive_account_lsdir_static_state.get_lsdir_checkpoint_summary(int(acc.id), "115") is None

    # 2) 验证增量同步（mode="incremental"）对已完成首扫的静态归档库跳过重扫（不调用 refresh_drive_account_lsdir_paths）
    update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_root_dir": "/strm_80t_test",
            "strm_prefix_url": "http://127.0.0.1:5115",
        },
    )
    db_session.commit()

    refresh_invoked: list[tuple[int, str]] = []
    monkeypatch.setattr(
        drive_account_lsdir_scan,
        "refresh_drive_account_lsdir_paths",
        lambda acc_id, **kw: (refresh_invoked.append((acc_id, str(kw.get("savepath")))), drive_account_lsdir_scan.ScanStats())[1],
    )
    inc_res = dl302_strm.run_strm_sync(
        db_session,
        mode="incremental",
        account_ids=[int(acc.id)],
        dry_run=True,
        refresh_first=True,
    )
    assert inc_res["ok"] is True
    assert refresh_invoked == []
    assert "115大库测试" in (inc_res.get("skipped_static_accounts") or [])
    monkeypatch.setattr(db_session, "close", orig_close)


def test_cas_cloud139_rapid_upload_partinfos_and_error_surface():
    """回归 1（CAS 移动 139）：/hcy/file/create 必带合规 partInfos（53.3GB 用 512MiB 分片且封顶 100 片），报错必透传原始 desc。"""
    from app.services import cas_rapid_upload

    # 1) 53.3 GB 蓝光原盘分片构造
    size_53g = int(53.3 * 1024 * 1024 * 1024)
    parts_53g = cas_rapid_upload._build_cloud139_part_infos(size_53g)
    assert len(parts_53g) == 100
    assert parts_53g[0]["partNumber"] == 1
    assert parts_53g[0]["partSize"] == 512 * 1024 * 1024
    assert "start" not in parts_53g[0]
    assert "end" not in parts_53g[0]
    assert parts_53g[0]["parallelHashCtx"]["partOffset"] == 0
    assert parts_53g[1]["partNumber"] == 2
    assert parts_53g[1]["parallelHashCtx"]["partOffset"] == 512 * 1024 * 1024

    # 2) 普通 250 MB 文件使用 100 MiB 分片（共 3 片）
    parts_250m = cas_rapid_upload._build_cloud139_part_infos(250 * 1024 * 1024)
    assert len(parts_250m) == 3
    assert [p["partSize"] for p in parts_250m] == [100 * 1024 * 1024, 100 * 1024 * 1024, 50 * 1024 * 1024]

    # 3) 验证 _rapid_cloud139 真实发送 partInfos 且命中 rapidUpload 返回 matched=True
    captured: list[dict] = []

    class _Ok139Adapter:
        is_active = True

        def _ensure_authenticated(self):
            return None

        def get_fids(self, paths):
            return [{"fid": "fid_dir_1"}]

        def _personal_kd_post(self, path, payload, parent_fid):
            captured.append({"path": path, "payload": payload, "parent_fid": parent_fid})
            return {"fileId": "fid_53g_ok", "fileName": "Remux.mkv", "rapidUpload": True}

    hashes = cas_rapid_upload.FileHashes(
        size=size_53g,
        md5="",
        sha1="",
        sha256="a" * 64,
        pre_sha1="",
        pre_md5="",
        slice_md5="",
    )
    res_ok = cas_rapid_upload._rapid_cloud139(
        _Ok139Adapter(),
        parent_path="/cas/_legacy_casx/Movies",
        file_name="Remux.mkv",
        hashes=hashes,
    )
    assert res_ok.matched is True
    assert res_ok.file_id == "fid_53g_ok"
    assert len(captured) == 1
    sent_payload = captured[0]["payload"]
    assert isinstance(sent_payload.get("partInfos"), list) and len(sent_payload["partInfos"]) == 100
    assert sent_payload["contentHash"] == "a" * 64
    assert sent_payload["contentHashAlgorithm"] == "SHA256"

    # 4) 上游报错时必须透传真实原因（不再吞成模糊未命中）
    class _Fail139Adapter(_Ok139Adapter):
        def _personal_kd_post(self, path, payload, parent_fid):
            raise RuntimeError("分片列表不允许为空")

    res_err = cas_rapid_upload._rapid_cloud139(
        _Fail139Adapter(),
        parent_path="/cas/_legacy_casx/Movies",
        file_name="Remux.mkv",
        hashes=hashes,
    )
    assert res_err.matched is False
    assert "分片列表不允许为空" in res_err.reason


def test_quark_intranet_transport_range_decision_and_config(db_session):
    """回归 2（夸克 302 限速）：auto 下无界/超大 Range 强制窗口反代，小有界 Range 与 HEAD 保持 307；配置可保存。"""
    from app.api.routes.dl2 import should_force_quark_windowed_proxy

    # auto 模式
    assert should_force_quark_windowed_proxy(None, is_head=False, transport_mode="auto")[0] is True
    assert should_force_quark_windowed_proxy("bytes=0-", is_head=False, transport_mode="auto") == (True, "quark-unbounded-range-proxy")
    assert should_force_quark_windowed_proxy("bytes=2000000000-", is_head=False, transport_mode="auto") == (True, "quark-unbounded-range-proxy")
    assert should_force_quark_windowed_proxy("bytes=0-104857600", is_head=False, transport_mode="auto") == (True, "quark-large-range-proxy")
    # <= 64 MiB 有界 Range 走 307
    assert should_force_quark_windowed_proxy("bytes=0-1048575", is_head=False, transport_mode="auto") == (False, "")
    assert should_force_quark_windowed_proxy("bytes=0-67108863", is_head=False, transport_mode="auto") == (False, "")
    # HEAD 和 .m3u8 不走窗口反代
    assert should_force_quark_windowed_proxy("bytes=0-", is_head=True, transport_mode="auto") == (False, "")
    assert should_force_quark_windowed_proxy("bytes=0-", is_head=False, transport_mode="auto", is_m3u8=True) == (False, "")
    # proxy / redirect 显式模式
    assert should_force_quark_windowed_proxy("bytes=0-1023", is_head=False, transport_mode="proxy") == (True, "quark-forced-proxy")
    assert should_force_quark_windowed_proxy("bytes=0-", is_head=False, transport_mode="redirect") == (False, "")

    # 配置持久化与读取
    update_dl302_setting(db_session, payload={"quark_intranet_transport": "proxy"})
    db_session.commit()
    dl2_redirect.invalidate_dl2_routing_policy_cache()
    opts = dl2_redirect.get_dl2_playback_options(db_session)
    assert opts["quark_intranet_transport"] == "proxy"
    update_dl302_setting(db_session, payload={"quark_intranet_transport": "auto"})
    db_session.commit()


def test_reverse_proxy_listen_addr_parse_real_bind_and_conflict(db_session, monkeypatch):
    """回归 3（反代 8097）：兼容 listen_addr ':PORT'、子线程真正监听可 TCP 连接，端口冲突时报 running=False + last_error。"""
    import socket

    # 1) 字段解析兼容 listen_addr / listen_port / enabled=False
    assert dl2_reverse_proxy.parse_proxy_target_listen_addr({"listen_addr": ":8097", "enabled": True}) == ("0.0.0.0", 8097)
    assert dl2_reverse_proxy.parse_proxy_target_listen_addr({"listen_addr": "127.0.0.1:8098", "enabled": True}) == ("127.0.0.1", 8098)
    assert dl2_reverse_proxy.parse_proxy_target_listen_addr({"listen_port": 8099, "enabled": True}) == ("0.0.0.0", 8099)
    assert dl2_reverse_proxy.parse_proxy_target_listen_addr({"listen_addr": ":8097", "enabled": False}) == ("", 0)

    # 2) 找一个本机空闲高端口，验证子线程 uvicorn 真正 bind 且 TCP 可连
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    update_dl302_setting(
        db_session,
        payload={
            "proxy_targets": [
                {
                    "id": "emby_test",
                    "name": "Emby反代",
                    "type": "emby",
                    "target_url": "http://192.168.1.50:8096",
                    "listen_addr": f"127.0.0.1:{free_port}",
                    "path_offset": 0,
                    "enabled": True,
                }
            ]
        },
    )
    db_session.commit()

    monkeypatch.setenv("REVERSE_PROXY_302_ENABLED", "1")
    from app.db import session as db_session_mod

    orig_close = db_session.close
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(db_session_mod, "SessionLocal", lambda: db_session)

    try:
        st = dl2_reverse_proxy.reload_reverse_proxy()
        assert st["enabled"] is True
        assert st["running"] is True
        assert st["last_error"] is None
        assert len(st["listeners"]) == 1
        assert st["listeners"][0]["port"] == free_port
        assert st["listeners"][0]["listening"] is True

        # 真实 TCP 连接确认不是假活
        with socket.create_connection(("127.0.0.1", free_port), timeout=1.5) as conn:
            assert conn is not None

        # 3) 占用端口后重载，绝不能伪绿 running=True，必须落 last_error
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = blocker.getsockname()[1]
            update_dl302_setting(
                db_session,
                payload={
                    "proxy_targets": [
                        {
                            "id": "emby_busy",
                            "name": "冲突端口",
                            "type": "emby",
                            "target_url": "http://192.168.1.50:8096",
                            "listen_addr": f"127.0.0.1:{busy_port}",
                            "path_offset": 0,
                            "enabled": True,
                        }
                    ]
                },
            )
            db_session.commit()
            st_fail = dl2_reverse_proxy.reload_reverse_proxy()
            assert st_fail["running"] is False
            assert st_fail["last_error"]
            assert st_fail["listeners"][0]["listening"] is False
    finally:
        monkeypatch.setenv("REVERSE_PROXY_302_ENABLED", "0")
        dl2_reverse_proxy.reload_reverse_proxy()
        monkeypatch.setattr(db_session, "close", orig_close)


def test_issue6_sanitize_shareurl_cloud139_and_subdir_whitelist():
    """回归（GitHub Issue #6 P0）：保留移动 139 #/w/i/... 必填分享路由与非空子目录 #/list/share/<fid>，不误裁为裸域名。"""
    from app.services.task_share_links import sanitize_shareurl

    assert (
        sanitize_shareurl("https://yun.139.com/shareweb/#/w/i/2yA8NnRWUbpfj")
        == "https://yun.139.com/shareweb/#/w/i/2yA8NnRWUbpfj"
    )
    assert (
        sanitize_shareurl("https://yun.139.com/shareweb/#/w/i/2yA8NnRWUbpfj?fid=dir123")
        == "https://yun.139.com/shareweb/#/w/i/2yA8NnRWUbpfj?fid=dir123"
    )
    assert (
        sanitize_shareurl("https://h5.cloud.189.cn/share.html#/t/abc12345")
        == "https://h5.cloud.189.cn/share.html#/t/abc12345"
    )
    assert (
        sanitize_shareurl("https://pan.quark.cn/s/abc123#/list/share/fid999888")
        == "https://pan.quark.cn/s/abc123#/list/share/fid999888"
    )
    assert (
        sanitize_shareurl("https://115cdn.com/s/sw123#abcd")
        == "https://115cdn.com/s/sw123#abcd"
    )
    # 空壳 #/list/share 与无意义锚点仍清洗掉
    assert sanitize_shareurl("https://pan.quark.cn/s/abc123#/list/share") == "https://pan.quark.cn/s/abc123"
    assert sanitize_shareurl("https://pan.quark.cn/s/abc123#top") == "https://pan.quark.cn/s/abc123"


def test_issue3_opencode_go_session_header_and_anthropic_fallback(monkeypatch):
    """回归（GitHub Issue #3 OpenCode Go）：自动注入 x-opencode-session 头、自建中转 400 自愈重试及 Anthropic /messages 回退。"""
    import socket as _socket
    from app.core import net_safety as _net_safety
    from app.services.monitor_organize import ai_provider

    monkeypatch.setattr(
        _net_safety.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    # 1) 直连 opencode.ai/zen/go/v1 主动携带稳定 x-opencode-session 与 UA
    seen_headers: list[dict] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    def _ok_post(url, *, headers=None, json=None, timeout=None, allow_redirects=False):
        seen_headers.append(dict(headers or {}))
        return _Resp(200, {"model": "deepseek-v4-flash", "choices": [{"message": {"content": '{"ping":1}'}}]})

    body, err, _meta = ai_provider.post_openai_compatible(
        base_url="https://opencode.ai/zen/go/v1",
        api_key="sk-test-go",
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": "hi"}],
        post_fn=_ok_post,
    )
    assert err == "" and body is not None
    assert seen_headers[0].get("x-opencode-session", "").startswith("cloudautostrm-")
    assert seen_headers[0].get("User-Agent", "").startswith("opencode/")

    # 2) 自定义中转域名首次缺 x-opencode-session 返 400 MissingSessionID -> 自动补头重试成功
    relay_calls: list[dict] = []

    def _relay_post(url, *, headers=None, json=None, timeout=None, allow_redirects=False):
        relay_calls.append(dict(headers or {}))
        if "x-opencode-session" not in (headers or {}):
            return _Resp(400, {"error": {"type": "MissingSessionID", "message": "Request is missing x-opencode-session"}})
        return _Resp(200, {"model": "glm-5.3", "choices": [{"message": {"content": "ok"}}]})

    body2, err2, meta2 = ai_provider.post_openai_compatible(
        base_url="https://relay.example.com/v1",
        api_key="sk-relay",
        model="glm-5.3",
        messages=[{"role": "user", "content": "hi"}],
        post_fn=_relay_post,
    )
    assert err2 == "" and body2 is not None
    assert len(relay_calls) == 2
    assert "opencode_session_header" in meta2["adapted"]

    # 3) OpenCode Go Anthropic /messages 回退（MiniMax/Claude 模型）
    anth_urls: list[str] = []

    def _anth_post(url, *, headers=None, json=None, timeout=None, allow_redirects=False):
        anth_urls.append(url)
        if url.endswith("/chat/completions"):
            return _Resp(404, {"error": {"message": "This model uses Anthropic /v1/messages endpoint"}})
        assert url.endswith("/messages")
        assert headers.get("x-api-key") == "sk-go-anth"
        assert headers.get("anthropic-version") == "2023-06-01"
        assert "x-opencode-session" in headers
        return _Resp(200, {"model": "minimax-m2.7", "content": [{"type": "text", "text": '{"ping":1}'}]})

    body3, err3, meta3 = ai_provider.post_openai_compatible(
        base_url="https://opencode.ai/zen/go/v1",
        api_key="sk-go-anth",
        model="minimax-m2.7",
        messages=[{"role": "user", "content": "hi"}],
        post_fn=_anth_post,
    )
    assert err3 == "" and body3 is not None
    assert meta3["api_mode"] == "anthropic_messages"
    assert body3["choices"][0]["message"]["content"] == '{"ping":1}'


def test_issue5_quark_stats_metrics_snapshot():
    """回归（GitHub Issue #5 L4）：dl2_stats 输出夸克 link_method / transport / window_bytes / fallback_total。"""
    dl2_redirect.dl2_stats.record_quark_playback(api_source="tv", transport="302", fallback=False)
    dl2_redirect.dl2_stats.record_quark_playback(api_source="web", transport="proxy", fallback=True)
    dl2_redirect.dl2_stats.record_quark_window_bytes(8 * 1024 * 1024)
    snap = dl2_redirect.dl2_stats.snapshot()
    qm = snap.get("quark_metrics") or {}
    assert qm["link_method"]["tv"] >= 1
    assert qm["link_method"]["web"] >= 1
    assert qm["transport"]["302"] >= 1
    assert qm["transport"]["proxy"] >= 1
    assert qm["window_bytes"] >= 8 * 1024 * 1024
    assert qm["fallback_total"] >= 1








