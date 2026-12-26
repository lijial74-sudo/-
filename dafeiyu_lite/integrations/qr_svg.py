"""零依赖纯 Python ISO/IEC 18004 二维码编码器（Byte 模式，Version 1–9，Level L）。

直接输出紧凑单 `<path>` 矢量 SVG 或 `data:image/svg+xml;base64,...`，
无需 Pillow / qrcode，严格兼容 `img-src 'self' data:` CSP，覆盖 B站/网易云等扫码登录 URL（≤ 230 字节）。
"""

from __future__ import annotations

import base64

# (version, data_cw_per_block, ecc_cw_per_block, block_count, align_centers)
_VERSION_SPECS: tuple[tuple[int, int, int, int, tuple[int, ...]], ...] = (
    (1, 19, 7, 1, ()),
    (2, 34, 10, 1, (6, 18)),
    (3, 55, 15, 1, (6, 22)),
    (4, 80, 20, 1, (6, 26)),
    (5, 108, 26, 1, (6, 30)),
    (6, 68, 18, 2, (6, 34)),
    (7, 78, 20, 2, (6, 22, 38)),
    (8, 97, 24, 2, (6, 24, 42)),
    (9, 116, 30, 2, (6, 26, 46)),
)

# 15-bit BCH Format Info (ECC Level L, mask 0..7, 已与掩码 0x5412 异或)
_FORMAT_INFO_L: tuple[int, ...] = (
    0x77C4,
    0x72F3,
    0x7DAA,
    0x789D,
    0x662F,
    0x6318,
    0x6C41,
    0x6976,
)

# 18-bit BCH Version Info (Version 7..9)
_VERSION_INFO: dict[int, int] = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
}

# GF(256) 指数/对数表（本原多项式 x^8 + x^4 + x^3 + x^2 + 1 = 0x11D）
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


def _rs_generator_poly(ecc_len: int) -> list[int]:
    poly = [1]
    for i in range(ecc_len):
        factor = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    return poly


def _rs_compute_ecc(data: bytes, ecc_len: int) -> bytes:
    gen = _rs_generator_poly(ecc_len)
    rem = [0] * ecc_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for j in range(ecc_len):
                rem[j] ^= _gf_mul(gen[j + 1], factor)
    return bytes(rem)


def rs_check_syndrome(block: bytes, ecc_len: int) -> bool:
    """校验 Reed-Solomon 码块（data + ecc）在 α^0..α^(ecc_len-1) 处余式是否全为 0。"""
    for i in range(ecc_len):
        alpha = _GF_EXP[i]
        acc = 0
        for b in block:
            acc = _gf_mul(acc, alpha) ^ b
        if acc != 0:
            return False
    return True


def _pick_version(byte_len: int) -> tuple[int, int, int, int, tuple[int, ...]]:
    for spec in _VERSION_SPECS:
        _ver, data_per_blk, _ecc, blk_cnt, _align = spec
        # Byte mode header = 4-bit mode (0100) + 8-bit length (Version 1-9) = 12 bits; + 4-bit terminator = 2 bytes overhead
        if byte_len + 2 <= data_per_blk * blk_cnt:
            return spec
    raise ValueError(f"二维码内容过长（{byte_len} 字节，上限 230 字节）")


def _build_interleaved_codewords(
    payload: bytes,
    spec: tuple[int, int, int, int, tuple[int, ...]],
) -> bytes:
    _ver, data_per_blk, ecc_per_blk, blk_cnt, _align = spec
    total_data_cw = data_per_blk * blk_cnt
    bits: list[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)          # Byte mode
    _push(len(payload), 8)    # Character count (8-bit for V1-V9)
    for b in payload:
        _push(b, 8)

    max_bits = total_data_cw * 8
    term_len = min(4, max_bits - len(bits))
    _push(0, term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = bytearray()
    for i in range(0, len(bits), 8):
        v = 0
        for bit in bits[i : i + 8]:
            v = (v << 1) | bit
        data_bytes.append(v)

    pad_idx = 0
    pad_seq = (0xEC, 0x11)
    while len(data_bytes) < total_data_cw:
        data_bytes.append(pad_seq[pad_idx & 1])
        pad_idx += 1

    data_blocks = [
        bytes(data_bytes[i * data_per_blk : (i + 1) * data_per_blk])
        for i in range(blk_cnt)
    ]
    ecc_blocks = [_rs_compute_ecc(blk, ecc_per_blk) for blk in data_blocks]

    interleaved = bytearray()
    for i in range(data_per_blk):
        for blk in data_blocks:
            interleaved.append(blk[i])
    for i in range(ecc_per_blk):
        for eblk in ecc_blocks:
            interleaved.append(eblk[i])
    return bytes(interleaved)


def _new_matrix(size: int) -> tuple[list[list[bool]], list[list[bool]]]:
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]
    return modules, is_func


def _set_func(modules: list[list[bool]], is_func: list[list[bool]], r: int, c: int, dark: bool) -> None:
    modules[r][c] = dark
    is_func[r][c] = True


def _place_finder(modules: list[list[bool]], is_func: list[list[bool]], top: int, left: int) -> None:
    size = len(modules)
    for dr in range(-1, 8):
        for dc in range(-1, 8):
            r, c = top + dr, left + dc
            if not (0 <= r < size and 0 <= c < size):
                continue
            if 0 <= dr <= 6 and 0 <= dc <= 6:
                dist = max(abs(dr - 3), abs(dc - 3))
                dark = dist != 2
            else:
                dark = False
            _set_func(modules, is_func, r, c, dark)


def _place_alignment(modules: list[list[bool]], is_func: list[list[bool]], center_r: int, center_c: int) -> None:
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            dark = max(abs(dr), abs(dc)) != 1
            _set_func(modules, is_func, center_r + dr, center_c + dc, dark)


def _place_format_info(modules: list[list[bool]], is_func: list[list[bool]], mask: int) -> None:
    size = len(modules)
    bits = _FORMAT_INFO_L[mask]

    def _bit(i: int) -> bool:
        return bool((bits >> i) & 1)

    # 左上定位符周围（bit 0 = MSB 位置按标准反转）
    for i in range(6):
        _set_func(modules, is_func, 8, i, _bit(14 - i))
    _set_func(modules, is_func, 8, 7, _bit(8))
    _set_func(modules, is_func, 8, 8, _bit(7))
    _set_func(modules, is_func, 7, 8, _bit(6))
    for i in range(6):
        _set_func(modules, is_func, 5 - i, 8, _bit(5 - i))

    # 右上与左下副本
    for i in range(7):
        _set_func(modules, is_func, size - 1 - i, 8, _bit(14 - i))
    for i in range(8):
        _set_func(modules, is_func, 8, size - 8 + i, _bit(7 - i))


def _place_version_info(modules: list[list[bool]], is_func: list[list[bool]], version: int) -> None:
    bits = _VERSION_INFO.get(version)
    if bits is None:
        return
    size = len(modules)
    for i in range(18):
        dark = bool((bits >> i) & 1)
        a = size - 11 + (i % 3)
        b = i // 3
        _set_func(modules, is_func, a, b, dark)
        _set_func(modules, is_func, b, a, dark)


def _mask_cond(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _penalty_score(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0

    # 1) 行/列连续同色（>=5）
    for is_row in (True, False):
        for i in range(size):
            run_color = False
            run_len = 0
            for j in range(size):
                val = modules[i][j] if is_row else modules[j][i]
                if j == 0 or val != run_color:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_color = val
                    run_len = 1
                else:
                    run_len += 1
            if run_len >= 5:
                score += 3 + (run_len - 5)

    # 2) 2x2 同色方块
    for r in range(size - 1):
        for c in range(size - 1):
            v = modules[r][c]
            if v == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3

    # 3) 类似定位符比例 1:1:3:1:1
    pat_a = (True, False, True, True, True, False, True, False, False, False, False)
    pat_b = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(size):
        row = modules[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat_a or seg == pat_b:
                score += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(modules[r + k][c] for k in range(11))
            if seg == pat_a or seg == pat_b:
                score += 40

    # 4) 深色模块占比偏离 50%
    dark_count = sum(1 for row in modules for cell in row if cell)
    pct = (dark_count * 100) / (size * size)
    score += int(abs(pct - 50) // 5) * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """将 UTF-8 字符串编码为标准 QR Code 布尔矩阵（不含 Quiet Zone 留白）。"""
    payload = str(text or "").encode("utf-8")
    if not payload:
        raise ValueError("二维码内容不能为空")
    spec = _pick_version(len(payload))
    version, _d_blk, _e_blk, _b_cnt, align_pos = spec
    size = 17 + 4 * version
    codewords = _build_interleaved_codewords(payload, spec)

    base_mod, is_func = _new_matrix(size)
    _place_finder(base_mod, is_func, 0, 0)
    _place_finder(base_mod, is_func, 0, size - 7)
    _place_finder(base_mod, is_func, size - 7, 0)

    # 时序图形
    for i in range(8, size - 8):
        dark = (i % 2) == 0
        _set_func(base_mod, is_func, 6, i, dark)
        _set_func(base_mod, is_func, i, 6, dark)

    # 对齐图形
    if align_pos:
        for ar in align_pos:
            for ac in align_pos:
                if (ar < 9 and ac < 9) or (ar < 9 and ac > size - 10) or (ar > size - 10 and ac < 9):
                    continue
                _place_alignment(base_mod, is_func, ar, ac)

    # 固定黑点 + 占位格式与版本信息
    _set_func(base_mod, is_func, size - 8, 8, True)
    _place_format_info(base_mod, is_func, 0)
    _place_version_info(base_mod, is_func, version)

    # 之字形填充数据位
    bit_idx = 0
    total_bits = len(codewords) * 8
    upward = True
    c = size - 1
    while c >= 1:
        if c == 6:
            c -= 1
        row_iter = range(size - 1, -1, -1) if upward else range(size)
        for r in row_iter:
            for dc in (0, -1):
                cc = c + dc
                if not is_func[r][cc]:
                    dark = False
                    if bit_idx < total_bits:
                        dark = bool((codewords[bit_idx >> 3] >> (7 - (bit_idx & 7))) & 1)
                        bit_idx += 1
                    base_mod[r][cc] = dark
        upward = not upward
        c -= 2

    best_score = 10**9
    best_matrix: list[list[bool]] | None = None
    for mask in range(8):
        cand = [row[:] for row in base_mod]
        for r in range(size):
            for col in range(size):
                if not is_func[r][col] and _mask_cond(mask, r, col):
                    cand[r][col] = not cand[r][col]
        _place_format_info(cand, [r[:] for r in is_func], mask)
        sc = _penalty_score(cand)
        if sc < best_score:
            best_score = sc
            best_matrix = cand
    assert best_matrix is not None
    return best_matrix


def encode_qr_svg(text: str, *, scale: int = 5, border: int = 4) -> str:
    """将文本编码为单 `<path>` 矢量 SVG 字符串。"""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    dim = (size + border * 2) * scale
    parts: list[str] = []
    for r, row in enumerate(matrix):
        y = (r + border) * scale
        for c, dark in enumerate(row):
            if dark:
                x = (c + border) * scale
                parts.append(f"M{x},{y}h{scale}v{scale}h-{scale}z")
    d_attr = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#111827"/></svg>'
    )


def encode_qr_svg_data_uri(text: str, *, scale: int = 5, border: int = 4) -> str:
    """返回可直接放入 `<img src="...">` 的 CSP 安全 base64 SVG Data URI。"""
    svg = encode_qr_svg(text, scale=scale, border=border)
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"
