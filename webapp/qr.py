"""QR-код для ссылки на страницу телефона: без сторонних библиотек и без интернета.

Только то, что нужно короткой ссылке: байтовый режим, уровень исправления ошибок M, версии 1–6
(до 106 байт). Стандарт — ISO/IEC 18004; проверку обратным чтением делает tests/test_qr.py.
"""

from __future__ import annotations

# Версия → (байт исправления ошибок на блок, блоков, байт данных в блоке) для уровня M
_VERSIONS = {1: (10, 1, 16), 2: (16, 1, 28), 3: (26, 1, 44), 4: (18, 2, 32), 5: (24, 2, 43), 6: (16, 4, 27)}
MAX_BYTES = 106

_MASKS = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: r * c % 2 + r * c % 3 == 0,
    lambda r, c: (r * c % 2 + r * c % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + r * c % 3) % 2 == 0,
)


def _tables() -> tuple[list[int], list[int]]:
    exp, log = [0] * 512, [0] * 256
    x = 1
    for i in range(255):
        exp[i] = exp[i + 255] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    return exp, log


_EXP, _LOG = _tables()


def _error_bytes(data: list[int], count: int) -> list[int]:
    """Байты исправления ошибок (Рид — Соломон) для одного блока."""
    gen = [1]
    for i in range(count):
        # Умножаем многочлен на (x + α^i)
        nxt = gen + [0]
        for j, g in enumerate(gen):
            if g:
                nxt[j + 1] ^= _EXP[_LOG[g] + i]
        gen = nxt
    rest = data + [0] * count
    for i in range(len(data)):
        lead = rest[i]
        if lead:
            for j, g in enumerate(gen):
                if g:
                    rest[i + j] ^= _EXP[_LOG[g] + _LOG[lead]]
    return rest[len(data):]


def _codewords(text: bytes) -> tuple[int, list[int]]:
    """(версия, все байты кода в порядке записи)."""
    version = next((v for v, (_ec, blocks, size) in _VERSIONS.items() if len(text) + 2 <= blocks * size), 0)
    if not version:
        raise ValueError(f"для QR-кода не больше {MAX_BYTES} байт, а здесь {len(text)}")
    ec, blocks, size = _VERSIONS[version]
    room = blocks * size
    bits = "0100" + f"{len(text):08b}" + "".join(f"{b:08b}" for b in text)
    bits += "0" * min(4, room * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(room - len(data))]
    parts = [data[i * size:(i + 1) * size] for i in range(blocks)]
    errors = [_error_bytes(p, ec) for p in parts]
    out = [p[i] for i in range(size) for p in parts] + [e[i] for i in range(ec) for e in errors]
    return version, out


def _format_bits(mask: int) -> int:
    """15 бит про уровень M (00) и номер маски — с собственной защитой от ошибок."""
    value = mask << 10
    for shift in range(4, -1, -1):
        if value >> (shift + 10) & 1:
            value ^= 0x537 << shift
    return (mask << 10 | value) ^ 0x5412


def _frame(version: int) -> tuple[list[list[int]], list[list[bool]]]:
    """Неизменные узоры кода: (клетки, какие из них заняты узорами и служебными полями)."""
    n = version * 4 + 17
    grid = [[0] * n for _ in range(n)]
    used = [[False] * n for _ in range(n)]

    def put(r: int, c: int, dark: bool) -> None:
        if 0 <= r < n and 0 <= c < n:
            grid[r][c], used[r][c] = int(dark), True

    for top, left in ((0, 0), (0, n - 7), (n - 7, 0)):  # три больших квадрата с белой каймой
        for r in range(-1, 8):
            for c in range(-1, 8):
                ring = max(abs(r - 3), abs(c - 3))
                put(top + r, left + c, ring in (0, 1, 3))
    for i in range(8, n - 8):  # пунктирные линии
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    if version > 1:  # малый квадрат в четвёртом углу
        for r in range(-2, 3):
            for c in range(-2, 3):
                put(n - 7 + r, n - 7 + c, max(abs(r), abs(c)) != 1)
    for i in range(9):  # место под сведения о маске
        if not used[8][i]:
            put(8, i, False)
        if not used[i][8]:
            put(i, 8, False)
    for i in range(8):
        put(8, n - 1 - i, False)
        put(n - 1 - i, 8, False)
    put(n - 8, 8, True)
    return grid, used


def _write_format(grid: list[list[int]], mask: int) -> None:
    n, bits = len(grid), _format_bits(mask)
    first = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8),
             (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    second = [(n - 1 - i, 8) for i in range(7)] + [(8, n - 8 + i) for i in range(8)]
    for i in range(15):
        bit = bits >> (14 - i) & 1
        for r, c in (first[i], second[i]):
            grid[r][c] = bit


def _path(n: int) -> list[tuple[int, int]]:
    """Порядок заполнения: парами столбцов справа налево, змейкой вверх и вниз."""
    out, up, col = [], True, n - 1
    while col > 0:
        if col == 6:  # столбец пунктирной линии пропускается
            col -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            out += [(r, col), (r, col - 1)]
        up, col = not up, col - 2
    return out


def _penalty(grid: list[list[int]]) -> int:
    """Насколько узор неудобен для камеры: меньше — лучше."""
    n, score = len(grid), 0
    lines = ["".join(map(str, row)) for row in grid] + ["".join(map(str, col)) for col in zip(*grid, strict=True)]
    for line in lines:
        run = 1
        for i in range(1, n + 1):
            if i < n and line[i] == line[i - 1]:
                run += 1
            else:
                score += run - 2 if run >= 5 else 0
                run = 1
        for pattern in ("10111010000", "00001011101"):
            at = line.find(pattern)
            while at >= 0:
                score += 40
                at = line.find(pattern, at + 1)
    for r in range(n - 1):
        for c in range(n - 1):
            if grid[r][c] == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    dark = sum(map(sum, grid)) * 100 / (n * n)
    return score + int(abs(dark - 50) // 5) * 10


def matrix(text: str) -> list[list[int]]:
    """Клетки кода без белых полей: 1 — тёмная, 0 — светлая."""
    version, words = _codewords(text.encode("utf-8"))
    base, used = _frame(version)
    cells = [(r, c) for r, c in _path(len(base)) if not used[r][c]]
    bits = [w >> (7 - i) & 1 for w in words for i in range(8)]
    bits += [0] * (len(cells) - len(bits))
    best = None
    for number, mask in enumerate(_MASKS):
        grid = [row[:] for row in base]
        for (r, c), bit in zip(cells, bits, strict=True):
            grid[r][c] = bit ^ int(mask(r, c))
        _write_format(grid, number)
        score = _penalty(grid)
        if best is None or score < best[0]:
            best = score, grid
    return best[1]


def svg_path(text: str, quiet: int = 4) -> tuple[int, str]:
    """(сторона в клетках вместе с белыми полями, контур тёмных клеток для <path d="…">)."""
    grid = matrix(text)
    parts = []
    for r, row in enumerate(grid):
        c = 0
        while c < len(row):
            if row[c]:
                start = c
                while c < len(row) and row[c]:
                    c += 1
                parts.append(f"M{start + quiet} {r + quiet}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    return len(grid) + quiet * 2, "".join(parts)
