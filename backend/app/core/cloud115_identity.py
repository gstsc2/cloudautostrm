"""Physical account identity from local credentials only."""
import re


def extract_115_uid(cookie="", config=None):
    cfg = config or {}
    for raw in (cookie, cfg.get("cookie"), cfg.get("cookies")):
        if isinstance(raw, dict):
            raw = "UID=" + str(raw.get("UID") or raw.get("uid") or "")
        match = re.search(r"(?:^|;)\s*UID\s*=\s*([0-9]{1,32})(?:_[^;]*)?(?:\s*;|\s*$)", str(raw or ""), re.I)
        if match and int(match[1]):
            return str(int(match[1]))
    for source in (cfg, cfg.get("oauth"), cfg.get("oauth2"), cfg.get("open")):
        if not isinstance(source, dict):
            continue
        for field in ("open_uid", "open_user_id", "uid", "user_id"):
            value = str(source.get(field) or "").strip().removeprefix("115:").split("_", 1)[0]
            if re.fullmatch("[0-9]{1,32}", value) and int(value):
                return str(int(value))
    for field in ("identity_key", "account_identity_key"):
        match = re.fullmatch(r"(?:115:)?([0-9]{1,32})", str(cfg.get(field) or "").strip())
        if match and int(match[1]):
            return str(int(match[1]))
    return ""


def physical_115_fields(cookie, config):
    uid = extract_115_uid(cookie, config)
    return {"uid": uid, "identity_key": f"115:{uid}" if uid else "115:unknown"}
