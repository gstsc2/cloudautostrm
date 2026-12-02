"""v2.38.3 综艺 Emby 槽位编号（variety_episode_mode='slot'）+ 真实期号 NFO 双链路 + 存量重编回归测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.strm_scrape import StrmScrapeItem
from app.services.media_post import nfo as nfo_service
from app.services.monitor_organize import applier, episode_seq, identify, renumber, runner
from app.services.strm_scrape import scraper as strm_scraper


def _make_variety_task(
    db_session,
    *,
    dir_path: str = "/待整理/综艺",
    mode: str = "slot",
    name: str = "综艺槽位测试",
):
    src = MonitorSource(
        name=f"src-{name}",
        account_name="quark",
        dir_path=dir_path,
        recursive=True,
        poll_seconds=600,
        enabled=True,
    )
    db_session.add(src)
    db_session.flush()
    task = MonitorOrganizeTask(
        name=name,
        source_id=src.id,
        target_root="/媒体库",
        mode="dry_run",
        conflict_policy="skip",
        action_type="move",
        media_type="tv",
        dir_layout="auto",
        use_tmdb=False,
        ai_enabled=False,
        period_tag=True,
        variety_episode_mode=mode,
        enabled=True,
    )
    db_session.add(task)
    db_session.flush()
    return src, task


def test_variety_slot_out_of_order_incremental_and_idempotent(db_session, fake_adapter):
    """用例 1：《后会友期》乱序增量入库幂等测试，老文件集号零漂移且排序严格递增。"""
    base = "/待整理/综艺"
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 抢先版.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第4期 上.mp4")
    src, task = _make_variety_task(db_session, dir_path=base, mode="slot", name="后会友期-乱序")
    db_session.commit()

    run1 = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    items1 = {it.origin_name: it for it in run1.items}
    assert items1["后会友期 第3期 抢先版.mp4"].episode == 330
    assert "S01E0330" in (items1["后会友期 第3期 抢先版.mp4"].target_name or "")
    assert items1["后会友期 第4期 上.mp4"].episode == 401
    assert "S01E0401" in (items1["后会友期 第4期 上.mp4"].target_name or "")

    # 第二批补入：第3期 上、第3期 下、第3期 加更版、第3期 沉浸版 下
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 上.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 下.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 加更版.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 沉浸版 下.mp4")
    # 全部置为 pending 模拟重扫全集，验证老文件集号零漂移
    for rec in db_session.query(MonitorFileRecord).filter(MonitorFileRecord.source_id == src.id).all():
        rec.status = "pending"
    db_session.commit()

    run2 = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    items2 = {it.origin_name: it for it in run2.items}
    expected = {
        "后会友期 第3期 上.mp4": (301, "S01E0301"),
        "后会友期 第3期 下.mp4": (310, "S01E0310"),
        "后会友期 第3期 沉浸版 下.mp4": (325, "S01E0325"),
        "后会友期 第3期 抢先版.mp4": (330, "S01E0330"),
        "后会友期 第3期 加更版.mp4": (340, "S01E0340"),
        "后会友期 第4期 上.mp4": (401, "S01E0401"),
    }
    for fname, (ep_no, ep_code) in expected.items():
        assert items2[fname].episode == ep_no, f"{fname}: got {items2[fname].episode}"
        assert ep_code in (items2[fname].target_name or ""), f"{fname}: {items2[fname].target_name}"

    ordered_eps = [items2[k].episode for k in expected]
    assert ordered_eps == [301, 310, 325, 330, 340, 401]
    assert ordered_eps == sorted(ordered_eps)


def test_variety_per_file_mode_no_longer_clobbered_by_period_no(db_session, fake_adapter):
    """回归：修复 runner.py 在 per_file 模式下 ep_seq 被 period_no 无条件覆盖的 Bug。"""
    base = "/待整理/综艺PF"
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 上.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 下.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 加更版.mp4")
    _src, task = _make_variety_task(db_session, dir_path=base, mode="per_file", name="后会友期-per-file")
    db_session.commit()

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    eps = sorted(it.episode for it in run.items)
    assert eps == [1, 2, 3]


def test_variety_slot_pilot_and_pure_date_fragments(db_session, fake_adapter):
    """用例 2：先导片 → S01E0001；纯月日 11.26上 / 11.26下 → S01E112601 / S01E112610。"""
    assert episode_seq.compute_variety_slot_episode(0, None, "", "先导片") == 1
    assert episode_seq.compute_variety_slot_episode(None, 1126, "上", "") == 112601
    assert episode_seq.compute_variety_slot_episode(None, 1126, "下", "") == 112610

    base = "/待整理/综艺日期"
    fake_adapter.add_file(f"{base}/后会友期/先导片.mp4")
    fake_adapter.add_file(f"{base}/后会友期/11.26上.mp4")
    fake_adapter.add_file(f"{base}/后会友期/11.26下.mp4")
    _src, task = _make_variety_task(db_session, dir_path=base, mode="slot", name="后会友期-先导与日期")
    db_session.commit()

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    items = {it.origin_name: it for it in run.items}
    assert items["先导片.mp4"].episode == 1
    assert "S01E0001" in (items["先导片.mp4"].target_name or "")
    assert items["11.26上.mp4"].episode == 112601
    assert "S01E112601" in (items["11.26上.mp4"].target_name or "")
    assert items["11.26下.mp4"].episode == 112610
    assert "S01E112610" in (items["11.26下.mp4"].target_name or "")


def test_standard_tv_drama_unaffected_in_slot_mode(db_session, fake_adapter):
    """用例 3：普通剧集 `权力的游戏.S01E03.mkv` 在 slot 模式下保持 S01E03，NFO 不加 lockdata。"""
    base = "/待整理/电视剧"
    fake_adapter.add_file(f"{base}/权力的游戏/权力的游戏.S01E03.mkv")
    _src, task = _make_variety_task(db_session, dir_path=base, mode="slot", name="普通剧集-slot")
    db_session.commit()

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    item = run.items[0]
    assert item.season == 1
    assert item.episode == 3
    assert item.target_name == "权力的游戏.S01E03.mkv"

    details = {
        "id": 1399,
        "name": "权力的游戏",
        "first_air_date": "2011-04-17",
        "seasons_full": [
            {
                "season_number": 1,
                "episodes": [
                    {"episode_number": 3, "name": "雪诺大人", "overview": "第3集剧情简介", "air_date": "2011-05-01"}
                ],
            }
        ],
    }
    nfo_xml = nfo_service.render_episode_nfo(item, details).decode("utf-8")
    root = ET.fromstring(nfo_xml)
    assert root.findtext("season") == "1"
    assert root.findtext("episode") == "3"
    assert root.findtext("title") == "雪诺大人"
    assert root.findtext("plot") == "第3集剧情简介"
    assert root.find("lockdata") is None


def test_variety_nfo_dual_pipeline_real_period_tmdb_and_lockdata(db_session, tmp_path: Path, monkeypatch):
    """用例 4：单集 NFO 双链路（media_post/nfo.py + strm_scrape/scraper.py）对齐验证。"""
    details = {
        "id": 299999,
        "name": "后会友期",
        "original_name": "后会友期",
        "first_air_date": "2026-10-01",
        "overview": "整季总简介",
        "poster_path": "/poster.jpg",
        "backdrop_path": "/fanart.jpg",
        "seasons_full": [
            {
                "season_number": 1,
                "episodes": [
                    {
                        "episode_number": 3,
                        "name": "老友重逢露营夜",
                        "overview": "第3期真实TMDB简介",
                        "air_date": "2026-10-22",
                        "still_path": "/ep3_still.jpg",
                    }
                ],
            }
        ],
    }

    # 4a) identify_file 解析已槽位命名的 STRM 时，必须保留 episode=340 不被第3期倒灌覆盖成 3
    id_res = identify.identify_file(
        db_session,
        file_name="后会友期.S01E0340.第3期.加更版.strm",
        parent_dir="电视剧/综艺/后会友期/Season 01",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert id_res.season == 1
    assert id_res.episode == 340
    assert id_res.period_no == 3

    # 4b) media_post/nfo.py 直出
    proxy = SimpleNamespace(
        title="后会友期",
        year=2026,
        season=1,
        episode=340,
        tmdb_id=299999,
        target_name="后会友期.S01E0340.第3期.加更版.mp4",
    )
    nfo_xml = nfo_service.render_episode_nfo(proxy, details).decode("utf-8")
    root = ET.fromstring(nfo_xml)
    assert root.findtext("season") == "1"
    assert root.findtext("episode") == "340"
    assert "第3期" in (root.findtext("title") or "")
    assert "加更版" in (root.findtext("title") or "")
    assert root.findtext("plot") == "第3期真实TMDB简介"
    assert root.findtext("aired") == "2026-10-22"
    assert root.findtext("lockdata") == "true"

    # 4c) strm_scrape/scraper.py 独立刮削链路（含缩略图按真实第 3 集 still_path 下载）
    ep_dir = tmp_path / "后会友期" / "Season 01"
    ep_dir.mkdir(parents=True)
    strm_file = ep_dir / "后会友期.S01E0340.第3期.加更版.strm"
    strm_file.write_text("http://127.0.0.1:5116/dl2/quark/test.mp4", encoding="utf-8")

    scrape_row = StrmScrapeItem(
        rel_path="后会友期/Season 01/后会友期.S01E0340.第3期.加更版.strm",
        dir_rel="后会友期/Season 01",
        file_name="后会友期.S01E0340.第3期.加更版.strm",
        media_type="tv",
        title="后会友期",
        year=2026,
        season=1,
        episode=340,
        tmdb_id=299999,
        status="pending",
    )
    db_session.add(scrape_row)
    db_session.commit()

    downloaded_urls: list[tuple[str, str]] = []

    def _fake_download_image(url: str, dest: Path, *, overwrite: bool = False, timeout: int = 12) -> str:
        downloaded_urls.append((url, dest.name))
        dest.write_bytes(b"img")
        return "downloaded"

    monkeypatch.setattr(strm_scraper, "get_tmdb_detail_cached", lambda db, media_type, tmdb_id: (True, details, [], [], None))
    monkeypatch.setattr(nfo_service, "_download_image", _fake_download_image)

    st = strm_scraper._scrape_single(
        db_session,
        scrape_row,
        tmp_path,
        mode="overwrite",
        download_images=True,
        download_episode_thumbs=True,
    )
    assert st == "scraped"

    written_nfo = (ep_dir / "后会友期.S01E0340.第3期.加更版.nfo").read_text(encoding="utf-8")
    s_root = ET.fromstring(written_nfo)
    assert s_root.findtext("season") == "1"
    assert s_root.findtext("episode") == "340"
    assert "第3期" in (s_root.findtext("title") or "")
    assert "加更版" in (s_root.findtext("title") or "")
    assert s_root.findtext("plot") == "第3期真实TMDB简介"
    assert s_root.findtext("aired") == "2026-10-22"
    assert s_root.findtext("lockdata") == "true"
    assert any("/ep3_still.jpg" in u and fn == "后会友期.S01E0340.第3期.加更版-thumb.jpg" for u, fn in downloaded_urls)


def test_renumber_variety_slot_strategy_idempotent(db_session, monkeypatch):
    """用例 5：存量库 renumber_variety(strategy='slot') 一次重编为 0301/0310/0330/0340，二次运行 changed == 0。"""
    files_state = [
        {"fid": "1", "name": "后会友期.S01E03.第3期.上.mp4", "dir": False},
        {"fid": "2", "name": "后会友期.S01E03.第3期.下.mp4", "dir": False},
        {"fid": "3", "name": "后会友期.S01E03.第3期.抢先版.mp4", "dir": False},
        {"fid": "4", "name": "后会友期.S01E03.第3期.加更版.mp4", "dir": False},
    ]

    class _FakeAdapter:
        account_name = "我的夸克"
        is_active = True

        def init(self):
            return True

        def ls_dir(self, fid):
            return {"data": {"list": list(files_state)}}

        def rename(self, fid, new_name):
            for f in files_state:
                if f["fid"] == fid:
                    f["name"] = new_name
            return {"code": 0}

    fake_adapter = _FakeAdapter()

    class _FakeDbMgr:
        def __init__(self, db, no_login=False):
            self.manager = SimpleNamespace(
                get_adapter=lambda n: fake_adapter,
                get_default_adapter=lambda: fake_adapter,
            )

        def get_adapter_for_task(self, task, allow_inactive=False):
            return fake_adapter

    monkeypatch.setattr(renumber, "DatabaseAccountManager", _FakeDbMgr)
    monkeypatch.setattr(applier, "path_to_fid", lambda adapter, root: "root_fid")

    res1 = renumber.renumber_variety(
        db_session,
        root="/媒体库/电视剧/综艺/后会友期/Season 01",
        account_name="我的夸克",
        dry_run=False,
        strategy="slot",
    )
    assert res1["strategy"] == "slot"
    assert res1["changed"] == 4
    renamed = {f["fid"]: f["name"] for f in files_state}
    assert renamed["1"] == "后会友期.S01E0301.第3期.上.mp4"
    assert renamed["2"] == "后会友期.S01E0310.第3期.下.mp4"
    assert renamed["3"] == "后会友期.S01E0330.第3期.抢先版.mp4"
    assert renamed["4"] == "后会友期.S01E0340.第3期.加更版.mp4"

    # 二次运行完全幂等：changed == 0
    res2 = renumber.renumber_variety(
        db_session,
        root="/媒体库/电视剧/综艺/后会友期/Season 01",
        account_name="我的夸克",
        dry_run=True,
        strategy="slot",
    )
    assert res2["changed"] == 0
    assert res2["skipped"] == 4


def test_renumber_variety_progress_callback_and_cancel(db_session, monkeypatch):
    """验证 renumber_variety 的两阶段实时进度回调（scan -> rename done/total）与安全停止。"""
    import threading

    files_state = [
        {"fid": "1", "name": "后会友期.S01E03.第3期.上.mp4", "dir": False},
        {"fid": "2", "name": "后会友期.S01E03.第3期.下.mp4", "dir": False},
        {"fid": "3", "name": "后会友期.S01E03.第3期.加更版.mp4", "dir": False},
    ]
    cancel_ev = threading.Event()
    events: list[dict] = []

    class _FakeAdapter:
        account_name = "我的夸克"
        is_active = True

        def init(self):
            return True

        def ls_dir(self, fid):
            return {"data": {"list": list(files_state)}}

        def rename(self, fid, new_name):
            # 第 1 条改完后触发安全停止
            cancel_ev.set()
            return {"code": 0}

    fake_adapter = _FakeAdapter()

    class _FakeDbMgr:
        def __init__(self, db, no_login=False):
            self.manager = SimpleNamespace(
                get_adapter=lambda n: fake_adapter,
                get_default_adapter=lambda: fake_adapter,
            )

        def get_adapter_for_task(self, task, allow_inactive=False):
            return fake_adapter

    monkeypatch.setattr(renumber, "DatabaseAccountManager", _FakeDbMgr)
    monkeypatch.setattr(applier, "path_to_fid", lambda adapter, root: "root_fid")

    res = renumber.renumber_variety(
        db_session,
        root="/媒体库/电视剧/综艺/后会友期",
        account_name="我的夸克",
        dry_run=False,
        strategy="slot",
        progress_cb=lambda p: events.append(dict(p)),
        cancel_event=cancel_ev,
    )
    assert res["cancelled"] is True
    assert res["changed"] == 1
    rename_events = [e for e in events if e.get("stage") == "rename"]
    assert rename_events and rename_events[0]["total"] == 3
    assert any(e.get("done") == 1 for e in rename_events)


def test_wecom_unified_sync_and_callback_diag(db_session):
    """验证企微应用收发合一同步（sync_notify -> QYWX_AM）及白名单拦截诊断记录。"""
    from app.services import wecom_agent
    from app.services.notifications.settings import get_runtime_notification_config

    aes_key = "a" * 43
    saved = wecom_agent.save_wecom_agent_config(
        db_session,
        {
            "enabled": True,
            "corp_id": "ww_test_corp",
            "agent_id": "1000009",
            "corp_secret": "sec_123456",
            "token": "tok_xyz",
            "encoding_aes_key": aes_key,
            "api_origin": "https://qyapi.weixin.qq.com",
            "default_touser": "ZhangSan",
            "allowed_users": ["ZhangSan"],
            "allow_all_users": False,
            "sync_notify": True,
            "notify_enabled": True,
        },
    )
    assert saved["corp_id"] == "ww_test_corp"
    notif = get_runtime_notification_config(db_session, include_wecom_agent_fallback=False)
    assert notif.get("QYWX_AM") == "ww_test_corp,sec_123456,1000009,ZhangSan"
    assert notif.get("__channel_enabled", {}).get("wecom_app") is True

    # 模拟未在白名单中的用户发消息 -> 应记录 forbidden_user 诊断而不是静默无痕
    inner_xml = (
        "<xml><ToUserName>ww_test_corp</ToUserName><FromUserName>OutsiderUser</FromUserName>"
        "<CreateTime>1700000000</CreateTime><MsgType>text</MsgType><Content>你好</Content><MsgId>m100</MsgId></xml>"
    )
    enc = wecom_agent.encrypt_wecom_message(aes_key, "ww_test_corp", inner_xml)
    sig = wecom_agent.compute_wecom_signature("tok_xyz", "1700000000", "n1", enc)
    body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
    res = wecom_agent.handle_wecom_callback_post(
        db_session,
        msg_signature=sig,
        timestamp="1700000000",
        nonce="n1",
        body_xml=body,
        sync_for_test=True,
    )
    assert res["action"] == "forbidden_user"
    masked = wecom_agent.mask_wecom_agent_config(wecom_agent.load_wecom_agent_config(db_session))
    assert masked["last_callback"]["status"] == "forbidden_user"
    assert masked["last_callback"]["from_user"] == "OutsiderUser"
