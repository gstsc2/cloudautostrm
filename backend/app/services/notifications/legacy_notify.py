from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import smtplib
import threading
import time
import urllib.parse
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import requests

_send_lock = threading.Lock()

logger = logging.getLogger(__name__)


DEFAULT_PUSH_CONFIG = {
    "HITOKOTO": False,
    "BARK_PUSH": "",
    "BARK_ARCHIVE": "",
    "BARK_GROUP": "",
    "BARK_SOUND": "",
    "BARK_ICON": "",
    "BARK_LEVEL": "",
    "BARK_URL": "",
    "DD_BOT_SECRET": "",
    "DD_BOT_TOKEN": "",
    "FSKEY": "",
    "GOBOT_URL": "",
    "GOBOT_QQ": "",
    "GOBOT_TOKEN": "",
    "GOTIFY_URL": "",
    "GOTIFY_TOKEN": "",
    "GOTIFY_PRIORITY": 0,
    "IGOT_PUSH_KEY": "",
    "PUSH_KEY": "",
    "DEER_KEY": "",
    "DEER_URL": "",
    "CHAT_URL": "",
    "CHAT_TOKEN": "",
    "PUSH_PLUS_TOKEN": "",
    "PUSH_PLUS_USER": "",
    "PUSH_PLUS_TEMPLATE": "html",
    "PUSH_PLUS_CHANNEL": "wechat",
    "PUSH_PLUS_WEBHOOK": "",
    "PUSH_PLUS_CALLBACKURL": "",
    "PUSH_PLUS_TO": "",
    "WE_PLUS_BOT_TOKEN": "",
    "WE_PLUS_BOT_RECEIVER": "",
    "WE_PLUS_BOT_VERSION": "pro",
    "QMSG_KEY": "",
    "QMSG_TYPE": "",
    "QYWX_ORIGIN": "",
    "QYWX_AM": "",
    "QYWX_KEY": "",
    "TG_BOT_TOKEN": "",
    "TG_USER_ID": "",
    "TG_API_HOST": "",
    "TG_PROXY_AUTH": "",
    "TG_PROXY_HOST": "",
    "TG_PROXY_PORT": "",
    "AIBOTK_KEY": "",
    "AIBOTK_TYPE": "",
    "AIBOTK_NAME": "",
    "SMTP_SERVER": "",
    "SMTP_SSL": "false",
    "SMTP_EMAIL": "",
    "SMTP_PASSWORD": "",
    "SMTP_NAME": "",
    "SMTP_EMAIL_TO": "",
    "SMTP_NAME_TO": "",
    "PUSHME_KEY": "",
    "PUSHME_URL": "",
    "CHRONOCAT_QQ": "",
    "CHRONOCAT_TOKEN": "",
    "CHRONOCAT_URL": "",
    "WEBHOOK_URL": "",
    "WEBHOOK_BODY": "",
    "WEBHOOK_HEADERS": "",
    "WEBHOOK_METHOD": "",
    "WEBHOOK_CONTENT_TYPE": "",
    "NTFY_URL": "",
    "NTFY_TOPIC": "",
    "NTFY_PRIORITY": "3",
    "NTFY_TOKEN": "",
    "NTFY_USERNAME": "",
    "NTFY_PASSWORD": "",
    "NTFY_ACTIONS": "",
    "WXPUSHER_APP_TOKEN": "",
    "WXPUSHER_TOPIC_IDS": "",
    "WXPUSHER_UIDS": "",
    "DODO_BOTTOKEN": "",
    "DODO_BOTID": "",
    "DODO_LANDSOURCEID": "",
    "DODO_SOURCEID": "",
}

push_config = dict(DEFAULT_PUSH_CONFIG)

for k in push_config:
    if os.getenv(k):
        v = os.getenv(k)
        push_config[k] = v


def _result(channel: str, ok: bool, error: str | None = None) -> dict[str, object]:
    return {"channel": channel, "ok": ok, "error": error}


def _check_outbound_url(url: str) -> str | None:
    """v2.38.2 P1-5: 发信期二次出站 SSRF 校验（含 DNS 解析校验）。"""
    try:
        from app.core.net_safety import validate_outbound_url

        validate_outbound_url(str(url or "").strip(), resolve_dns=True)
        return None
    except ValueError as exc:
        return f"出站地址不安全：{exc}"


def _check_host_port(host_raw: str, default_port: int = 80) -> str | None:
    """校验纯主机名或 host:port（供 TG 代理与 SMTP 服务器防 SSRF 复用）。"""
    raw = str(host_raw or "").strip()
    if not raw:
        return "主机名不能为空"
    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        from urllib.parse import urlparse
        from app.core.net_safety import validate_outbound_url

        p = urlparse(candidate)
        host = (p.hostname or "").strip()
        port = p.port or default_port
        if not host:
            return "主机名格式无效"
        validate_outbound_url(f"http://{host}:{int(port)}", resolve_dns=True)
        return None
    except ValueError as exc:
        return f"目标地址不安全：{exc}"


def bark(title: str, content: str) -> dict[str, object]:
    if not push_config.get("BARK_PUSH"):
        return _result("bark", False, "not_configured")

    if push_config.get("BARK_PUSH").startswith("http"):
        url = f"{push_config.get('BARK_PUSH')}"
    else:
        url = f"https://api.day.app/{push_config.get('BARK_PUSH')}"

    bark_params = {
        "BARK_ARCHIVE": "isArchive",
        "BARK_GROUP": "group",
        "BARK_SOUND": "sound",
        "BARK_ICON": "icon",
        "BARK_LEVEL": "level",
        "BARK_URL": "url",
    }
    data = {
        "title": title,
        "body": content,
    }
    for pair in filter(
        lambda pairs: pairs[0].startswith("BARK_")
        and pairs[0] != "BARK_PUSH"
        and pairs[1]
        and bark_params.get(pairs[0]),
        push_config.items(),
    ):
        data[bark_params.get(pair[0])] = pair[1]
    headers = {"Content-Type": "application/json;charset=utf-8"}
    try:
        from app.core.net_safety import validate_outbound_url

        validate_outbound_url(url)
        resp = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False)
        if resp.status_code >= 300:
            return _result("bark", False, f"HTTP {resp.status_code}")
        response = resp.json()
    except ValueError as exc:
        return _result("bark", False, str(exc))
    except Exception as exc:
        return _result("bark", False, f"投递失败({type(exc).__name__})")
    ok = isinstance(response, dict) and response.get("code") == 200
    return _result("bark", ok, None if ok else f"投递返回异常(code={response.get('code') if isinstance(response, dict) else 'invalid'})")


def console(title: str, content: str) -> dict[str, object]:
    if str(push_config.get("CONSOLE")).lower() != "false":
        logger.info("%s\n\n%s", title, content)
        return _result("console", True, None)
    return _result("console", False, "disabled")


def dingding_bot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("DD_BOT_SECRET") or not push_config.get("DD_BOT_TOKEN"):
        return _result("dingding", False, "not_configured")

    timestamp = str(round(time.time() * 1000))
    secret_enc = push_config.get("DD_BOT_SECRET").encode("utf-8")
    string_to_sign = "{}\n{}".format(timestamp, push_config.get("DD_BOT_SECRET"))
    string_to_sign_enc = string_to_sign.encode("utf-8")
    hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    url = f"https://oapi.dingtalk.com/robot/send?access_token={push_config.get('DD_BOT_TOKEN')}&timestamp={timestamp}&sign={sign}"
    headers = {"Content-Type": "application/json;charset=utf-8"}
    data = {"msgtype": "text", "text": {"content": f"{title}\n\n{content}"}}
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15).json()
    except Exception as exc:
        return _result("dingding", False, str(exc))
    ok = response.get("errcode") == 0
    return _result("dingding", ok, None if ok else json.dumps(response, ensure_ascii=False))


def _mask_notify_error(exc: Exception, secret: str = "") -> str:
    from app.core.net_safety import mask_secrets

    text = mask_secrets(str(exc))
    sec = str(secret or "").strip()
    if len(sec) >= 6 and sec in text:
        text = text.replace(sec, "***")
    return text


def _resolve_feishu_bot_url(raw_key: str) -> str:
    raw = str(raw_key or "").strip()
    if raw.lower().startswith(("http://", "https://")):
        return raw
    return f"https://open.feishu.cn/open-apis/bot/v2/hook/{urllib.parse.quote(raw, safe='')}"


def feishu_bot(title: str, content: str) -> dict[str, object]:
    raw_key = str(push_config.get("FSKEY") or "").strip()
    if not raw_key:
        return _result("feishu", False, "not_configured")

    url = _resolve_feishu_bot_url(raw_key)
    err = _check_outbound_url(url)
    if err:
        return _result("feishu", False, err)
    headers = {"Content-Type": "application/json"}
    data = {"msg_type": "text", "content": {"text": f"{title}\n\n{content}"}}
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("feishu", False, _mask_notify_error(exc, raw_key))
    ok = response.get("StatusCode") == 0 or response.get("code") == 0
    return _result("feishu", ok, None if ok else json.dumps(response, ensure_ascii=False))


def go_cqhttp(title: str, content: str) -> dict[str, object]:
    if not push_config.get("GOBOT_URL") or not push_config.get("GOBOT_QQ"):
        return _result("gocqhttp", False, "not_configured")

    url = push_config.get("GOBOT_URL")
    data = {"message": f"{title}\n\n{content}"}
    headers = {"Content-Type": "application/json"}
    if push_config.get("GOBOT_TOKEN"):
        headers["Authorization"] = f"Bearer {push_config.get('GOBOT_TOKEN')}"

    if "/send_private_msg" in url:
        data["user_id"] = push_config.get("GOBOT_QQ")
    elif "/send_group_msg" in url:
        data["group_id"] = push_config.get("GOBOT_QQ")
    else:
        return _result("gocqhttp", False, "invalid_url")

    err = _check_outbound_url(url)
    if err:
        return _result("gocqhttp", False, err)
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("gocqhttp", False, str(exc))
    ok = response.get("status") == "ok"
    return _result("gocqhttp", ok, None if ok else json.dumps(response, ensure_ascii=False))


def gotify(title: str, content: str) -> dict[str, object]:
    if not push_config.get("GOTIFY_URL") or not push_config.get("GOTIFY_TOKEN"):
        return _result("gotify", False, "not_configured")

    url = f"{push_config.get('GOTIFY_URL')}/message?token={push_config.get('GOTIFY_TOKEN')}"
    err = _check_outbound_url(url)
    if err:
        return _result("gotify", False, err)
    headers = {"Content-Type": "application/json"}
    data = {"title": title, "message": content, "priority": push_config.get("GOTIFY_PRIORITY")}
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("gotify", False, str(exc))
    ok = bool(response.get("id"))
    return _result("gotify", ok, None if ok else json.dumps(response, ensure_ascii=False))


def iGot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("IGOT_PUSH_KEY"):
        return _result("igot", False, "not_configured")

    url = "https://push.hellyw.com/" + push_config.get("IGOT_PUSH_KEY")
    headers = {"Content-Type": "application/json"}
    data = {"title": title, "content": content}
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15).json()
    except Exception as exc:
        return _result("igot", False, str(exc))
    ok = response.get("ret") == 0
    return _result("igot", ok, None if ok else json.dumps(response, ensure_ascii=False))


def serverJ(title: str, content: str) -> dict[str, object]:
    if not push_config.get("PUSH_KEY"):
        return _result("serverj", False, "not_configured")

    url = "https://sctapi.ftqq.com/" + push_config.get("PUSH_KEY") + ".send"
    data = {"title": title, "desp": content}
    try:
        response = requests.post(url=url, data=data, timeout=15).json()
    except Exception as exc:
        return _result("serverj", False, str(exc))
    ok = response.get("code") == 0
    return _result("serverj", ok, None if ok else json.dumps(response, ensure_ascii=False))


def pushdeer(title: str, content: str) -> dict[str, object]:
    if not push_config.get("DEER_KEY"):
        return _result("pushdeer", False, "not_configured")

    url = push_config.get("DEER_URL") or "https://api2.pushdeer.com/message/push"
    err = _check_outbound_url(url)
    if err:
        return _result("pushdeer", False, err)
    data = {"pushkey": push_config.get("DEER_KEY"), "text": title, "desp": content, "type": "markdown"}
    try:
        response = requests.post(url=url, data=data, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("pushdeer", False, str(exc))
    ok = response.get("code") == 0
    return _result("pushdeer", ok, None if ok else json.dumps(response, ensure_ascii=False))


def chat(title: str, content: str) -> dict[str, object]:
    if not push_config.get("CHAT_URL") or not push_config.get("CHAT_TOKEN"):
        return _result("synology_chat", False, "not_configured")

    url = push_config.get("CHAT_URL")
    err = _check_outbound_url(url)
    if err:
        return _result("synology_chat", False, err)
    headers = {"Content-Type": "application/json"}
    data = {"token": push_config.get("CHAT_TOKEN"), "text": f"{title}\n{content}"}
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("synology_chat", False, str(exc))
    ok = bool(response.get("success"))
    return _result("synology_chat", ok, None if ok else json.dumps(response, ensure_ascii=False))


def pushplus_bot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("PUSH_PLUS_TOKEN"):
        return _result("pushplus", False, "not_configured")

    url = "http://www.pushplus.plus/send"
    data = {
        "token": push_config.get("PUSH_PLUS_TOKEN"),
        "title": title,
        "content": content,
        "template": push_config.get("PUSH_PLUS_TEMPLATE"),
        "channel": push_config.get("PUSH_PLUS_CHANNEL"),
        "webhook": push_config.get("PUSH_PLUS_WEBHOOK"),
        "callbackUrl": push_config.get("PUSH_PLUS_CALLBACKURL"),
        "to": push_config.get("PUSH_PLUS_TO"),
    }
    if push_config.get("PUSH_PLUS_USER"):
        data["topic"] = push_config.get("PUSH_PLUS_USER")
    try:
        response = requests.post(url=url, data=json.dumps(data), headers={"Content-Type": "application/json"}, timeout=15).json()
    except Exception as exc:
        return _result("pushplus", False, str(exc))
    ok = response.get("code") == 200
    return _result("pushplus", ok, None if ok else json.dumps(response, ensure_ascii=False))


def weplus_bot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("WE_PLUS_BOT_TOKEN"):
        return _result("weplus", False, "not_configured")

    url = "https://www.wechatplus.com.cn/api/message/send"
    data = {
        "token": push_config.get("WE_PLUS_BOT_TOKEN"),
        "receiver": push_config.get("WE_PLUS_BOT_RECEIVER"),
        "msg": f"{title}\n\n{content}",
    }
    try:
        response = requests.post(url=url, data=data, timeout=15).json()
    except Exception as exc:
        return _result("weplus", False, str(exc))
    ok = response.get("code") == 0
    return _result("weplus", ok, None if ok else json.dumps(response, ensure_ascii=False))


def qmsg_bot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("QMSG_KEY") or not push_config.get("QMSG_TYPE"):
        return _result("qmsg", False, "not_configured")

    url = f"https://qmsg.zendee.cn/{push_config.get('QMSG_TYPE')}/{push_config.get('QMSG_KEY')}"
    data = {"msg": f"{title}\n\n{content}"}
    try:
        response = requests.post(url=url, data=data, timeout=15).json()
    except Exception as exc:
        return _result("qmsg", False, str(exc))
    ok = response.get("code") == 0
    return _result("qmsg", ok, None if ok else json.dumps(response, ensure_ascii=False))


def wecom_app(title: str, content: str) -> dict[str, object]:
    if not push_config.get("QYWX_AM"):
        return _result("wecom_app", False, "not_configured")

    origin = str(push_config.get("QYWX_ORIGIN") or "https://qyapi.weixin.qq.com").rstrip("/")
    err = _check_outbound_url(origin)
    if err:
        return _result("wecom_app", False, err)
    parts = [(item or "").strip() for item in str(push_config.get("QYWX_AM") or "").split(",")]
    if len(parts) != 4 or not all(parts):
        return _result("wecom_app", False, "invalid_QYWX_AM")
    corpid, corpsecret, agentid, touser = parts
    token_url = f"{origin}/cgi-bin/gettoken?corpid={corpid}&corpsecret={corpsecret}"
    try:
        token_resp = requests.get(token_url, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("wecom_app", False, str(exc))
    access_token = token_resp.get("access_token")
    if not access_token:
        return _result("wecom_app", False, json.dumps(token_resp, ensure_ascii=False))

    send_url = f"{origin}/cgi-bin/message/send?access_token={access_token}"
    data = {
        "touser": touser,
        "msgtype": "text",
        "agentid": agentid,
        "text": {"content": f"{title}\n\n{content}"},
        "safe": 0,
    }
    try:
        response = requests.post(send_url, data=json.dumps(data), timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("wecom_app", False, str(exc))
    ok = response.get("errcode") == 0
    return _result("wecom_app", ok, None if ok else json.dumps(response, ensure_ascii=False))


def _resolve_wecom_bot_url(raw_key: str, origin: str = "") -> str:
    raw = str(raw_key or "").strip()
    if raw.lower().startswith(("http://", "https://")):
        return raw
    base_origin = str(origin or "https://qyapi.weixin.qq.com").strip().rstrip("/") or "https://qyapi.weixin.qq.com"
    return f"{base_origin}/cgi-bin/webhook/send?key={urllib.parse.quote(raw, safe='')}"


def wecom_bot(title: str, content: str) -> dict[str, object]:
    raw_key = str(push_config.get("QYWX_KEY") or "").strip()
    if not raw_key:
        return _result("wecom_bot", False, "not_configured")

    url = _resolve_wecom_bot_url(raw_key, str(push_config.get("QYWX_ORIGIN") or ""))
    err = _check_outbound_url(url)
    if err:
        return _result("wecom_bot", False, err)
    headers = {"Content-Type": "application/json"}
    data = {"msgtype": "text", "text": {"content": f"{title}\n\n{content}"}}
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("wecom_bot", False, _mask_notify_error(exc, raw_key))
    ok = response.get("errcode") == 0
    return _result("wecom_bot", ok, None if ok else json.dumps(response, ensure_ascii=False))


def telegram_bot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("TG_BOT_TOKEN") or not push_config.get("TG_USER_ID"):
        return _result("telegram", False, "not_configured")

    tg_api_host = push_config.get("TG_API_HOST") or "https://api.telegram.org"
    err = _check_outbound_url(tg_api_host)
    if err:
        return _result("telegram", False, err)
    token = push_config.get("TG_BOT_TOKEN")
    chat_id = push_config.get("TG_USER_ID")

    from app.core.outbound import build_telegram_proxy_url

    global_proxy_url = build_telegram_proxy_url(None, target_url=str(tg_api_host))
    proxies = {"http": global_proxy_url, "https": global_proxy_url} if global_proxy_url else None

    url = f"{tg_api_host}/bot{token}/sendMessage"
    data: dict[str, object] = {"chat_id": chat_id, "text": f"{title}\n\n{content}"}
    raw_markup = push_config.get("TG_REPLY_MARKUP")
    if isinstance(raw_markup, dict) and raw_markup:
        data["reply_markup"] = json.dumps(raw_markup, ensure_ascii=False)
    try:
        response = requests.post(url=url, data=data, proxies=proxies, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        from app.core.net_safety import mask_secrets

        return _result("telegram", False, mask_secrets(str(exc)))
    ok = bool(response.get("ok"))
    return _result("telegram", ok, None if ok else json.dumps(response, ensure_ascii=False))


def aibotk(title: str, content: str) -> dict[str, object]:
    if not push_config.get("AIBOTK_KEY") or not push_config.get("AIBOTK_TYPE") or not push_config.get("AIBOTK_NAME"):
        return _result("aibotk", False, "not_configured")

    url = "http://wechat.aibotk.com/openapi/v1/sendMsg"
    headers = {"Content-Type": "application/json"}
    data = {
        "apiKey": push_config.get("AIBOTK_KEY"),
        "type": push_config.get("AIBOTK_TYPE"),
        "name": push_config.get("AIBOTK_NAME"),
        "msg": f"{title}\n\n{content}",
    }
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15).json()
    except Exception as exc:
        return _result("aibotk", False, str(exc))
    ok = response.get("code") == 0
    return _result("aibotk", ok, None if ok else json.dumps(response, ensure_ascii=False))


def smtp(title: str, content: str) -> dict[str, object]:
    if (
        not push_config.get("SMTP_SERVER")
        or not push_config.get("SMTP_SSL")
        or not push_config.get("SMTP_EMAIL")
        or not push_config.get("SMTP_PASSWORD")
        or not push_config.get("SMTP_NAME")
    ):
        return _result("smtp", False, "not_configured")

    smtp_server = push_config.get("SMTP_SERVER")
    smtp_ssl = str(push_config.get("SMTP_SSL")).lower() == "true"
    serr = _check_host_port(str(smtp_server or ""), default_port=(465 if smtp_ssl else 25))
    if serr:
        return _result("smtp", False, serr)
    smtp_email = push_config.get("SMTP_EMAIL")
    smtp_password = push_config.get("SMTP_PASSWORD")
    smtp_name = push_config.get("SMTP_NAME")
    smtp_email_to = push_config.get("SMTP_EMAIL_TO") or smtp_email
    smtp_name_to = push_config.get("SMTP_NAME_TO") or smtp_name

    msg = MIMEText(content, "plain", "utf-8")
    msg["From"] = formataddr((Header(smtp_name, "utf-8").encode(), smtp_email))
    msg["To"] = formataddr((Header(smtp_name_to, "utf-8").encode(), smtp_email_to))
    msg["Subject"] = Header(title, "utf-8").encode()

    try:
        if smtp_ssl:
            server = smtplib.SMTP_SSL(smtp_server, timeout=15)
        else:
            server = smtplib.SMTP(smtp_server, timeout=15)
        server.login(smtp_email, smtp_password)
        server.sendmail(smtp_email, smtp_email_to.split(","), msg.as_string())
        server.quit()
        return _result("smtp", True, None)
    except Exception as e:
        return _result("smtp", False, str(e))


def pushme(title: str, content: str) -> dict[str, object]:
    if not push_config.get("PUSHME_KEY"):
        return _result("pushme", False, "not_configured")

    url = push_config.get("PUSHME_URL") or "https://push.i-i.me"
    err = _check_outbound_url(url)
    if err:
        return _result("pushme", False, err)
    data = {
        "push_key": push_config.get("PUSHME_KEY"),
        "title": title,
        "content": content,
        "date": push_config.get("date"),
        "type": push_config.get("type"),
    }
    try:
        response = requests.get(url=url, params=data, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("pushme", False, str(exc))
    ok = response.get("code") == 0
    return _result("pushme", ok, None if ok else json.dumps(response, ensure_ascii=False))


def chronocat(title: str, content: str) -> dict[str, object]:
    if not push_config.get("CHRONOCAT_URL") or not push_config.get("CHRONOCAT_QQ") or not push_config.get("CHRONOCAT_TOKEN"):
        return _result("chronocat", False, "not_configured")

    url = push_config.get("CHRONOCAT_URL")
    err = _check_outbound_url(url)
    if err:
        return _result("chronocat", False, err)
    headers = {"Content-Type": "application/json"}
    data = {
        "token": push_config.get("CHRONOCAT_TOKEN"),
        "qq": push_config.get("CHRONOCAT_QQ"),
        "text": f"{title}\n\n{content}",
    }
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15, allow_redirects=False).json()
    except Exception as exc:
        return _result("chronocat", False, str(exc))
    ok = response.get("code") == 0
    return _result("chronocat", ok, None if ok else json.dumps(response, ensure_ascii=False))


def dodo_bot(title: str, content: str) -> dict[str, object]:
    if (
        not push_config.get("DODO_BOTTOKEN")
        or not push_config.get("DODO_BOTID")
        or not push_config.get("DODO_LANDSOURCEID")
        or not push_config.get("DODO_SOURCEID")
    ):
        return _result("dodo", False, "not_configured")

    url = "https://botopen.imdodo.com/api/v2/chat/sendMessage"
    headers = {"Content-Type": "application/json;charset=utf-8"}
    data = {
        "botId": push_config.get("DODO_BOTID"),
        "dodoSourceId": push_config.get("DODO_SOURCEID"),
        "landSourceId": push_config.get("DODO_LANDSOURCEID"),
        "messageType": 1,
        "messageBody": {"content": f"{title}\n\n{content}"},
    }
    try:
        response = requests.post(url=url, data=json.dumps(data), headers=headers, timeout=15).json()
    except Exception as exc:
        return _result("dodo", False, str(exc))
    ok = response.get("status") == 0
    return _result("dodo", ok, None if ok else json.dumps(response, ensure_ascii=False))


def custom_notify(title: str, content: str) -> dict[str, object]:
    if not push_config.get("WEBHOOK_URL") or not push_config.get("WEBHOOK_METHOD"):
        return _result("webhook", False, "not_configured")

    WEBHOOK_URL = push_config.get("WEBHOOK_URL")
    WEBHOOK_BODY = push_config.get("WEBHOOK_BODY") or ""
    WEBHOOK_HEADERS = push_config.get("WEBHOOK_HEADERS") or ""
    WEBHOOK_METHOD = push_config.get("WEBHOOK_METHOD")
    WEBHOOK_CONTENT_TYPE = push_config.get("WEBHOOK_CONTENT_TYPE") or "application/json"

    if ("$title" not in WEBHOOK_URL) and ("$title" not in WEBHOOK_BODY):
        return _result("webhook", False, "missing_$title")

    headers = {"Content-Type": WEBHOOK_CONTENT_TYPE}
    if WEBHOOK_HEADERS:
        try:
            headers.update(json.loads(WEBHOOK_HEADERS))
        except Exception as exc:
            return _result("webhook", False, f"invalid_headers_json: {exc}")

    body = WEBHOOK_BODY.replace("$title", title).replace("$content", content)
    formatted_url = WEBHOOK_URL.replace("$title", urllib.parse.quote_plus(title)).replace(
        "$content", urllib.parse.quote_plus(content)
    )
    try:
        from app.core.net_safety import mask_secrets, validate_outbound_url

        validate_outbound_url(formatted_url, resolve_dns=True)
        response = requests.request(
            method=WEBHOOK_METHOD,
            url=formatted_url,
            headers=headers,
            timeout=15,
            data=body,
            allow_redirects=False,
        )
    except Exception as exc:
        from app.core.net_safety import mask_secrets

        return _result("webhook", False, mask_secrets(str(exc)))
    ok = response.status_code == 200
    return _result("webhook", ok, None if ok else mask_secrets(f"{response.status_code} {response.text[:300]}"))


def ntfy(title: str, content: str) -> dict[str, object]:
    if not push_config.get("NTFY_TOPIC"):
        return _result("ntfy", False, "not_configured")

    base_url = push_config.get("NTFY_URL") or "https://ntfy.sh"
    topic = push_config.get("NTFY_TOPIC")
    url = f"{base_url}/{topic}"
    headers = {
        "Title": Header(title, "utf-8").encode(),
        "Priority": str(push_config.get("NTFY_PRIORITY") or "3"),
    }
    if push_config.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {push_config.get('NTFY_TOKEN')}"
    if push_config.get("NTFY_USERNAME") and push_config.get("NTFY_PASSWORD"):
        auth = (push_config.get("NTFY_USERNAME"), push_config.get("NTFY_PASSWORD"))
    else:
        auth = None
    if push_config.get("NTFY_ACTIONS"):
        headers["Actions"] = push_config.get("NTFY_ACTIONS")

    try:
        from app.core.net_safety import mask_secrets, validate_outbound_url

        validate_outbound_url(url, resolve_dns=True)
        response = requests.post(
            url=url,
            data=content.encode("utf-8"),
            headers=headers,
            auth=auth,
            timeout=15,
            allow_redirects=False,
        )
    except Exception as exc:
        from app.core.net_safety import mask_secrets

        return _result("ntfy", False, mask_secrets(str(exc)))
    ok = response.status_code == 200
    return _result("ntfy", ok, None if ok else mask_secrets(f"{response.status_code} {response.text[:300]}"))


def wxpusher_bot(title: str, content: str) -> dict[str, object]:
    if not push_config.get("WXPUSHER_APP_TOKEN"):
        return _result("wxpusher", False, "not_configured")

    url = "https://wxpusher.zjiecode.com/api/send/message"
    payload = {
        "appToken": push_config.get("WXPUSHER_APP_TOKEN"),
        "content": f"{title}\n\n{content}",
        "contentType": 1,
    }
    topic_ids = str(push_config.get("WXPUSHER_TOPIC_IDS") or "").strip()
    uids = str(push_config.get("WXPUSHER_UIDS") or "").strip()
    if topic_ids:
        payload["topicIds"] = [int(x) for x in topic_ids.split(";") if str(x).strip().isdigit()]
    if uids:
        payload["uids"] = [x for x in uids.split(";") if str(x).strip()]

    try:
        response = requests.post(url=url, json=payload, timeout=15).json()
    except Exception as exc:
        return _result("wxpusher", False, str(exc))
    ok = response.get("code") == 1000
    return _result("wxpusher", ok, None if ok else json.dumps(response, ensure_ascii=False))


def one() -> str:
    url = "https://v1.hitokoto.cn/"
    res = requests.get(url, timeout=15).json()
    return res["hitokoto"] + "    ----" + res["from"]


def add_notify_function(cfg: dict[str, object] | None = None):
    src = push_config if cfg is None else cfg
    notify_function = []
    if src.get("BARK_PUSH"):
        notify_function.append(bark)
    if src.get("DD_BOT_TOKEN") and src.get("DD_BOT_SECRET"):
        notify_function.append(dingding_bot)
    if src.get("FSKEY"):
        notify_function.append(feishu_bot)
    if src.get("GOBOT_URL") and src.get("GOBOT_QQ"):
        notify_function.append(go_cqhttp)
    if src.get("GOTIFY_URL") and src.get("GOTIFY_TOKEN"):
        notify_function.append(gotify)
    if src.get("IGOT_PUSH_KEY"):
        notify_function.append(iGot)
    if src.get("PUSH_KEY"):
        notify_function.append(serverJ)
    if src.get("DEER_KEY"):
        notify_function.append(pushdeer)
    if src.get("CHAT_URL") and src.get("CHAT_TOKEN"):
        notify_function.append(chat)
    if src.get("PUSH_PLUS_TOKEN"):
        notify_function.append(pushplus_bot)
    if src.get("WE_PLUS_BOT_TOKEN"):
        notify_function.append(weplus_bot)
    if src.get("QMSG_KEY") and src.get("QMSG_TYPE"):
        notify_function.append(qmsg_bot)
    if src.get("QYWX_AM"):
        notify_function.append(wecom_app)
    if src.get("QYWX_KEY"):
        notify_function.append(wecom_bot)
    if src.get("TG_BOT_TOKEN") and src.get("TG_USER_ID"):
        notify_function.append(telegram_bot)
    if src.get("AIBOTK_KEY") and src.get("AIBOTK_TYPE") and src.get("AIBOTK_NAME"):
        notify_function.append(aibotk)
    if (
        src.get("SMTP_SERVER")
        and src.get("SMTP_SSL")
        and src.get("SMTP_EMAIL")
        and src.get("SMTP_PASSWORD")
        and src.get("SMTP_NAME")
    ):
        notify_function.append(smtp)
    if src.get("PUSHME_KEY"):
        notify_function.append(pushme)
    if src.get("CHRONOCAT_URL") and src.get("CHRONOCAT_QQ") and src.get("CHRONOCAT_TOKEN"):
        notify_function.append(chronocat)
    if (
        src.get("DODO_BOTTOKEN")
        and src.get("DODO_BOTID")
        and src.get("DODO_LANDSOURCEID")
        and src.get("DODO_SOURCEID")
    ):
        notify_function.append(dodo_bot)
    if src.get("WEBHOOK_URL") and src.get("WEBHOOK_METHOD"):
        notify_function.append(custom_notify)
    if src.get("NTFY_TOPIC"):
        notify_function.append(ntfy)
    if src.get("WXPUSHER_APP_TOKEN") and (src.get("WXPUSHER_TOPIC_IDS") or src.get("WXPUSHER_UIDS")):
        notify_function.append(wxpusher_bot)
    return notify_function


def _get_channel_enabled_map(cfg: dict[str, object] | None = None) -> dict[str, bool]:
    src = push_config if cfg is None else cfg
    raw = src.get("__channel_enabled")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, bool] = {}
    for key, value in raw.items():
        if isinstance(key, str):
            result[key] = bool(value)
    return result


# R2-104: 统一 /api/notifications/channels 配置 code 与发送函数内部 channel_id 两套词表
CHANNEL_CODE_TO_ID: dict[str, str] = {
    "BARK": "bark",
    "TG_BOT": "telegram",
    "TELEGRAM": "telegram",
    "DD_BOT": "dingding",
    "DINGDING": "dingding",
    "FS": "feishu",
    "FEISHU": "feishu",
    "QYWX_KEY": "wecom_bot",
    "WECOM_BOT": "wecom_bot",
    "QYWX_AM": "wecom_app",
    "WECOM_APP": "wecom_app",
    "PUSH_PLUS": "pushplus",
    "PUSHPLUS": "pushplus",
    "PUSH_KEY": "serverj",
    "SERVERJ": "serverj",
    "GOTIFY": "gotify",
    "DEER": "pushdeer",
    "PUSHDEER": "pushdeer",
    "SMTP": "smtp",
    "WEBHOOK": "webhook",
    "CUSTOM_NOTIFY": "webhook",
    "SYNOLOGY_CHAT": "synology_chat",
    "CHAT": "synology_chat",
    "GOCQHTTP": "gocqhttp",
    "IGOT": "igot",
    "WEPLUS": "weplus",
    "QMSG": "qmsg",
    "AIBOTK": "aibotk",
    "PUSHME": "pushme",
    "CHRONOCAT": "chronocat",
    "DODO": "dodo",
    "NTFY": "ntfy",
    "WXPUSHER": "wxpusher",
}


def normalize_channel_id(raw: str | None) -> str:
    """将配置大写 code 或函数名/别名统一规整为内部 channel_id（大小写不敏感）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    upper = text.upper()
    if upper in CHANNEL_CODE_TO_ID:
        return CHANNEL_CODE_TO_ID[upper]
    return _func_channel_id(text.lower())


PLAYBACK_RISK_TEMPLATES = {
    "playback_risk_freeze": {
        "enabled": True, "label": "网盘账号风控冻结", "title": "播放账号已隔离 · {account_name}",
        "body": "{drive_type} 网盘 · {account_name} 已冻结 {freeze_seconds} 秒\n触发原因：{reason}\n{action_advice}",
    },
    "playback_115_ip_conflict": {
        "enabled": True, "label": "115 跨出口拦截", "title": "115 播放出口冲突 · {account_name}",
        "body": "{reason}\n{action_advice}",
    },
    "playback_123_50006_surge": {
        "enabled": True, "label": "123 网盘临时副本异常", "title": "123 网盘播放受限 · {account_name}",
        "body": "{reason}\n{action_advice}",
    },
    "playback_failure_spike": {
        "enabled": True, "label": "起播失败率告警与恢复", "title": "{drive_type} 起播{status} · 失败率 {failure_rate_pct}%",
        "body": "{sample_total} 次起播，成功 {count} 次，失败 {failed_count} 次\n{reason}\n{action_advice}",
    },
}

NOTIFY_EVENT_CATEGORIES = {
    "subscription": "订阅追剧",
    "transfer": "资源转存",
    "organize": "整理入库",
    "strm_sync": "同步与 STRM",
    "health": "媒体库巡检",
    "risk_alert": "播放风控告警",
    "system": "系统与插件",
}
_EVENT_CATEGORY_BY_KEY = {
    key: category
    for category, keys in {
        "subscription": ("sub_added", "sub_completed", "daily_subscription_digest"),
        "transfer": ("drama_saved", "task_done", "task_partial"),
        "organize": ("organize_done", "organize_failed", "organize_needs_confirm"),
        "strm_sync": ("reconcile_partial", "strm_broken"),
        "health": ("library_health_weekly",),
        "risk_alert": ("account_offline", "edge_node_offline", "edge_webhook_failed", *PLAYBACK_RISK_TEMPLATES),
        "system": ("backup_failed",),
    }.items()
    for key in keys
}


def resolve_event_category(event_key: str | None, ctx: dict[str, object] | None = None) -> str:
    override = (ctx or {}).get("event_category")
    if isinstance(override, str) and override in NOTIFY_EVENT_CATEGORIES:
        return override
    return _EVENT_CATEGORY_BY_KEY.get(str(event_key or "").strip(), "system")


def channel_accepts_category(config: dict[str, object], channel_id: str, category: str) -> bool:
    routes = config.get("__channel_event_routes")
    if not isinstance(routes, dict):
        return True
    allowed = routes.get(normalize_channel_id(channel_id))
    return allowed is None or (isinstance(allowed, list) and category in allowed)


def list_configured_channel_ids(config: dict[str, object] | None) -> list[str]:
    """无锁返回给定配置下已填写凭据的内部 channel_id 列表（避免阻塞首页 /overview 等读路径）。"""
    merged = dict(DEFAULT_PUSH_CONFIG)
    merged.update(config or {})
    out: list[str] = []
    for mode in add_notify_function(merged):
        cid = _func_channel_id(mode.__name__)
        if cid not in out:
            out.append(cid)
    return out


def list_enabled_channel_ids(config: dict[str, object] | None) -> list[str]:
    """无锁返回给定配置下实际可派发的内部 channel_id 列表（已结合 __channel_enabled 过滤）。"""
    merged = dict(DEFAULT_PUSH_CONFIG)
    merged.update(config or {})
    raw_map = _get_channel_enabled_map(merged)
    norm_enabled_map = {normalize_channel_id(k): bool(v) for k, v in raw_map.items() if normalize_channel_id(k)}
    out: list[str] = []
    for mode in add_notify_function(merged):
        cid = _func_channel_id(mode.__name__)
        if cid in norm_enabled_map and not norm_enabled_map[cid]:
            continue
        if cid not in out:
            out.append(cid)
    return out


def _func_channel_id(name: str) -> str:
    return {
        "bark": "bark",
        "dingding_bot": "dingding",
        "feishu_bot": "feishu",
        "go_cqhttp": "gocqhttp",
        "gotify": "gotify",
        "iGot": "igot",
        "serverJ": "serverj",
        "pushdeer": "pushdeer",
        "chat": "synology_chat",
        "pushplus_bot": "pushplus",
        "weplus_bot": "weplus",
        "qmsg_bot": "qmsg",
        "wecom_app": "wecom_app",
        "wecom_bot": "wecom_bot",
        "telegram_bot": "telegram",
        "aibotk": "aibotk",
        "smtp": "smtp",
        "pushme": "pushme",
        "chronocat": "chronocat",
        "dodo_bot": "dodo",
        "custom_notify": "webhook",
        "ntfy": "ntfy",
        "wxpusher_bot": "wxpusher",
    }.get(name, name)


def send(title: str, content: str, ignore_default_config: bool = False, channels: list[str] | None = None, **kwargs) -> list[dict[str, object]]:
    with _send_lock:
        global push_config
        snapshot = dict(push_config)
        try:
            if kwargs:
                if ignore_default_config:
                    push_config = kwargs
                else:
                    push_config.update(kwargs)

            if not content:
                return []

            skipTitle = os.getenv("SKIP_PUSH_TITLE")
            if skipTitle:
                if title in re.split("\n", skipTitle):
                    return []

            hitokoto = push_config.get("HITOKOTO")
            if hitokoto and str(hitokoto).lower() != "false":
                content += "\n\n" + one()

            raw_enabled_map = _get_channel_enabled_map()
            enabled_map = {
                normalize_channel_id(k): bool(v)
                for k, v in raw_enabled_map.items()
                if normalize_channel_id(k)
            }
            filter_set = {normalize_channel_id(ch) for ch in (channels or []) if normalize_channel_id(ch)}
            funcs = []
            for mode in add_notify_function():
                channel_id = _func_channel_id(mode.__name__)
                if filter_set and channel_id not in filter_set:
                    continue
                if channel_id in enabled_map and not enabled_map[channel_id]:
                    continue
                funcs.append((channel_id, mode))

            results: list[dict[str, object]] = []

            def _runner(channel_id: str, func):
                try:
                    res = func(title, content)
                    if isinstance(res, dict):
                        if "channel" not in res:
                            res["channel"] = channel_id
                        results.append(res)
                    else:
                        results.append(_result(channel_id, True, None))
                except Exception as exc:
                    results.append(_result(channel_id, False, str(exc)))

            for channel_id, mode in funcs:
                _runner(channel_id, mode)
            return results
        finally:
            push_config = snapshot
