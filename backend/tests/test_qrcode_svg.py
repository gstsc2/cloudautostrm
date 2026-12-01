"""BUG-037 回归测试：二维码编码器 Version 1..15 结构完整性 + 独立解码器回读验收。"""

from __future__ import annotations

import pytest

from app.utils.qrcode_svg import (
    _ALIGNMENT_CENTERS,
    _ECC_L_TABLE,
    _choose_version,
    _place_function_patterns,
    encode_qrcode_matrix,
    render_qrcode_data_uri,
)

# ISO/IEC 18004 Table 1: Version 1..15 剩余位（Remainder Bits）
_ISO_REMAINDER_BITS = {
    1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7,
    7: 0, 8: 0, 9: 0, 10: 0, 11: 0, 12: 0, 13: 0,
    14: 3, 15: 3,
}


@pytest.mark.parametrize("version", range(1, 16))
def test_qrcode_function_pattern_capacity_matches_iso_18004(version: int):
    """核心结构回归：Version 1..15 的非功能区单元总数必须严格等于 (数据码字 + 纠错码字)*8 + 剩余位。

    BUG-037 修复前，Version 7..13 会漏画 40 格（(6,c)/(r,6) 对齐图形被误跳过），Version 14..15 漏画 82 格。
    """
    modules, is_func = _place_function_patterns(version)
    size = version * 4 + 17
    assert len(modules) == size and len(modules[0]) == size

    total_data_cw, ec_per_block, g1_blocks, _g1_len, g2_blocks, _g2_len = _ECC_L_TABLE[version]
    total_cw = total_data_cw + ec_per_block * (g1_blocks + g2_blocks)
    expected_free_bits = total_cw * 8 + _ISO_REMAINDER_BITS[version]
    actual_free_bits = sum(1 for r in range(size) for c in range(size) if not is_func[r][c])
    assert actual_free_bits == expected_free_bits, (
        f"v{version}: free bits={actual_free_bits}, expected={expected_free_bits} "
        f"(diff={actual_free_bits - expected_free_bits})"
    )

    # 校验所有非角落对齐图形中心点均正确绘制为 5x5（中心 1、内环 0、外环 1）
    corner = {(6, 6), (6, size - 7), (size - 7, 6)}
    for r in _ALIGNMENT_CENTERS[version]:
        for c in _ALIGNMENT_CENTERS[version]:
            if (r, c) in corner:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    expected_val = 1 if max(abs(dr), abs(dc)) in (0, 2) else 0
                    assert is_func[r + dr][c + dc] is True
                    assert modules[r + dr][c + dc] == expected_val


def test_qrcode_real_quark_url_generates_v9_svg():
    url = (
        "https://su.quark.cn/4_eMHBJ?token=sta336333bcv5qky7ow1qap8c1hs96cm"
        "&client_id=532&ssb=weblogin&uc_param_str="
        "&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400"
    )
    ver = _choose_version(len(url.encode("utf-8")))
    assert ver == 9
    mat = encode_qrcode_matrix(url)
    assert len(mat) == ver * 4 + 17
    uri = render_qrcode_data_uri(url)
    assert uri.startswith("data:image/svg+xml;base64,")


def _decode_with_zxing(mat, scale: int = 8, border: int = 4):
    zxingcpp = pytest.importorskip("zxingcpp")
    np = pytest.importorskip("numpy")
    m = np.array(mat, dtype=np.uint8)
    m = np.where(m == 1, 0, 255).astype(np.uint8)
    h, w = m.shape
    img = np.full(((h + 2 * border) * scale, (w + 2 * border) * scale), 255, np.uint8)
    img[border * scale : border * scale + h * scale, border * scale : border * scale + w * scale] = np.kron(
        m, np.ones((scale, scale), np.uint8)
    )
    res = zxingcpp.read_barcodes(img)
    return res[0].text if res else None


@pytest.mark.parametrize("n", [5, 60, 128, 135, 196, 300, 500])
def test_qrcode_roundtrip_zxing(n: int):
    txt = "A" * n
    assert _decode_with_zxing(encode_qrcode_matrix(txt)) == txt


def test_qrcode_roundtrip_real_quark_url_zxing():
    url = (
        "https://su.quark.cn/4_eMHBJ?token=sta336333bcv5qky7ow1qap8c1hs96cm"
        "&client_id=532&ssb=weblogin&uc_param_str="
        "&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400"
    )
    assert _choose_version(len(url.encode("utf-8"))) >= 7
    assert _decode_with_zxing(encode_qrcode_matrix(url)) == url
