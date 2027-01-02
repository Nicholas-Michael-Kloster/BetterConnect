"""Zero-CDN, strict-CSP SVG QR code renderer for BetterConnect share links."""

from __future__ import annotations

import math
from typing import List


def _matrix_from_qrcode_pkg(data: str) -> List[List[bool]] | None:
    try:
        import qrcode  # type: ignore
        from qrcode.constants import ERROR_CORRECT_M  # type: ignore
    except Exception:
        return None
    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_M,
        box_size=1,
        border=0,
    )
    qr.add_data(data)
    qr.make(fit=True)
    return [[bool(cell) for cell in row] for row in qr.get_matrix()]


# Pure-Python ISO/IEC 18004 fallback (Versions 1..6, Byte mode, Error Correction L)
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


def _rs_encode(data: bytes, ec_len: int) -> bytes:
    gen = [1]
    for i in range(ec_len):
        factor = _GF_EXP[i]
        nxt = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            nxt[j] ^= g
            nxt[j + 1] ^= _gf_mul(g, factor)
        gen = nxt
    buf = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return bytes(buf[len(data) :])


# (version, total_data_cw, ec_cw_per_block, blocks, align_centers)
_VER_SPEC_L = [
    (1, 19, 7, 1, []),
    (2, 34, 10, 1, [6, 18]),
    (3, 55, 15, 1, [6, 22]),
    (4, 80, 20, 1, [6, 26]),
    (5, 108, 26, 1, [6, 30]),
    (6, 136, 18, 2, [6, 34]),
]


def _pure_python_qr_matrix(text: str) -> List[List[bool]]:
    raw = text.encode("utf-8")
    spec = None
    for s in _VER_SPEC_L:
        cap_bytes = s[1] - 2  # 4-bit mode + 8-bit length + terminator
        if len(raw) <= cap_bytes:
            spec = s
            break
    if spec is None:
        raw = raw[:134]
        spec = _VER_SPEC_L[-1]

    ver, data_cw, ec_cw, blocks, aligns = spec
    size = 17 + 4 * ver

    bits: List[int] = []
    # Mode 0100 (Byte)
    bits.extend([0, 1, 0, 0])
    # 8-bit length
    for shift in range(7, -1, -1):
        bits.append((len(raw) >> shift) & 1)
    for b in raw:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)
    max_bits = data_cw * 8
    term = min(4, max_bits - len(bits))
    bits.extend([0] * term)
    while len(bits) % 8 != 0:
        bits.append(0)
    cw = bytearray()
    for i in range(0, len(bits), 8):
        val = 0
        for b in bits[i : i + 8]:
            val = (val << 1) | b
        cw.append(val)
    pad = (0xEC, 0x11)
    pi = 0
    while len(cw) < data_cw:
        cw.append(pad[pi & 1])
        pi += 1

    # Split blocks & interleave
    blk_sz = data_cw // blocks
    d_blocks = [bytes(cw[i * blk_sz : (i + 1) * blk_sz]) for i in range(blocks)]
    e_blocks = [_rs_encode(b, ec_cw) for b in d_blocks]
    codewords = bytearray()
    for i in range(blk_sz):
        for b in d_blocks:
            codewords.append(b[i])
    for i in range(ec_cw):
        for e in e_blocks:
            codewords.append(e[i])

    mat: List[List[int]] = [[-1] * size for _ in range(size)]
    func: List[List[bool]] = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    def draw_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6 and (dr in (0, 6) or dc in (0, 6))
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_fn(r, c, 1 if (in_outer or in_inner) else 0)

    draw_finder(0, 0)
    draw_finder(0, size - 7)
    draw_finder(size - 7, 0)

    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            set_fn(6, i, bit)
        if not func[i][6]:
            set_fn(i, 6, bit)

    for r0 in aligns:
        for c0 in aligns:
            if func[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    d = max(abs(dr), abs(dc))
                    set_fn(r0 + dr, c0 + dc, 1 if d != 1 else 0)

    # Reserve format info + dark module
    for i in range(9):
        if not func[8][i]:
            set_fn(8, i, 0)
        if not func[i][8]:
            set_fn(i, 8, 0)
    for i in range(8):
        set_fn(8, size - 1 - i, 0)
        set_fn(size - 1 - i, 8, 0)
    set_fn(size - 8, 8, 1)

    # Place data bits with mask 0: (r + c) % 2 == 0
    stream_bits: List[int] = []
    for b in codewords:
        for shift in range(7, -1, -1):
            stream_bits.append((b >> shift) & 1)

    bi = 0
    col = size - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not func[r][c]:
                    v = stream_bits[bi] if bi < len(stream_bits) else 0
                    bi += 1
                    if (r + c) % 2 == 0:
                        v ^= 1
                    mat[r][c] = v
        up = not up
        col -= 2

    # Format info for EC Level L (01) + Mask 0 (000) -> 0b111011111000100 (0x77C4)
    fmt = 0x77C4
    fmt_bits = [(fmt >> i) & 1 for i in range(15)]
    coords_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    coords_b = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8), (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5), (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for idx in range(15):
        bit = fmt_bits[14 - idx]
        ra, ca = coords_a[idx]
        rb, cb = coords_b[idx]
        mat[ra][ca] = bit
        mat[rb][cb] = bit

    return [[bool(cell == 1) for cell in row] for row in mat]


def build_qr_matrix(payload: str, *, force_pure_python: bool = False) -> List[List[bool]]:
    """Build a standard ISO/IEC 18004 QR boolean matrix for payload."""
    clean = str(payload or "").strip()
    if not clean:
        raise ValueError("QR payload cannot be empty")
    if not force_pure_python:
        mat = _matrix_from_qrcode_pkg(clean)
        if mat is not None:
            return mat
    return _pure_python_qr_matrix(clean)


def render_qr_svg(payload: str, *, border: int = 3, pixel_size: int = 208) -> str:
    """Render a zero-CDN, strict-CSP SVG QR code (zero inline style=, zero <ellipse>)."""
    mat = build_qr_matrix(payload)
    n = len(mat)
    b = max(2, int(border))
    total = n + 2 * b
    px = max(96, int(math.ceil(pixel_size)))

    cmds: List[str] = []
    for r, row in enumerate(mat):
        y = r + b
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                run = c - start
                cmds.append(f"M{start + b} {y}h{run}v1h-{run}z")
            else:
                c += 1

    path_d = "".join(cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{px}" height="{px}" role="img" aria-label="Broadcast share QR code" shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" rx="2" fill="#FFFFFF"/>'
        f'<path d="{path_d}" fill="#05070B"/>'
        f"</svg>"
    )
