import json
import threading
from contextlib import contextmanager
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.core.errors import ApiError, bad_request
from app.core.net_safety import validate_local_organize_path, validate_safe_regex
from app.db.config_store import read_config_raw, write_config_raw
from app.db.session import session_scope
from .schemas import PtQbPluginConfig
from .security import origin, validate_url

CONFIG = "pt_qb_plugin_config"
STATE = "pt_qb_runtime_state"
_STATE_LOCK = threading.RLock()
_CONFIG_LOCK = threading.Lock()


def _fields(data):
    yield data["qb"], "password"
    for source in data["sources"]:
        yield source, "api_key"
        yield source, "rss_url"


def _decode(raw):
    data = PtQbPluginConfig.model_validate(raw or {}).model_dump()
    for node, key in _fields(data):
        node[key] = decrypt_secret(node[key])
    return PtQbPluginConfig.model_validate(data)


def load_config():
    with session_scope(auto_commit=False) as db:
        raw = read_config_raw(db, CONFIG, strict=True)
    return _decode(raw)


def _credential(item, old, field, importing):
    secret = item.get(field, "")
    previous = old.get(field, "")
    if not isinstance(secret, str):
        raise ValueError
    if is_encrypted(secret):
        if not importing or (field != "rss_url" and secret != previous):
            raise ValueError("密文来源无法确认，请重新填写凭据")
        if not decrypt_secret(secret):
            raise ValueError
    if secret in ("", "***") or secret == previous:
        if previous and field != "rss_url":
            if not item.get("url") or origin(old["url"]) != origin(item["url"]):
                raise bad_request("PT_QB_CROSS_ORIGIN_SECRET_REQUIRED", "更换站点或下载器地址后请重新填写凭据")
        item[field] = previous


def _validate_config(cfg):
    qb = cfg.qb
    for item in [qb, *cfg.sources]:
        if item is not qb and item.protocol == "rss":
            if item.allow_lan or item.api_key or item.url:
                raise ValueError
            if item.rss_url:
                validate_url(item.rss_url, False)
            elif item.enabled:
                raise ValueError
            continue
        if item is not qb and (item.rss_url or not item.url):
            raise ValueError
        if item.url:
            if urlsplit(item.url).query or urlsplit(item.url).fragment:
                raise ValueError
            validate_url(item.url, item is qb or item.allow_lan)
        elif qb.password:
            raise ValueError
    for path in [qb.qb_path_prefix, *(r.save_path for r in cfg.category_routes)]:
        if ".." in PurePosixPath(path.replace("\\", "/")).parts or "\x00" in path:
            raise ValueError
    for path in [qb.local_path_prefix, *(r.organize_target_dir for r in cfg.category_routes)]:
        if path:
            if ".." in PurePosixPath(path.replace("\\", "/")).parts:
                raise ValueError
            validate_local_organize_path(path)
    validate_safe_regex(cfg.filter_policy.include_regex)
    validate_safe_regex(cfg.filter_policy.exclude_regex)


def prepare_config(payload, old, *, importing=False):
    """Merge masked fields by stable source ID, never by array index."""
    try:
        if not isinstance(payload, dict):
            raise ValueError
        data = {**old, **payload}
        for key in ("last_rss_summary", "last_rss_poll_at", "downloaded_episodes"):
            data.pop(key, None)
        for key in ("filter_policy", "seeding_policy", "notify_policy", "brush_reserved", "qb"):
            data[key] = {**old.get(key, {}), **payload.get(key, {})}
        qb = data["qb"]
        qb.pop("has_password", None)
        _credential(qb, old.get("qb", {}), "password", importing or "password" not in payload.get("qb", {}))
        by_id = {s["id"]: s for s in old.get("sources", [])}
        if "sources" in payload:
            data["sources"] = []
            for raw in payload["sources"]:
                item = {**raw}
                previous = by_id.get(item["id"], {})
                for key in ("url_masked", "has_api_key", "has_rss_url"):
                    item.pop(key, None)
                if item.get("protocol", "rss") == "rss":
                    url = item.pop("url", "")
                    if url and url != "***":
                        item["rss_url"] = url
                    _credential(item, previous, "rss_url", importing)
                    if importing and not item["rss_url"]:
                        item["enabled"] = False
                else:
                    _credential(item, previous, "api_key", importing)
                data["sources"].append(item)
        if "subscriptions" in payload:
            data["subscriptions"] = [{k: v for k, v in s.items() if k not in ("downloaded_episodes", "inflight_episodes")}
                                     for s in payload["subscriptions"]]
        cfg = _decode(data)
        _validate_config(cfg)
        encoded = cfg.model_dump()
        for node, key in _fields(encoded):
            previous = old.get("qb", {}) if key == "password" else by_id.get(node["id"], {})
            saved = previous.get(key, "")
            node[key] = saved if is_encrypted(saved) and decrypt_secret(saved) == node[key] else encrypt_secret(node[key])
        return cfg, encoded
    except (TypeError, AttributeError, KeyError, ValueError, OSError):
        raise bad_request("VALIDATION_ERROR", "PT 配置无效，请检查地址、路径、凭据、布尔值和筛选规则") from None


def validate_pt_qb_config_for_import(payload, old):
    try:
        return prepare_config(payload, old, importing=True)[1]
    except ApiError as exc:
        raise ValueError(f"{exc.code} {exc.message}") from None


def draft(payload, *, save=False):
    with _CONFIG_LOCK:
        with session_scope(auto_commit=False) as db:
            old = read_config_raw(db, CONFIG, strict=True) or {}
        cfg, encoded = prepare_config(payload, old)
        if save:
            with session_scope() as db:
                write_config_raw(db, CONFIG, encoded)
    if save:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager
        from app.services.builtin_extensions import sync_pt_qb_schedules

        sync_pt_qb_schedules(task_scheduler_manager)
    return cfg


def masked_config():
    data = load_config().model_dump()
    for node, key in _fields(data):
        node["has_" + key] = bool(node[key])
        if key == "rss_url":
            node["url_masked"] = "***" if node[key] else node["url"]
        node[key] = "***" if node[key] else ""
    state = read_state()
    for sub in data["subscriptions"]:
        sub["inflight_episodes"] = sorted(inflight_episodes(state, sub["id"]))
        sub["downloaded_episodes"] = state["downloaded_episodes"].get(sub["id"], [])
    return dict(data, last_rss_summary=state.get("last_rss_summary"), last_rss_poll_at=state.get("last_rss_poll_at"))


def inflight_episodes(state, sub_id):
    return {
        ep for w in state.get("torrent_watch", {}).values()
        if w.get("status") == "inflight" and w.get("subscription_id") == sub_id
        for ep in w.get("episodes", ())
    }


def read_state():
    with session_scope(auto_commit=False) as db:
        data = read_config_raw(db, STATE, strict=True) or {}
    return {"pushed_history": [], "torrent_watch": {}, "downloaded_episodes": {}, **data}


def _bound(data, *, limit=256 * 1024):
    history, watch = data["pushed_history"], data["torrent_watch"]
    del history[:-300]
    while len(watch) > 500:
        inactive = next((k for k, w in watch.items() if w.get("status") not in ("inflight", "failed")), None)
        if inactive is None:
            break
        del watch[inactive]
    while len(json.dumps(data, ensure_ascii=False).encode()) >= limit:
        if history and len(history) > len(watch) // 2:
            del history[:20]
        elif inactive := [k for k, w in watch.items() if w.get("status") not in ("inflight", "failed")]:
            for key in inactive[:25]:
                del watch[key]
        elif history:
            del history[:20]
        else:
            raise bad_request("VALIDATION_ERROR", "下载跟踪记录已满，请清理后再推送")


def check_push_capacity(state):
    # 留出轮询摘要、缺失计数和完成通知的空间。已下载集号不参与容量淘汰。
    _bound(state, limit=252 * 1024)


@contextmanager
def edit_state():
    with _STATE_LOCK:
        state = read_state()
        yield state
        _bound(state)
        with session_scope() as db:
            write_config_raw(db, STATE, state)
