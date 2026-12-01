"""v2.34.0 第四道静态门禁回归测试：全仓跨模块 AST 引用与调用签名零失效。"""

from __future__ import annotations

from pathlib import Path

from scripts.check_cross_module_calls import APP_DIR, check_cross_module_calls


def test_cross_module_calls_zero_issues():
    stats, issues = check_cross_module_calls(Path(APP_DIR))
    assert stats["files"] >= 300
    assert stats["imports"] >= 1000
    assert stats["calls"] >= 500
    assert issues == [], f"存在跨模块引用或签名不匹配:\n" + "\n".join(issues)
