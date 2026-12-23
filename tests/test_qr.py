"""QR-код страницы для телефона: код читается обратно по правилам стандарта, а не нашим же кодом."""

import re

import pytest

from webapp import qr

# Маски — выписаны из ISO/IEC 18004 заново: ошибка в webapp/qr.py не должна повториться и здесь
MASKS = [
    lambda i, j: (i + j) % 2, lambda i, j: i % 2, lambda i, j: j % 3, lambda i, j: (i + j) % 3,
    lambda i, j: (i // 2 + j // 3) % 2, lambda i, j: (i * j) % 2 + (i * j) % 3,
    lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2, lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2,
]
# Уровень M: версия → (блоков, байт в блоке всего, из них данных)
BLOCKS = {1: (1, 26, 16), 2: (1, 44, 28), 3: (1, 70, 44), 4: (2, 50, 32), 5: (2, 67, 43), 6: (4, 43, 27)}
# Готовые 15 бит сведений о формате для уровня M и масок 0–7 (таблица C.1 стандарта)
FORMATS = ["101010000010010", "101000100100101", "101111001111100", "101101101001011",
           "100010111111001", "100000011001110", "100111110010111", "100101010100000"]


def _gf_mul(a: int, b: int) -> int:
    out = 0
    while b:
        if b & 1:
            out ^= a
        a, b = a << 1, b >> 1
        if a & 0x100:
            a ^= 0x11D
    return out


def _syndromes_are_zero(block: list[int], ec: int) -> bool:
    """Блок без ошибок делится на порождающий многочлен: все синдромы равны нулю."""
    root = 1
    for _ in range(ec):
        value = 0
        for byte in block:
            value = _gf_mul(value, root) ^ byte
        if value:
            return False
        root = _gf_mul(root, 2)
    return True


def _function_modules(n: int, version: int) -> set[tuple[int, int]]:
    out = {(r, c) for r in range(9) for c in range(9)}
    out |= {(r, c) for r in range(9) for c in range(n - 8, n)} | {(r, c) for r in range(n - 8, n) for c in range(9)}
    out |= {(6, i) for i in range(n)} | {(i, 6) for i in range(n)}
    if version > 1:
        out |= {(r, c) for r in range(n - 9, n - 4) for c in range(n - 9, n - 4)}
    return out


def read(grid: list[list[int]]) -> str:
    """Читает код так, как это делает камера (без исправления ошибок: их быть не должно)."""
    n = len(grid)
    version = (n - 17) // 4
    fmt = "".join(str(grid[8][c]) for c in (0, 1, 2, 3, 4, 5, 7, 8)) + "".join(
        str(grid[r][8]) for r in (7, 5, 4, 3, 2, 1, 0))
    copy = "".join(str(grid[n - 1 - i][8]) for i in range(7)) + "".join(str(grid[8][n - 8 + i]) for i in range(8))
    assert fmt == copy and grid[n - 8][8] == 1
    mask = MASKS[FORMATS.index(fmt)]
    taken = _function_modules(n, version)
    bits, col, up = [], n - 1, True
    while col > 0:
        if col == 6:
            col = 5
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for c in (col, col - 1):
                if (r, c) not in taken:
                    bits.append(grid[r][c] ^ (mask(r, c) == 0))
        col, up = col - 2, not up
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits) // 8 * 8, 8)]
    count, total, data = BLOCKS[version]
    assert len(words) == count * total
    blocks = [words[b:count * data:count] + words[count * data + b::count] for b in range(count)]
    assert all(_syndromes_are_zero(b, total - data) for b in blocks)
    stream = "".join(f"{w:08b}" for b in blocks for w in b[:data])
    assert stream[:4] == "0100"
    length = int(stream[4:12], 2)
    return bytes(int(stream[12 + i * 8:20 + i * 8], 2) for i in range(length)).decode("utf-8")


@pytest.mark.parametrize("text", [
    "http://192.168.1.5:8021/p/abcdefghijklmnopqrstuv",
    "http://192.168.100.100:8040/p/_-9ZyXwVuTsRqPoNmLkJi",
    "a", "Привет", "x" * 14, "x" * 15, "y" * 26, "y" * 42, "z" * 43, "z" * 62, "w" * 84, "w" * 85, "q" * 106,
])
def test_code_reads_back(text):
    grid = qr.matrix(text)
    assert len(grid) == len(grid[0]) and read(grid) == text


def test_every_mask_is_readable(monkeypatch):
    """Маску выбирает оценка узора; читаться код обязан с любой."""
    seen = set()
    for wanted in range(8):
        scores = iter(range(8))
        monkeypatch.setattr(qr, "_penalty", lambda grid, w=wanted, s=scores: 0 if next(s) == w else 1)
        grid = qr.matrix("http://10.0.0.7:8021/p/key")
        assert read(grid) == "http://10.0.0.7:8021/p/key"
        seen.add(tuple(map(tuple, grid)))
    assert len(seen) == 8


def test_too_long_text_is_refused():
    with pytest.raises(ValueError, match="106"):
        qr.matrix("x" * 107)


def test_svg_path_draws_the_same_cells():
    text = "http://192.168.1.5:8021/p/abcdefghijklmnopqrstuv"
    size, path = qr.svg_path(text)
    grid = qr.matrix(text)
    assert size == len(grid) + 8  # белые поля в четыре клетки — без них камера код не найдёт
    drawn = set()
    for x, y, w, back in re.findall(r"M(\d+) (\d+)h(\d+)v1h-(\d+)z", path):
        assert w == back
        drawn |= {(int(y) - 4, int(x) - 4 + i) for i in range(int(w))}
    assert drawn == {(r, c) for r, row in enumerate(grid) for c, dark in enumerate(row) if dark}
