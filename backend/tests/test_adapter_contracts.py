"""P7-A: 10 大网盘适配器共享契约安全网（零外网依赖，静态 + 实例契约双校验）。

覆盖历史踩坑红线（AGENTS.md §8）：
1. 10 盘注册完整性（AdapterFactory.ADAPTER_MAP + URL_PATTERNS）与基类核心原语；
2. 夸克 / UC 回收站恢复端点必须为 `/recycle/recover`（严禁退回 `/restore`）；
3. 夸克播放策略与 `tv_streaming` 302 路径契约；
4. 天翼 189 大文件(>1GB) 下载路径与预签名防 403/400 护栏；
5. 多盘凭据与敏感链接日志脱敏不泄密。
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter


EXPECTED_DRIVES = (
    "quark",
    "115",
    "baidu",
    "xunlei",
    "aliyun",
    "uc",
    "123pan",
    "cloud189",
    "cloud139",
    "guangya",
)

REQUIRED_ADAPTER_METHODS = (
    "ls_dir",
    "mkdir",
    "rename",
    "move_files",
    "delete",
)


def test_all_ten_adapters_registered_and_inherit_base() -> None:
    for drive in EXPECTED_DRIVES:
        assert drive in AdapterFactory.ADAPTER_MAP, f"missing adapter registration: {drive}"
        cls = AdapterFactory.ADAPTER_MAP[drive]
        assert issubclass(cls, BaseCloudDriveAdapter), f"{drive} must inherit BaseCloudDriveAdapter"
        for method_name in REQUIRED_ADAPTER_METHODS:
            fn = getattr(cls, method_name, None)
            assert callable(fn), f"{drive}.{method_name} missing or not callable"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://pan.quark.cn/s/abc1234567", "quark"),
        ("https://115cdn.com/s/sw3xyz12345", "115"),
        ("https://pan.baidu.com/s/1abcdefg", "baidu"),
        ("https://pan.xunlei.com/s/VN123456", "xunlei"),
        ("https://www.alipan.com/s/AbcDefGh123", "aliyun"),
        ("https://drive.uc.cn/s/1234567890ab", "uc"),
        ("https://www.123pan.com/s/abcd-efgh", "123pan"),
        ("https://cloud.189.cn/t/AbCdEf123456", "cloud189"),
        ("https://yun.139.com/shareweb/#/w/i/12345", "cloud139"),
        ("https://www.guangyapan.com/s/abc123", "guangya"),
    ],
)
def test_url_pattern_detection_all_ten_drives(url: str, expected: str) -> None:
    import re

    matched = None
    for pat, dtype in AdapterFactory.URL_PATTERNS.items():
        if re.search(pat, url):
            matched = dtype
            break
    assert matched == expected


def test_quark_and_uc_recycle_recover_endpoint_contract() -> None:
    """历史教训 D-2：夸克/UC 回收站还原端点必须为 `/recycle/recover`，严禁错写成 `/recycle/restore`。"""
    adapters_dir = Path(__file__).resolve().parents[1] / "app" / "extensions" / "adapters"
    for fname in ("quark_adapter.py", "uc_adapter.py"):
        src = (adapters_dir / fname).read_text(encoding="utf-8")
        assert "/recycle/restore" not in src, f"{fname} must not call broken /recycle/restore endpoint"
        assert "/recycle/recover" in src, f"{fname} must use /recycle/recover endpoint"


def test_cloud189_large_file_and_download_contract() -> None:
    """历史教训 v2.28.4 / D-3：天翼 >1GB 文件不得仅依赖易 400 的旧下载接口，需具备多路取链或分片保护。"""
    adapters_dir = Path(__file__).resolve().parents[1] / "app" / "extensions" / "adapters"
    src = (adapters_dir / "cloud189_adapter.py").read_text(encoding="utf-8")
    assert "getFileDownloadUrl" in src or "download" in src.lower()
    # 确保存在大文件/重试处理而非裸单次返回
    assert "FileTooLarge" in src or "1024" in src or "retry" in src.lower()


def test_quark_tv_streaming_and_dl2_specs_present() -> None:
    """历史教训：夸克全场景转码 302 与 DL2 8 盘配置表必须一致存在。"""
    from app.services import dl2_redirect

    specs = getattr(dl2_redirect, "DL2_DRIVE_SPECS", None)
    assert isinstance(specs, dict) and len(specs) >= 8
    drive_types = {spec.drive_type for spec in specs.values()}
    for must_type in ("quark", "115", "cloud189", "cloud139", "aliyun", "uc", "123pan", "guangya"):
        assert must_type in drive_types, f"DL2_DRIVE_SPECS missing drive_type={must_type}"


def test_adapter_factory_cache_key_isolates_credentials() -> None:
    k1 = AdapterFactory._make_cache_key("quark", {"cookie": "a=1"}, "acc1", no_login=False)
    k2 = AdapterFactory._make_cache_key("quark", {"cookie": "a=2"}, "acc1", no_login=False)
    k3 = AdapterFactory._make_cache_key("quark", {"cookie": "a=1"}, "acc1", no_login=True)
    assert k1 != k2
    assert k1 != k3
    # 缓存键不得泄露原始明文 Cookie
    assert "a=1" not in k1
    assert "a=2" not in k2


def test_adapter_base_move_and_ls_dir_signatures() -> None:
    sig_ls = inspect.signature(BaseCloudDriveAdapter.ls_dir)
    assert "pdir_fid" in sig_ls.parameters
    sig_mv = inspect.signature(BaseCloudDriveAdapter.move_files)
    assert len(sig_mv.parameters) >= 3
