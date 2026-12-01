"""v2.31.0 专项单测：
- D-1: library_migrate._dst_exists 三态（True / False / None）+ _walk_path_fid 逐级 fid 解析 + preflight 故障拦截；
- D-2: 夸克/UC 回收站还原端点 recycle/recover + 异步 task_id 轮询与 pending 处理；
- /dl2/ 流式反代引擎（夸克/UC/光鸭 + 片头 2MB / 片尾 1MB 内存快缓 + 天翼 >950MB 短路 + 下一集自然排序查找 + /api/dl2/resolve 脱敏）。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.adapters.uc_adapter import UCAdapter
from app.services import dl2_redirect, library_migrate
from app.services.dl2_stream_proxy import (
    _CachedRangeChunk,
    is_head_or_tail_range,
    range_block_cache,
)


class _FakeTreeAdapter:
    def __init__(self, tree: dict[str, list[dict]], *, fail_fid: str | None = None, error_code_fid: str | None = None):
        self.tree = tree
        self.fail_fid = fail_fid
        self.error_code_fid = error_code_fid
        self.calls: list[str] = []

    def ls_dir(self, fid: str):
        self.calls.append(str(fid))
        if self.fail_fid is not None and str(fid) == self.fail_fid:
            raise RuntimeError("network timeout")
        if self.error_code_fid is not None and str(fid) == self.error_code_fid:
            return {"code": 500, "message": "upstream error", "data": {"list": []}}
        return {"code": 0, "data": {"list": self.tree.get(str(fid), [])}}


def test_d1_dst_exists_tri_state_and_preflight():
    tree = {
        "0": [{"fid": "f_media", "file_name": "媒体库", "dir": True}],
        "f_media": [{"fid": "f_tv", "file_name": "电视剧", "dir": True}],
        "f_tv": [{"fid": "f_kr", "file_name": "韩剧", "dir": True}],
        "f_kr": [{"fid": "f_winter", "file_name": "冬季 (2026)", "dir": True}],
    }
    ad_ok = _FakeTreeAdapter(tree)
    assert library_migrate._dst_exists(ad_ok, "/媒体库/电视剧/韩剧/冬季 (2026)") is True
    assert library_migrate._dst_exists(ad_ok, "/媒体库/电视剧/韩剧/未搬运剧 (2026)") is False
    assert library_migrate._dst_exists(ad_ok, "/媒体库/不存在父级/剧 (2026)") is False

    # 故障注入：列目录抛异常 -> 必须返回 None（无法确认），绝不能误判为 False
    ad_err = _FakeTreeAdapter(tree, fail_fid="f_kr")
    assert library_migrate._dst_exists(ad_err, "/媒体库/电视剧/韩剧/冬季 (2026)") is None

    # 故障注入：返回非 0 code -> 必须返回 None
    ad_code_err = _FakeTreeAdapter(tree, error_code_fid="f_kr")
    assert library_migrate._dst_exists(ad_code_err, "/媒体库/电视剧/韩剧/冬季 (2026)") is None

    # preflight 遇到 dst_exists=None 时 allowed=False 且 reason 含「无法确认」
    with (
        patch.object(library_migrate, "resolve_write_adapter", side_effect=[(MagicMock(), "夸克"), (ad_err, "电信网盘")]),
        patch.object(library_migrate, "_collect", return_value=([{"rel": "Season 01/a.mkv", "size": 1000, "fid": "f1"}], 1000)),
    ):
        res = library_migrate.preflight(
            None,
            src_account_name="夸克",
            dst_account_name="电信网盘",
            work_path="/媒体库/电视剧/韩剧/冬季 (2026)",
            conflict_policy="skip",
        )
        assert res["dst_exists"] is None
        assert res["allowed"] is False
        assert "无法确认" in str(res.get("reason") or "")


def test_d2_quark_and_uc_recycle_recover_endpoint():
    q = QuarkAdapter(cookie="test=1", no_login=True)
    fake_post = MagicMock()
    fake_post.json.return_value = {"status": 200, "code": 0, "data": {"task_id": "t_rec_1", "finish": True}}
    with patch.object(q, "_send_request", return_value=fake_post) as mock_send:
        res = q.recycle_restore(["rec-1"])
        assert res["code"] == 0
        called_url = mock_send.call_args.args[1]
        assert called_url.endswith("/1/clouddrive/file/recycle/recover")
        assert mock_send.call_args.kwargs["json"]["record_list"] == ["rec-1"]

    uc = UCAdapter(cookie="test=1", no_login=True)
    fake_uc_resp = MagicMock()
    with (
        patch.object(uc, "_send_request", return_value=fake_uc_resp) as mock_uc,
        patch.object(uc, "_safe_json", return_value={"status": 200, "code": 0, "data": {"finish": True}}),
    ):
        res_uc = uc.recycle_restore(["rec-uc-1"])
        assert res_uc["code"] == 0
        assert mock_uc.call_args.args[1].endswith("/1/clouddrive/file/recycle/recover")


def test_cloud189_large_file_shortcut_and_native_families():
    ad = Cloud189Adapter(cookie="", config={}, no_login=True)
    with (
        patch.object(ad, "_ensure_login", return_value=True),
        patch.object(ad, "_request_json", return_value={"res_code": 0, "fileDownloadUrl": "https://cdn189.example/big.mkv"}) as mock_req,
    ):
        # >950MB 直接短路走 getFileInfo.action，不先打 getFileDownloadUrl.action
        url = ad.get_download_url_by_fid("fid_big", file_size=1_700_000_000)
        assert url == "https://cdn189.example/big.mkv"
        assert mock_req.call_count == 1
        assert "getFileInfo.action" in mock_req.call_args.args[1]

    with (
        patch.object(ad, "_ensure_login", return_value=True),
        patch.object(ad, "_request_json", return_value={"res_code": 0, "familyInfoResp": [{"familyId": "9988", "remarkName": "我的家庭云"}]}),
    ):
        fams = ad.list_families()
        assert len(fams) == 1
        assert fams[0]["family_id"] == "9988"
        assert fams[0]["remark_name"] == "我的家庭云"


def test_dl2_stream_proxy_head_tail_cache_and_quark_info():
    # 片头 2MB 窗口命中、片尾 1MB 窗口命中、中间段不进缓存
    assert is_head_or_tail_range("bytes 0-65535/1000000000", 65536) is True
    assert is_head_or_tail_range("bytes 999500000-999999999/1000000000", 500000) is True
    assert is_head_or_tail_range("bytes 50000000-50065535/1000000000", 65536) is False

    range_block_cache.clear()
    range_block_cache.set(
        ("quark", "fid1", "bytes=0-1023"),
        _CachedRangeChunk(status_code=206, body=b"A" * 1024, headers={"content-length": "1024"}, expires_at=9999999999.0),
    )
    hit = range_block_cache.get(("quark", "fid1", "bytes=0-1023"))
    assert hit is not None and len(hit.body) == 1024
    snap = range_block_cache.snapshot()
    assert snap["hits"] >= 1 and snap["used_bytes"] == 1024
    range_block_cache.clear()

    # 夸克 get_download_info_by_fid 返回直链与 Cookie/Referer 头
    q = QuarkAdapter(cookie="k1=v1", no_login=True)
    with patch.object(
        q,
        "download",
        return_value=({"code": 0, "data": [{"download_url": "https://cdn-q.example/e01.mkv", "file_name": "e01.mkv", "size": 2048}]}, "k2=v2"),
    ):
        info = q.get_download_info_by_fid("fid_q1")
        assert info["url"] == "https://cdn-q.example/e01.mkv"
        assert "k1=v1" in info["headers"]["Cookie"] and "k2=v2" in info["headers"]["Cookie"]
        assert info["headers"]["Referer"] == "https://pan.quark.cn/"

    # 自然排序工具验证：S01E2 排在 S01E10 前面
    names = ["剧.S01E10.mkv", "剧.S01E2.mkv", "剧.S01E1.mkv"]
    assert sorted(names, key=dl2_redirect._natural_key) == ["剧.S01E1.mkv", "剧.S01E2.mkv", "剧.S01E10.mkv"]
