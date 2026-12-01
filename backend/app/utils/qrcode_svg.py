"""零依赖纯 Python QR Code SVG 编码器（ISO/IEC 18004 Byte 模式，ECC Level L，支持 Version 1~15）。

用于后端离线生成二维码 Data URI（`data:image/svg+xml;base64,...`），避免依赖外部图片服务（如 api.qrserver.com）。
"""

from __future__ import annotations

import base64
from typing import List, Tuple

# GF(256) with primitive polynomial 0x11D
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: List[int], ec_count: int) -> List[int]:
    gen = _rs_generator_poly(ec_count)
    rem = [0] * ec_count
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for j in range(ec_count):
                rem[j] ^= _gf_mul(gen[j + 1], factor)
    return rem


# Version 1..15 ECC Level L:
# (total_data_codewords, ec_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_ECC_L_TABLE: dict[int, Tuple[int, int, int, int, int, int]] = {
    1: (19, 7, 1, 19, 0, 0),
    2: (34, 10, 1, 34, 0, 0),
    3: (55, 15, 1, 55, 0, 0),
    4: (80, 20, 1, 80, 0, 0),
    5: (108, 26, 1, 108, 0, 0),
    6: (136, 18, 2, 68, 0, 0),
    7: (156, 20, 2, 78, 0, 0),
    8: (194, 24, 2, 97, 0, 0),
    9: (232, 30, 2, 116, 0, 0),
    10: (274, 18, 2, 68, 2, 69),
    11: (324, 20, 4, 81, 0, 0),
    12: (370, 24, 2, 92, 2, 93),
    13: (428, 26, 4, 107, 0, 0),
    14: (461, 30, 3, 115, 1, 116),
    15: (523, 22, 5, 87, 1, 88),
}

_ALIGNMENT_CENTERS: dict[int, List[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
    11: [6, 30, 54],
    12: [6, 32, 58],
    13: [6, 34, 62],
    14: [6, 26, 46, 66],
    15: [6, 26, 48, 70],
}

# Precomputed 15-bit format strings for ECC Level L (bits 01) and masks 0..7
# BCH(15, 5) with generator 0x537, XORed with mask 0x5412
def _format_bits_l(mask: int) -> int:
    data = (0b01 << 3) | (mask & 0b111)
    rem = data << 10
    for i in range(14, 9, -1):
        if (rem >> i) & 1:
            rem ^= 0x537 << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for i in range(17, 11, -1):
        if (rem >> i) & 1:
            rem ^= 0x1F25 << (i - 12)
    return (version << 12) | rem


def _choose_version(byte_len: int) -> int:
    for version in range(1, 16):
        total_cw = _ECC_L_TABLE[version][0]
        count_bits = 8 if version <= 9 else 16
        capacity_bytes = (total_cw * 8 - 4 - count_bits) // 8
        if byte_len <= capacity_bytes:
            return version
    raise ValueError(f"QR payload too large ({byte_len} bytes, max 520 bytes)")


def _encode_data_codewords(payload: bytes, version: int) -> List[int]:
    total_cw = _ECC_L_TABLE[version][0]
    count_bits = 8 if version <= 9 else 16
    bits: List[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Mode indicator: Byte mode = 0100
    push_bits(0b0100, 4)
    push_bits(len(payload), count_bits)
    for b in payload:
        push_bits(b, 8)

    max_bits = total_cw * 8
    terminator = min(4, max_bits - len(bits))
    push_bits(0, terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: List[int] = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i : i + 8]:
            v = (v << 1) | b
        codewords.append(v)

    pad_cycle = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_cw:
        codewords.append(pad_cycle[pad_idx & 1])
        pad_idx += 1
    return codewords


def _interleave_blocks(data_cw: List[int], version: int) -> List[int]:
    _, ec_per_block, g1_blocks, g1_len, g2_blocks, g2_len = _ECC_L_TABLE[version]
    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    pos = 0
    for _ in range(g1_blocks):
        blk = data_cw[pos : pos + g1_len]
        pos += g1_len
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_per_block))
    for _ in range(g2_blocks):
        blk = data_cw[pos : pos + g2_len]
        pos += g2_len
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_per_block))

    out: List[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_per_block):
        for blk in ec_blocks:
            out.append(blk[i])
    return out


def _place_function_patterns(version: int) -> Tuple[List[List[int]], List[List[bool]]]:
    size = version * 4 + 17
    modules = [[0] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = val
            is_func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dist = max(abs(dr - 3), abs(dc - 3))
                    val = 1 if dist in (0, 1, 3) else 0
                else:
                    val = 0
                set_func(r, c, val)

    # Timing patterns
    for i in range(8, size - 8):
        val = 1 if i % 2 == 0 else 0
        set_func(6, i, val)
        set_func(i, 6, val)

    # Alignment patterns
    centers = _ALIGNMENT_CENTERS[version]
    corner = {(6, 6), (6, size - 7), (size - 7, 6)}
    for r in centers:
        for c in centers:
            if (r, c) in corner:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dist = max(abs(dr), abs(dc))
                    set_func(r + dr, c + dc, 1 if dist in (0, 2) else 0)

    # Reserve format info areas
    for i in range(9):
        if not is_func[8][i]:
            set_func(8, i, 0)
        if not is_func[i][8]:
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, size - 1 - i, 0)
    for i in range(7):
        set_func(size - 1 - i, 8, 0)

    # Dark module
    set_func(4 * version + 9, 8, 1)

    # Version info (version >= 7)
    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    return modules, is_func


def _apply_format_bits(modules: List[List[int]], mask: int) -> None:
    size = len(modules)
    fbits = _format_bits_l(mask)
    # Copy 1 around top-left finder
    for i in range(6):
        modules[8][i] = (fbits >> (14 - i)) & 1
    modules[8][7] = (fbits >> 8) & 1
    modules[8][8] = (fbits >> 7) & 1
    modules[7][8] = (fbits >> 6) & 1
    for i in range(6):
        modules[5 - i][8] = (fbits >> (5 - i)) & 1

    # Copy 2 around bottom-left and top-right finders
    for i in range(7):
        modules[size - 1 - i][8] = (fbits >> (14 - i)) & 1
    for i in range(8):
        modules[8][size - 8 + i] = (fbits >> (7 - i)) & 1


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _penalty_score(modules: List[List[int]]) -> int:
    size = len(modules)
    score = 0

    # Rule 1: adjacent modules in row/col in same color
    for line_iter in (
        (modules[r] for r in range(size)),
        ([modules[r][c] for r in range(size)] for c in range(size)),
    ):
        for line in line_iter:
            run_color = line[0]
            run_len = 1
            for val in line[1:]:
                if val == run_color:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_color = val
                    run_len = 1
            if run_len >= 5:
                score += 3 + (run_len - 5)

    # Rule 2: 2x2 blocks of same color
    for r in range(size - 1):
        row0 = modules[r]
        row1 = modules[r + 1]
        for c in range(size - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3

    # Rule 3: finder-like pattern 1011101 with 4 light modules on either side
    p1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    p2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for r in range(size):
        row = modules[r]
        for c in range(size - 10):
            seg = row[c : c + 11]
            if seg == p1 or seg == p2:
                score += 40
    for c in range(size):
        col = [modules[r][c] for r in range(size)]
        for r in range(size - 10):
            seg = col[r : r + 11]
            if seg == p1 or seg == p2:
                score += 40

    # Rule 4: balance of dark modules
    dark = sum(sum(row) for row in modules)
    total = size * size
    diff = abs(dark * 20 - total * 10) // total
    score += diff * 10
    return score


def encode_qrcode_matrix(text: str) -> List[List[int]]:
    """将文本编码为标准 QR Code 布尔矩阵（1=黑块, 0=白块）。"""
    payload = text.encode("utf-8")
    if not payload:
        raise ValueError("QR payload cannot be empty")
    version = _choose_version(len(payload))
    data_cw = _encode_data_codewords(payload, version)
    stream = _interleave_blocks(data_cw, version)
    bit_stream: List[int] = []
    for byte in stream:
        for shift in range(7, -1, -1):
            bit_stream.append((byte >> shift) & 1)

    base_modules, is_func = _place_function_patterns(version)
    size = len(base_modules)

    # Zigzag data placement
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[row][c]:
                    val = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    base_modules[row][c] = val
                    bit_idx += 1
        upward = not upward
        col -= 2

    # Choose best mask 0..7
    best_matrix: List[List[int]] | None = None
    best_penalty = 10**9
    for mask in range(8):
        cand = [row[:] for row in base_modules]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _mask_bit(mask, r, c):
                    cand[r][c] ^= 1
        _apply_format_bits(cand, mask)
        pen = _penalty_score(cand)
        if pen < best_penalty:
            best_penalty = pen
            best_matrix = cand

    assert best_matrix is not None
    return best_matrix


def render_qrcode_svg(text: str, *, border: int = 4) -> str:
    """将文本渲染为紧凑 SVG 字符串。"""
    matrix = encode_qrcode_matrix(text)
    size = len(matrix)
    dim = size + border * 2
    paths: List[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                run = c - start
                paths.append(f"M{start + border},{r + border}h{run}v1h-{run}z")
            else:
                c += 1
    path_d = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="240" height="240" shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#000000"/>'
        f"</svg>"
    )


def render_qrcode_data_uri(text: str, *, border: int = 4) -> str:
    """将文本编码为 `data:image/svg+xml;base64,...`，可直接作为 `<img src>` 离线展示。"""
    svg = render_qrcode_svg(text, border=border)
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"
