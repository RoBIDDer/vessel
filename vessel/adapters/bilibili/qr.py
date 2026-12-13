"""Byte-mode QR symbols, versions 1 through 10, error correction level L."""

from itertools import groupby, product


# Per version: ECC codewords per block, data codewords in each block, alignment centers.
_LAYOUT = (
    (7, (19,), ()),
    (10, (34,), (6, 18)),
    (15, (55,), (6, 22)),
    (20, (80,), (6, 26)),
    (26, (108,), (6, 30)),
    (18, (68, 68), (6, 34)),
    (20, (78, 78), (6, 22, 38)),
    (24, (97, 97), (6, 24, 42)),
    (30, (116, 116), (6, 26, 46)),
    (18, (68, 68, 69, 69), (6, 28, 50)),
)

Matrix = list[list[bool]]


def _multiply(a: int, b: int) -> int:
    value = 0
    while b:
        if b & 1:
            value ^= a
        a <<= 1
        if a & 0x100:
            a ^= 0x11D
        b >>= 1
    return value


def _parity(block: bytes, degree: int) -> bytes:
    # Build the generator with roots alpha^0 through alpha^(degree-1).
    generator = [1]
    root = 1
    for _ in range(degree):
        generator.append(0)
        for i in range(len(generator) - 1, 0, -1):
            generator[i] ^= _multiply(generator[i - 1], root)
        root = _multiply(root, 2)
    remainder = [0] * degree
    for byte in block:
        factor = byte ^ remainder.pop(0)
        remainder.append(0)
        for i, coefficient in enumerate(generator[1:]):
            remainder[i] ^= _multiply(factor, coefficient)
    return bytes(remainder)


def _codewords(data: bytes, version: int) -> bytes:
    degree, lengths, _ = _LAYOUT[version - 1]
    count_bits = 8 if version < 10 else 16
    # Mode, byte count, payload and four zero terminator bits end on a byte boundary.
    header = (4 << count_bits) | len(data)
    packed = ((header << (8 * len(data))) | int.from_bytes(data, "big")) << 4
    payload = packed.to_bytes(len(data) + count_bits // 8 + 1, "big")
    padding = sum(lengths) - len(payload)
    payload += (b"\xec\x11" * ((padding + 1) // 2))[:padding]
    blocks = []
    offset = 0
    for length in lengths:
        blocks.append(payload[offset:offset + length])
        offset += length
    parity = [_parity(block, degree) for block in blocks]
    return bytes(block[i] for group in (blocks, parity) for i in range(max(map(len, group)))
                 for block in group if i < len(block))


def _bch(value: int, polynomial: int) -> int:
    shifted = value << (polynomial.bit_length() - 1)
    remainder = shifted
    while remainder.bit_length() >= polynomial.bit_length():
        remainder ^= polynomial << (remainder.bit_length() - polynomial.bit_length())
    return shifted | remainder


def _format(matrix: Matrix, mask: int) -> None:
    size = len(matrix)
    bits = _bch(0b01000 | mask, 0x537) ^ 0x5412
    first = ([(i, 8) for i in range(6)] + [(7, 8), (8, 8), (8, 7)]
             + [(8, i) for i in range(5, -1, -1)])
    second = [(8, size - i) for i in range(1, 9)] + [(i, 8) for i in range(size - 7, size)]
    for positions in (first, second):
        for i, (row, col) in enumerate(positions):
            matrix[row][col] = bool(bits & (1 << i))
    matrix[size - 8][8] = True


def _template(version: int) -> tuple[Matrix, Matrix]:
    size = 17 + 4 * version
    matrix = [[False] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def place(row: int, col: int, dark: bool) -> None:
        matrix[row][col] = dark
        reserved[row][col] = True

    for i in range(size):
        place(6, i, i % 2 == 0)
        place(i, 6, i % 2 == 0)
    finders = ((3, 3), (3, size - 4), (size - 4, 3))
    for row, col in finders:
        for y, x in product(range(-4, 5), repeat=2):
            if 0 <= row + y < size and 0 <= col + x < size:
                place(row + y, col + x, max(abs(y), abs(x)) not in (2, 4))
    for row, col in product(_LAYOUT[version - 1][2], repeat=2):
        if (row, col) in ((6, 6), (6, size - 7), (size - 7, 6)):
            continue
        for y, x in product(range(-2, 3), repeat=2):
            place(row + y, col + x, max(abs(y), abs(x)) != 1)
    for i in range(9):
        reserved[i][8] = reserved[8][i] = True
    for i in range(size - 8, size):
        reserved[i][8] = reserved[8][i] = True
    if version >= 7:
        bits = _bch(version, 0x1F25)
        for i in range(18):
            a, b = size - 11 + i % 3, i // 3
            place(a, b, bool(bits & (1 << i)))
            place(b, a, bool(bits & (1 << i)))
    return matrix, reserved


def _masked(mask: int, row: int, col: int) -> bool:
    p = row * col
    return (
        (row + col) % 2, row % 2, col % 3, (row + col) % 3,
        (row // 2 + col // 3) % 2, p % 2 + p % 3,
        (p % 2 + p % 3) % 2, ((row + col) % 2 + p % 3) % 2,
    )[mask] == 0


def _penalty(matrix: Matrix) -> int:
    size = len(matrix)
    dark = sum(map(sum, matrix))
    score = 10 * (abs(20 * dark - 10 * size * size) // (size * size))
    for row, col in product(range(1, size), repeat=2):
        if matrix[row][col] == matrix[row - 1][col] == matrix[row][col - 1] == matrix[row - 1][col - 1]:
            score += 3
    for line in [*matrix, *zip(*matrix)]:
        runs = [len(list(run)) for _, run in groupby(line)]
        score += sum(length - 2 for length in runs if length >= 5)
        # Include the light border when testing for finder-like 1:1:3:1:1 runs.
        if line[0]:
            runs.insert(0, 0)
        if line[-1]:
            runs.append(0)
        runs[0] += size
        runs[-1] += size
        for i in range(1, len(runs) - 5, 2):
            unit = runs[i]
            if runs[i:i + 5] == [unit, unit, 3 * unit, unit, unit]:
                before, after = runs[i - 1], runs[i + 5]
                score += 40 * ((before >= 4 * unit and after >= unit) + (after >= 4 * unit and before >= unit))
    return score


def encode_qr(text: str) -> Matrix:
    data = text.encode("utf-8")
    if not 1 <= len(data) <= 271:
        raise ValueError("QR payload must be 1 to 271 UTF-8 bytes")
    version = next(v for v, (_, lengths, _) in enumerate(_LAYOUT, 1)
                   if len(data) + (2 if v < 10 else 3) <= sum(lengths))
    words = _codewords(data, version)
    template, reserved = _template(version)
    size = len(template)
    cells: list[tuple[int, int, bool]] = []
    # Traverse two columns at a time, skipping the vertical timing line.
    right, upward = size - 1, True
    while right > 0:
        if right == 6:
            right -= 1
        for row in (reversed(range(size)) if upward else range(size)):
            for col in (right, right - 1):
                if reserved[row][col]:
                    continue
                index, shift = divmod(len(cells), 8)
                bit = index < len(words) and bool(words[index] & (0x80 >> shift))
                cells.append((row, col, bit))
        right -= 2
        upward = not upward

    def symbol(mask: int) -> Matrix:
        matrix = [line.copy() for line in template]
        _format(matrix, mask)
        for row, col, bit in cells:
            matrix[row][col] = bit ^ _masked(mask, row, col)
        return matrix

    return min((symbol(mask) for mask in range(8)), key=_penalty)


def render_terminal(text: str, *, quiet_zone: int = 2) -> str:
    if quiet_zone < 0:
        raise ValueError("Invalid QR quiet zone")
    matrix = encode_qr(text)
    margin = [False] * quiet_zone
    white = [False] * (len(matrix) + 2 * quiet_zone)
    rows = [white] * quiet_zone + [margin + row + margin for row in matrix] + [white] * (quiet_zone + 1)
    # A dark terminal supplies the ink. Draw the light modules with the foreground.
    return "\n".join("".join("█▀▄ "[2 * upper + lower] for upper, lower in zip(top, bottom))
                     for top, bottom in zip(rows[::2], rows[1::2]))
