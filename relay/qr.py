"""纯 Python 二维码生成器（无第三方依赖）。

范围：字节模式、纠错等级 L、版本 1-10、单色 PNG 输出。
用途：扫码配对时把 `http://<中继>/join/<token>` 画成二维码给手机扫。

不追求通用性，只保证对 URL 这类短字节串正确可扫。
"""

import struct
import zlib

# --------------------------------------------------------------------------- #
# GF(256) 运算
# --------------------------------------------------------------------------- #
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf():
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen(n: int):
    """生成 n 次 Reed-Solomon 生成多项式（GF(2^8)）。"""
    g = [1]
    for i in range(n):
        ng = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            ng[j] ^= c
            ng[j + 1] ^= _gf_mul(c, _GF_EXP[i])
        g = ng
    return g


def _rs_ecc(data, n: int):
    gen = _rs_gen(n)
    rem = [0] * n
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            for i in range(n):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


# --------------------------------------------------------------------------- #
# 版本参数（纠错等级 L）
#   (第一组块数, 第一组数据码字, 每块纠错码字, 第二组块数, 第二组数据码字)
# --------------------------------------------------------------------------- #
_BLOCKS = {
    1: (1, 19, 7, 0, 0),
    2: (1, 34, 10, 0, 0),
    3: (1, 55, 15, 0, 0),
    4: (1, 80, 20, 0, 0),
    5: (1, 108, 26, 0, 0),
    6: (2, 68, 18, 0, 0),
    7: (2, 78, 20, 0, 0),
    8: (2, 97, 24, 0, 0),
    9: (2, 116, 30, 0, 0),
    10: (2, 68, 18, 2, 69),
}

_ALIGN = {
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
}


def _total_data_cw(v: int) -> int:
    g1n, g1d, _ec, g2n, g2d = _BLOCKS[v]
    return g1n * g1d + g2n * g2d


def _size(v: int) -> int:
    return 17 + 4 * v


# --------------------------------------------------------------------------- #
# 位流
# --------------------------------------------------------------------------- #
class _Bits:
    __slots__ = ("b",)

    def __init__(self):
        self.b = []

    def put(self, val: int, n: int):
        for i in range(n - 1, -1, -1):
            self.b.append((val >> i) & 1)

    def __len__(self):
        return len(self.b)


def _data_codewords(payload: bytes, v: int):
    bits = _Bits()
    bits.put(0b0100, 4)                      # 字节模式
    bits.put(len(payload), 8 if v <= 9 else 16)
    for byte in payload:
        bits.put(byte, 8)

    cap = _total_data_cw(v) * 8
    if len(bits) > cap:
        raise ValueError("payload too long for version %d" % v)

    for _ in range(min(4, cap - len(bits))):
        bits.b.append(0)
    while len(bits) % 8:
        bits.b.append(0)

    cws = []
    for i in range(0, len(bits), 8):
        val = 0
        for j in range(8):
            val = (val << 1) | bits.b[i + j]
        cws.append(val)

    pads = (0xEC, 0x11)
    k = 0
    while len(cws) < _total_data_cw(v):
        cws.append(pads[k % 2])
        k += 1
    return cws


def _interleave(data, v: int):
    g1n, g1d, ecn, g2n, g2d = _BLOCKS[v]
    blocks, ecs = [], []
    i = 0
    for _ in range(g1n):
        blk = data[i:i + g1d]
        i += g1d
        blocks.append(blk)
        ecs.append(_rs_ecc(blk, ecn))
    for _ in range(g2n):
        blk = data[i:i + g2d]
        i += g2d
        blocks.append(blk)
        ecs.append(_rs_ecc(blk, ecn))

    out = []
    for j in range(max(len(b) for b in blocks)):
        for b in blocks:
            if j < len(b):
                out.append(b[j])
    for j in range(ecn):
        for e in ecs:
            out.append(e[j])
    return out


# --------------------------------------------------------------------------- #
# 矩阵
# --------------------------------------------------------------------------- #
def _new_matrix(v: int):
    n = _size(v)
    return [[0] * n for _ in range(n)], [[False] * n for _ in range(n)]


def _put_finder(m, reserved, n, r0, c0):
    for i in range(-1, 8):
        for j in range(-1, 8):
            r, c = r0 + i, c0 + j
            if not (0 <= r < n and 0 <= c < n):
                continue
            if 0 <= i <= 6 and 0 <= j <= 6:
                on = (i in (0, 6) or j in (0, 6) or (2 <= i <= 4 and 2 <= j <= 4))
                m[r][c] = 1 if on else 0
            else:
                m[r][c] = 0
            reserved[r][c] = True


def _put_alignment(m, reserved, n, v):
    pos = _ALIGN[v]
    for r0 in pos:
        for c0 in pos:
            if (r0 == 6 and c0 == 6) or (r0 == 6 and c0 == pos[-1]) or (r0 == pos[-1] and c0 == 6):
                continue
            if r0 < 8 and c0 < 8:
                continue
            for i in range(-2, 3):
                for j in range(-2, 3):
                    r, c = r0 + i, c0 + j
                    if 0 <= r < n and 0 <= c < n:
                        on = max(abs(i), abs(j)) != 1
                        m[r][c] = 1 if on else 0
                        reserved[r][c] = True


def _reserve_format(m, reserved, n, v):
    # 左上角横竖两段
    for i in range(9):
        reserved[8][i] = True
        reserved[i][8] = True
    # 右上 / 左下
    for i in range(8):
        reserved[8][n - 1 - i] = True
    for i in range(7):
        reserved[n - 1 - i][8] = True
    # 版本信息区（V7+）
    if v >= 7:
        for i in range(6):
            for j in range(3):
                reserved[i][n - 11 + j] = True
                reserved[n - 11 + j][i] = True


def _place_data(m, reserved, bits, n):
    idx = 0
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rng = range(n - 1, -1, -1) if upward else range(n)
        for row in rng:
            for c in (col, col - 1):
                if not reserved[row][c]:
                    m[row][c] = bits[idx] if idx < len(bits) else 0
                    idx += 1
        upward = not upward
        col -= 2


_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def _apply_mask(m, reserved, n, mask):
    fn = _MASKS[mask]
    for r in range(n):
        for c in range(n):
            if not reserved[r][c] and fn(r, c):
                m[r][c] ^= 1


def _fmt_val(mask: int) -> int:
    d = (0b01 << 3) | mask          # 纠错等级 L = 01
    rem = d << 10
    g = 0x537
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= g << i
    return ((d << 10) | rem) ^ 0x5412


def _ver_val(v: int) -> int:
    rem = v
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (v << 12) | (rem & 0xFFF)


def _put_format(m, n, mask):
    val = _fmt_val(mask)
    for i in range(15):
        bit = (val >> (14 - i)) & 1
        # 第一份：左上角
        if i <= 5:
            m[8][i] = bit
        elif i == 6:
            m[8][7] = bit
        elif i == 7:
            m[8][8] = bit
        elif i == 8:
            m[7][8] = bit
        else:
            m[14 - i][8] = bit
        # 第二份：左下竖 + 右上横
        if i <= 6:
            m[n - 1 - i][8] = bit
        else:
            m[8][n - 15 + i] = bit


def _put_version(m, n, v):
    if v < 7:
        return
    val = _ver_val(v)
    for i in range(18):
        bit = (val >> i) & 1
        r, c = i // 3, i % 3
        m[r][n - 11 + c] = bit
        m[n - 11 + c][r] = bit


def _penalty(m, n) -> int:
    score = 0
    lines = [row[:] for row in m] + [[m[r][c] for r in range(n)] for c in range(n)]
    for line in lines:
        run, prev = 1, line[0]
        for x in line[1:]:
            if x == prev:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run, prev = 1, x
        if run >= 5:
            score += 3 + (run - 5)
        # 2x2 块在下面统计，这里只做行/列游程
    for r in range(n - 1):
        for c in range(n - 1):
            v = m[r][c]
            if v == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark = sum(sum(row) for row in m)
    ratio = dark * 100 // (n * n)
    score += abs(ratio - 50) // 5 * 10
    return score


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #
def make(text: str, force_mask: int = -1):
    """返回 (矩阵, 版本, 掩码)。矩阵为 0/1 二维列表。"""
    payload = text.encode("utf-8")
    version = None
    for v in range(1, 11):
        need = 4 + (8 if v <= 9 else 16) + len(payload) * 8
        if need <= _total_data_cw(v) * 8:
            version = v
            break
    if version is None:
        raise ValueError("内容过长，版本 10 也放不下")

    data = _data_codewords(payload, version)
    stream = _interleave(data, version)
    bits = []
    for cw in stream:
        for i in range(7, -1, -1):
            bits.append((cw >> i) & 1)

    n = _size(version)
    base, reserved = _new_matrix(version)
    _put_finder(base, reserved, n, 0, 0)
    _put_finder(base, reserved, n, 0, n - 7)
    _put_finder(base, reserved, n, n - 7, 0)

    # 定时图形
    for i in range(8, n - 8):
        base[6][i] = 1 if i % 2 == 0 else 0
        base[i][6] = 1 if i % 2 == 0 else 0
        reserved[6][i] = True
        reserved[i][6] = True

    _put_alignment(base, reserved, n, version)
    # 暗模块
    base[n - 8][8] = 1
    reserved[n - 8][8] = True
    _reserve_format(base, reserved, n, version)

    _place_data(base, reserved, bits, n)

    best, best_score = None, None
    order = [force_mask] if force_mask >= 0 else range(8)
    for mask in order:
        cand = [row[:] for row in base]
        _apply_mask(cand, reserved, n, mask)
        _put_format(cand, n, mask)
        _put_version(cand, n, version)
        sc = _penalty(cand, n)
        if best_score is None or sc < best_score:
            best, best_score = (cand, mask), sc
    return best[0], version, best[1]


def to_png(matrix, scale: int = 4, border: int = 4) -> bytes:
    """把 0/1 矩阵编码成灰度 PNG 字节。"""
    n = len(matrix)
    total = (n + border * 2) * scale

    rows = bytearray()
    # 静默区必须是白底，黑底会导致解码器判不出符号边界
    light_line = bytearray(b"\x00") + bytes([0xff]) * total
    for _ in range(border * scale):
        rows += light_line
    for r in range(n):
        line = bytearray(b"\x00")
        line += bytes([0xff]) * (border * scale)
        for c in range(n):
            px = 0x00 if matrix[r][c] else 0xff
            line += bytes([px]) * scale
        line += bytes([0xff]) * (border * scale)
        for _ in range(scale):
            rows += line
    for _ in range(border * scale):
        rows += light_line

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", total, total, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))


def svg(matrix, scale: int = 4, border: int = 4) -> str:
    """矢量版，面板里直接内联，缩放不糊。"""
    n = len(matrix)
    total = (n + border * 2) * scale
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" '
             'shape-rendering="crispEdges">' % (total, total),
             '<rect width="%d" height="%d" fill="#fff"/>' % (total, total)]
    for r in range(n):
        c = 0
        while c < n:
            if matrix[r][c]:
                start = c
                while c < n and matrix[r][c]:
                    c += 1
                parts.append('<rect x="%d" y="%d" width="%d" height="%d" fill="#000"/>'
                             % ((start + border) * scale, (r + border) * scale,
                                (c - start) * scale, scale))
            else:
                c += 1
    parts.append("</svg>")
    return "".join(parts)
