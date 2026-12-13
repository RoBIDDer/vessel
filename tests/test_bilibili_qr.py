"""Independent matrix readback and parity checks without a QR library."""

from __future__ import annotations

from itertools import product

import pytest

from vessel.adapters.bilibili.qr import encode_qr, render_terminal


# Level L format strings, including the fixed format XOR.
FORMATS = (0x77C4, 0x72F3, 0x7DAA, 0x789D, 0x662F, 0x6318, 0x6C41, 0x6976)
CAPACITIES = (17, 32, 53, 78, 106, 134, 154, 192, 230, 271)


def read_words(matrix: list[list[bool]], version: int) -> bytes:
    n = len(matrix)
    bits = matrix[8][-1:-9:-1] + [row[8] for row in matrix[-7:]]
    fmt = sum(bit << i for i, bit in enumerate(bits))
    mask = FORMATS.index(fmt)
    other = [row[8] for row in matrix[:6]] + [matrix[7][8], matrix[8][8], matrix[8][7]] + matrix[8][5::-1]
    assert bits == other
    centers = [] if version == 1 else [6, n - 7]
    if version >= 7:
        centers.insert(1, (n - 1) // 2)
        info = [matrix[i // 3][n - 11 + i % 3] for i in range(18)]
        assert info == [matrix[n - 11 + i % 3][i // 3] for i in range(18)]
        assert sum(bit << i for i, bit in enumerate(info)) == (0x07C94, 0x085BC, 0x09A99, 0x0A4D3)[version - 7]
    symbols = set()
    for y, x in product(centers, repeat=2):
        if (y, x) in {(6, 6), (6, n - 7), (n - 7, 6)}:
            continue
        for dy, dx in product(range(-2, 3), repeat=2):
            assert matrix[y + dy][x + dx] == (max(abs(dy), abs(dx)) in (0, 2))
            symbols.add((y + dy, x + dx))
    stream = []
    columns = [i for i in reversed(range(n)) if i != 6]
    for k in range(0, len(columns), 2):
        for i in range(n):
            y = i if k % 4 else n - 1 - i
            for x in columns[k:k + 2]:
                if (x == 6 or y == 6 or (x, y) in symbols or (x < 9 and y < 9)
                        or (x >= n - 8 and y < 9) or (y >= n - 8 and x < 9)
                        or (version >= 7 and ((x < 6 and y >= n - 11) or (y < 6 and x >= n - 11)))):
                    continue
                invert = ((x + y) % 2 == 0, y % 2 == 0, x % 3 == 0, (x + y) % 3 == 0,
                          (x // 3 + y // 2) % 2 == 0, x * y % 6 == 0,
                          (x * y % 2 + x * y % 3) % 2 == 0, (x * y % 3 + x + y) % 2 == 0)
                stream.append(int(matrix[y][x] != invert[mask]))
    extra = 7 if 2 <= version <= 6 else 0
    assert len(stream) % 8 == extra and not any(stream[len(stream) - extra:])
    return bytes(sum(bit << (7 - j) for j, bit in enumerate(stream[i:i + 8]))
                 for i in range(0, len(stream) - extra, 8))


def verify_blocks(words: bytes, version: int, payload: bytes) -> None:
    parity = (7, 10, 15, 20, 26, 18, 20, 24, 30, 18)[version - 1]
    count = 1 if version <= 5 else 2 if version <= 9 else 4
    size = CAPACITIES[version - 1] + (2 if version < 10 else 3)
    assert len(words) == size + parity * count
    short, extra = divmod(size, count)
    blocks = [words[i:short * count:count] for i in range(count)]
    for i in range(extra):
        blocks[count - extra + i] += bytes([words[short * count + i]])
    data = b"".join(blocks)
    bits = "".join(f"{byte:08b}" for byte in data)
    header = "0100" + format(len(payload), "08b" if version < 10 else "016b")
    assert bits.startswith(header + "".join(f"{byte:08b}" for byte in payload) + "0000")
    # A valid RS block evaluates to zero at every prescribed power of alpha.
    for i, block in enumerate(blocks):
        for power in range(parity):
            value = 0
            for byte in block + words[size + i::count]:
                for _ in range(power):
                    value = (value << 1) ^ (0x11D if value >= 128 else 0)
                value ^= byte
            assert value == 0


@pytest.mark.parametrize("length", [*CAPACITIES, 145, 155, 231])
def test_all_versions_layout_mask_payload_and_parity(length: int) -> None:
    text = "https://qr.example.invalid/login?key=".ljust(length, "a")[:length]
    version = next(i for i, size in enumerate(CAPACITIES, 1) if length <= size)
    matrix = encode_qr(text)
    n = 17 + 4 * version
    assert len(matrix) == n and all(len(row) == n for row in matrix)
    assert all(type(bit) is bool for row in matrix for bit in row)
    for y, x in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dy, dx in product(range(7), repeat=2):
            assert matrix[y + dy][x + dx] == (max(abs(3 - dy), abs(3 - dx)) != 2)
    for i in range(8, n - 8):
        assert matrix[6][i] == matrix[i][6] == (i % 2 == 0)
    assert matrix[n - 8][8]
    assert not any(matrix[7][:8]) and not any(row[7] for row in matrix[:8])
    verify_blocks(read_words(matrix, version), version, text.encode())


@pytest.mark.parametrize("value", ["", "a" * 272, "\u2603" * 91])
def test_invalid_byte_length(value: str) -> None:
    with pytest.raises(ValueError):
        encode_qr(value)


@pytest.mark.parametrize("margin", [2, 4])
def test_terminal_on_dark_background_and_multibyte_byte_mode(margin: int) -> None:
    text = "https://q.invalid/\u2603"
    matrix = encode_qr(text)
    verify_blocks(read_words(matrix, 2), 2, text.encode())
    rendered = render_terminal(text) if margin == 2 else render_terminal(text, quiet_zone=margin)
    lines = rendered.splitlines()
    width = len(matrix) + 2 * margin
    assert len(lines) == (width + 1) // 2 and all(len(line) == width for line in lines)
    for y, x in product(range(width + 1), range(width)):
        symbol = lines[y // 2][x]
        assert symbol in " ▀▄█"
        dark = symbol in (" ▄" if y % 2 == 0 else " ▀")
        inside = margin <= x < width - margin and margin <= y < width - margin
        assert dark == (inside and matrix[y - margin][x - margin])
