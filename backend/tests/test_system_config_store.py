"""P5 (Batch D2): TypedConfigStore 单元测试。"""

from __future__ import annotations

import json
import pytest
from pydantic import BaseModel
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.crypto import ENC_PREFIX
from app.db.base import Base
import app.models  # noqa: F401
from app.models.system_config import SystemConfig
from app.services.system_config_store import ConfigCorruptedError, TypedConfigStore, read_config_raw, write_config_raw


class _SampleConfig(BaseModel):
    enabled: bool = True
    endpoint: str = "https://example.invalid/v1"
    api_key: str = ""
    retries: int = 3


@pytest.fixture()
def db_sess():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with Session() as sess:
        yield sess


def test_typed_config_store_defaults_save_encrypt_and_mask(db_sess):
    store = TypedConfigStore("sample_p5_cfg", _SampleConfig, secret_fields=("api_key",))
    # 1. 默认值
    default_cfg = store.load(db_sess)
    assert default_cfg.enabled is True
    assert default_cfg.api_key == ""
    assert store.load_masked(db_sess)["has_api_key"] is False

    # 2. 保存并核验密文前缀 enc:v1:
    saved = store.save(db_sess, {"enabled": False, "endpoint": "https://api.test/v1", "api_key": "sk-secret-999", "retries": 5})
    assert saved.api_key == "sk-secret-999"

    row = db_sess.execute(select(SystemConfig).where(SystemConfig.config_key == "sample_p5_cfg")).scalars().first()
    assert row is not None
    raw_obj = json.loads(str(row.config_json))
    assert str(raw_obj["api_key"]).startswith(ENC_PREFIX)
    assert "sk-secret-999" not in str(row.config_json)

    # 3. 回读解密与掩码输出
    loaded = store.load(db_sess)
    assert loaded.enabled is False
    assert loaded.retries == 5
    assert loaded.api_key == "sk-secret-999"

    masked = store.load_masked(db_sess)
    assert masked["api_key"] == "***"
    assert masked["has_api_key"] is True


def test_typed_config_store_corrupted_json_and_bad_cipher(db_sess, caplog):
    store = TypedConfigStore("corrupt_p5_cfg", _SampleConfig, secret_fields=("api_key",))

    # 1. 损坏 JSON
    db_sess.add(SystemConfig(config_key="corrupt_p5_cfg", config_json="{not-valid-json"))
    db_sess.flush()
    with pytest.raises(ConfigCorruptedError):
        store.load(db_sess, strict=True)
    # 非 strict 降级为默认值且必须输出 WARNING
    caplog.clear()
    fallback = store.load(db_sess, strict=False)
    assert fallback.enabled is True
    assert any("JSON 解析失败" in r.message for r in caplog.records)

    # 2. 敏感字段坏密文（绝不静默伪空）
    write_config_raw(db_sess, "corrupt_p5_cfg", {"enabled": True, "api_key": f"{ENC_PREFIX}invalid-fernet-token"})
    with pytest.raises(ConfigCorruptedError) as exc_info:
        store.load(db_sess, strict=True)
    assert "api_key" in str(exc_info.value)

    caplog.clear()
    loaded_non_strict = store.load(db_sess, strict=False)
    assert loaded_non_strict.api_key == ""
    assert any("密文解密失败" in r.message for r in caplog.records)


def test_read_write_config_raw_list_roundtrip(db_sess):
    items = [{"id": "1", "pattern": "广告", "rule_type": "ignore"}]
    write_config_raw(db_sess, "raw_list_cfg", items)
    assert read_config_raw(db_sess, "raw_list_cfg") == items


def test_v2432_a1_public_symbols_and_a2_store_convergence(db_sess):
    """v2.43.2 A-1 & A-2 回归：8 个跨模块符号公开化+别名保活，以及收敛至 system_config_store 的核心配置模块读写闭环。"""
    from app.core.crypto import UndecryptableSentinel, _UndecryptableSentinel
    from app.core.outbound import load_outbound_proxy_config, save_outbound_proxy_config
    from app.core.settings import _secrets_file_path, secrets_file_path
    from app.services.backup_scheduler import load_backup_schedule_config, save_backup_schedule_config
    from app.services.dl2_reverse_proxy import RESERVED_PORTS, _RESERVED_PORTS
    from app.services.dl302_cas import _resolve_account, resolve_account
    from app.services.dl302_settings import _normalize_account_posix_paths, normalize_account_posix_paths
    from app.services.file_manager import _collect_authorized_local_roots, collect_authorized_local_roots
    from app.services.im_agent_bridge import _load_session_map, _save_session_map
    from app.services.library_health import _parse_mediainfo_file, parse_mediainfo_file
    from app.services.monitor_organize.ai_provider import load_ai_config, save_ai_config
    from app.services.notifications.sender import NOTIFY_TEMPLATES_KEY, load_notify_templates
    from app.services.offline_ad_filter import get_ad_filter_config, save_ad_filter_config
    from app.services.resource_search_providers import _resolve_juying_proxies, resolve_juying_proxies
    from app.services.webpush import get_or_create_vapid_config

    # A-1: 8 公开符号与旧 _xxx 别名严格一致
    assert resolve_account is _resolve_account
    assert secrets_file_path is _secrets_file_path
    assert UndecryptableSentinel is _UndecryptableSentinel
    assert RESERVED_PORTS is _RESERVED_PORTS
    assert normalize_account_posix_paths is _normalize_account_posix_paths
    assert parse_mediainfo_file is _parse_mediainfo_file
    assert collect_authorized_local_roots is _collect_authorized_local_roots
    assert resolve_juying_proxies is _resolve_juying_proxies

    # A-2: 代表性收敛模块读写闭环（零行为变化）
    saved_proxy = save_outbound_proxy_config(db_sess, {"enabled": False, "url": "http://192.168.1.2:7890", "timeout_s": 12.0})
    assert saved_proxy["timeout_s"] == 12.0
    assert load_outbound_proxy_config(db_sess)["url"] == "http://192.168.1.2:7890"

    saved_bak = save_backup_schedule_config(db_sess, {"enabled": True, "hour": 4, "minute": 30, "keep": 7, "include_secrets": False})
    assert saved_bak["keep"] == 7
    assert load_backup_schedule_config(db_sess)["minute"] == 30

    _save_session_map(db_sess, {"telegram:1001": 42})
    assert _load_session_map(db_sess) == {"telegram:1001": 42}

    saved_ad = save_ad_filter_config(db_sess, {"enabled": True, "small_txt_max_kb": 128})
    assert saved_ad["small_txt_max_kb"] == 128
    assert get_ad_filter_config(db_sess)["small_txt_max_kb"] == 128

    ai_cfg = save_ai_config(db_sess, {"enabled": True, "model": "gpt-4o-mini", "api_key": "sk-test-v2432"})
    assert ai_cfg.model == "gpt-4o-mini"
    assert load_ai_config(db_sess).api_key == "sk-test-v2432"

    write_config_raw(db_sess, NOTIFY_TEMPLATES_KEY, {"quiet_hours_enabled": True, "quiet_start": "23:00", "quiet_end": "07:00"})
    assert load_notify_templates(db_sess)["quiet_hours_enabled"] is True

    vapid1 = get_or_create_vapid_config(db_sess)
    vapid2 = get_or_create_vapid_config(db_sess)
    assert vapid1["public_key"] == vapid2["public_key"] and len(vapid1["public_key"]) > 10
