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
