import hashlib
import re
import shutil
import time
from pathlib import Path

from app.core.errors import bad_request
from .security import pt_qb_safe_request, upstream

_session = None


def clear_session():
    global _session
    _session = None


def checked_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", value):
        raise bad_request("VALIDATION_ERROR", "无效的种子哈希")
    return value.lower()


def tags(task):
    return {part.strip() for part in task.get("tags", "").split(",")}


class QbClient:
    def __init__(self, qb):
        if not qb.url:
            raise bad_request("VALIDATION_ERROR", "请先配置 qB 地址")
        self.qb = qb
        self.base = qb.url.rstrip("/") + "/api/v2/"
        self.key = hashlib.sha256(qb.model_dump_json().encode()).digest()
        self.categories = set()

    def _send(self, path, sid="", **kwargs):
        headers = {"Referer": self.qb.url.rstrip("/") + "/"}
        if sid:
            headers["Cookie"] = "SID=" + sid
        return pt_qb_safe_request(self.base + path, anchor=self.qb.url, allow_lan=True, qb=True,
                                  method="POST" if "data" in kwargs else "GET", headers=headers,
                                  verify=self.qb.verify_ssl, **kwargs)

    def _login(self):
        global _session
        cached = _session
        if cached and cached[0] == self.key and cached[1] > time.monotonic():
            return cached[2]
        response = self._send("auth/login", data={"username": self.qb.username, "password": self.qb.password})
        if response.status_code != 200 or response.content.strip() != b"Ok.":
            raise upstream()
        sid = response.cookies.get("SID", "")
        _session = (self.key, time.monotonic() + 900, sid)
        return sid

    def request(self, path, *, allowed=(), **kwargs):
        response = self._send(path, self._login(), **kwargs)
        if response.status_code in (401, 403):
            clear_session()
            response = self._send(path, self._login(), **kwargs)
        if response.status_code not in (200, *allowed) or response.content.strip() == b"Fails.":
            raise upstream()
        return response

    def version(self):
        version = self.request("app/webapiVersion").text.strip()
        if not re.fullmatch(r"\d{1,4}\.\d{1,4}(?:\.\d{1,4})*", version):
            raise upstream()
        return version

    def server_state(self):
        try:
            data = self.request("sync/maindata", params={"rid": 0}, max_bytes=16 * 2**20).json()["server_state"]
            free = int(data["free_space_on_disk"])
            if free < 0:
                raise upstream()
            local = self.qb.local_path_prefix
            if local and Path(local).is_dir():
                free = min(free, shutil.disk_usage(local).free)
            return dict(free_space_on_disk=free, dl_info_speed=int(data.get("dl_info_speed", 0)),
                        up_info_speed=int(data.get("up_info_speed", 0)))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise upstream() from None

    def torrents(self, *, managed=False, infohash=None):
        params = {"tag": self.qb.managed_tag} if managed else {}
        if infohash:
            params["hashes"] = checked_hash(infohash)
        try:
            items = self.request("torrents/info", params=params, max_bytes=16 * 2**20).json()
            if not isinstance(items, list):
                raise upstream()
            for item in items:
                item["hash"] = checked_hash(item["hash"])
                if not isinstance(item["name"], str) or not isinstance(item.get("tags", ""), str):
                    raise upstream()
            return [t for t in items if (not managed or self.qb.managed_tag in tags(t))
                    and (not infohash or t["hash"] == infohash.lower())]
        except (ValueError, KeyError, TypeError):
            raise upstream() from None

    def task(self, infohash):
        found = self.torrents(infohash=infohash)
        if not found:
            raise bad_request("VALIDATION_ERROR", "下载器中未找到该任务")
        return found[0]

    def add(self, content, route, candidate):
        category = route.qb_category
        if category and category not in self.categories:
            self.request("torrents/createCategory", data={"category": category, "savePath": route.save_path},
                         allowed=(409,))
            self.categories.add(category)
        labels = [self.qb.managed_tag]
        if candidate.is_hr:
            labels.append("cas_hr")
        if candidate.promo in ("free", "2xfree"):
            labels.append("cas_free")
        data = dict(category=category, tags=",".join(labels), dlLimit=route.dl_limit_kbps * 1024,
                    upLimit=route.up_limit_kbps * 1024)
        if route.save_path:
            data["savepath"] = route.save_path
        if isinstance(content, bytes):
            files = {"torrents": ("download.torrent", content, "application/x-bittorrent")}
        else:
            files = {"urls": (None, content)}
        added = self.request("torrents/add", data=data, files=files)
        if added.content.strip() not in (b"Ok.", b""):
            raise upstream()

    def action(self, infohash, action, *, delete_files=False):
        data = {"hashes": checked_hash(infohash)}
        if action == "delete":
            self.request("torrents/delete", data=dict(data, deleteFiles=str(delete_files).lower()))
            return
        alternate = {"pause": "stop", "resume": "start"}[action]
        if tuple(map(int, self.version().split(".")[:2])) >= (2, 11):
            action, alternate = alternate, action
        if self.request("torrents/" + action, data=data, allowed=(404,)).status_code == 404:
            self.request("torrents/" + alternate, data=data)
