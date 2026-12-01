"""R2-141: 业务错误码全量登记回归测试。"""

from __future__ import annotations

from pathlib import Path

from app.core.error_catalog import lookup_error
from scripts.check_error_catalog import BACKEND_DIR, check_catalog


def test_error_catalog_complete():
    used, catalog_keys, missing = check_catalog(Path(BACKEND_DIR) / "app")
    assert len(used) >= 200
    assert len(catalog_keys) >= len(used)
    assert missing == [], f"存在未登记错误码: {missing}"

    # 验证 R2-141 漏登记的两个 media_target 错误码（兼容大小写）
    nf = lookup_error("media_target_not_found")
    assert nf["unknown"] is False
    assert "媒体库目标" in nf["catalog_message"]

    ki = lookup_error("media_target_kind_invalid")
    assert ki["unknown"] is False
    assert "媒体库目标" in ki["catalog_message"]
