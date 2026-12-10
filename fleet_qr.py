"""Tiny QR code generator (byte mode, error correction level L, versions 1-10, up to 271 bytes).
No dependencies, so the router needs nothing extra to show a QR code for a phone to scan."""

# version: (ec codewords per block, [(blocks, data codewords per block), ...])
_EC_L = {1: (7, [(1, 19)]), 2: (10, [(1, 34)]), 3: (15, [(1, 55)]), 4: (20, [(1, 80)]),
         5: (26, [(1, 108)]), 6: (18, [(2, 68)]), 7: (20, [(2, 78)]), 8: (24, [(2, 97)]),
         9: (30, [(2, 116)]), 10: (18, [(2, 68), (2, 69)])}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
          8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}
_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a, b):
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _rs_ec(data, n):
    gen = [1]
    for i in range(n):
        gen = [a ^ _gf_mul(b, _EXP[i]) for a, b in zip(gen + [0], [0] + gen)]
    res = list(data) + [0] * n
    for i in range(len(data)):
        c = res[i]
        if c:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], c)
    return res[len(data):]


def _codewords(data: bytes, version):
    ec_n, groups = _EC_L[version]
    capacity = sum(b * d for b, d in groups)
    bits = [(4, 0b0100), (16 if version >= 10 else 8, len(data))] + [(8, x) for x in data]
    stream = []
    for n, v in bits:
        stream += [(v >> (n - 1 - i)) & 1 for i in range(n)]
    stream += [0] * min(4, capacity * 8 - len(stream))
    stream += [0] * (-len(stream) % 8)
    words = [int("".join(map(str, stream[i:i + 8])), 2) for i in range(0, len(stream), 8)]
    pad = [0xEC, 0x11]
    while len(words) < capacity:
        words.append(pad[(len(words) - len(stream) // 8) % 2])
    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(words[pos:pos + size])
            pos += size
    ecs = [_rs_ec(b, ec_n) for b in blocks]
    out = []
    for i in range(max(len(b) for b in blocks)):
        out += [b[i] for b in blocks if i < len(b)]
    for i in range(ec_n):
        out += [e[i] for e in ecs]
    return out


def _bch(value, poly, bits):
    v = value << bits
    plen = poly.bit_length()
    while v.bit_length() >= plen:
        v ^= poly << (v.bit_length() - plen)
    return (value << bits) | v


def _matrix(version, words, mask):
    size = 17 + 4 * version
    m = [[None] * size for _ in range(size)]

    def finder(r, c):
        for i in range(-1, 8):
            for j in range(-1, 8):
                if 0 <= r + i < size and 0 <= c + j < size:
                    on = (0 <= i <= 6 and j in (0, 6)) or (0 <= j <= 6 and i in (0, 6)) or (2 <= i <= 4 and 2 <= j <= 4)
                    m[r + i][c + j] = 1 if on else 0
    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)
    for i in range(8, size - 8):
        m[6][i] = m[i][6] = 1 if i % 2 == 0 else 0
    pos = _ALIGN[version]
    last = pos[-1] if pos else 0
    for r in pos:
        for c in pos:
            if (r, c) in ((6, 6), (6, last), (last, 6)):     # these would overlap a finder pattern
                continue
            for i in range(-2, 3):
                for j in range(-2, 3):
                    m[r + i][c + j] = 1 if max(abs(i), abs(j)) != 1 else 0
    m[size - 8][8] = 1                                   # dark module
    reserved = set()
    for i in range(9):
        reserved |= {(8, i), (i, 8)}
    for i in range(8):
        reserved |= {(8, size - 1 - i), (size - 1 - i, 8)}
    if version >= 7:
        for i in range(6):
            for j in range(3):
                reserved |= {(i, size - 11 + j), (size - 11 + j, i)}
    for r, c in reserved:
        if m[r][c] is None:
            m[r][c] = 0
    func = [[m[r][c] is not None for c in range(size)] for r in range(size)]
    bits = []
    for w in words:
        bits += [(w >> (7 - i)) & 1 for i in range(8)]
    bits += [0] * _REMAINDER[version]
    k, col, up = 0, size - 1, True
    while col > 0:
        if col == 6:
            col -= 1
        for i in range(size):
            r = size - 1 - i if up else i
            for c in (col, col - 1):
                if not func[r][c]:
                    b = bits[k] if k < len(bits) else 0
                    k += 1
                    flip = [(r + c) % 2 == 0, r % 2 == 0, c % 3 == 0, (r + c) % 3 == 0,
                            (r // 2 + c // 3) % 2 == 0, (r * c) % 2 + (r * c) % 3 == 0,
                            ((r * c) % 2 + (r * c) % 3) % 2 == 0, ((r + c) % 2 + (r * c) % 3) % 2 == 0][mask]
                    m[r][c] = b ^ (1 if flip else 0)
        col -= 2
        up = not up
    fmt = _bch((0b01 << 3) | mask, 0x537, 10) ^ 0x5412
    for i in range(15):
        bit = (fmt >> i) & 1
        if i < 6:
            m[i][8] = bit
        elif i < 8:
            m[i + 1][8] = bit
        else:
            m[size - 15 + i][8] = bit
        if i < 8:
            m[8][size - 1 - i] = bit
        elif i < 9:
            m[8][15 - i] = bit
        else:
            m[8][14 - i] = bit
    if version >= 7:
        v = _bch(version, 0x1F25, 12)
        for i in range(18):
            bit = (v >> i) & 1
            m[i // 3][size - 11 + i % 3] = bit
            m[size - 11 + i % 3][i // 3] = bit
    return m


def _penalty(m):
    n, score = len(m), 0
    for grid in (m, list(map(list, zip(*m)))):
        for row in grid:
            run = 1
            for i in range(1, n):
                if row[i] == row[i - 1]:
                    run += 1
                else:
                    score += run - 2 if run >= 5 else 0
                    run = 1
            score += run - 2 if run >= 5 else 0
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark = sum(map(sum, m)) * 100 // (n * n)
    return score + abs(dark - 50) // 5 * 10


def qr_matrix(text: str):
    data = text.encode()
    for version in range(1, 11):
        _, groups = _EC_L[version]
        cap = sum(b * d for b, d in groups) - (3 if version >= 10 else 2)
        if len(data) <= cap:
            break
    else:
        raise ValueError("text too long for this QR generator (max 271 bytes)")
    words = _codewords(data, version)
    return min((_matrix(version, words, k) for k in range(8)), key=_penalty)


def qr_svg(text: str, scale=6, border=4) -> str:
    m = qr_matrix(text)
    n = len(m) + 2 * border
    rects = "".join(f'<rect x="{c + border}" y="{r + border}" width="1" height="1"/>'
                    for r, row in enumerate(m) for c, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{n * scale}" '
            f'height="{n * scale}" shape-rendering="crispEdges"><rect width="{n}" height="{n}" fill="#fff"/>'
            f'<g fill="#000">{rects}</g></svg>')
