"""
Gerador QR Code ISO/IEC 18004 em Python Puro (Zero Dependências Externas)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Implementa geração completa de matriz QR Code (Byte Mode, Versões 1 a 6,
Correção de Erros Nível M e L com Reed-Solomon GF(256), seleção automática
de máscara pelas 4 regras de penalidade ISO 18004) e renderização direta em SVG.
"""

from typing import List, Tuple

# =====================================================================
# ARITMÉTICA DE CORPO FINITO GF(256) (POLINÔMIO PRIMITIVO 0x11D)
# =====================================================================
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256

_val = 1
for _i in range(255):
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
    _val <<= 1
    if _val & 0x100:
        _val ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        # Multiplica poly por (x - alpha^i) == (x + alpha^i) em GF(256)
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, factor)
        poly = nxt
    return poly


def _rs_encode(data: List[int], ec_count: int) -> List[int]:
    gen = _rs_generator_poly(ec_count)
    msg = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = msg[i]
        if coef != 0:
            for j in range(1, len(gen)):
                msg[i + j] ^= _gf_mul(gen[j], coef)
    return msg[len(data):]


# =====================================================================
# TABELAS ISO/IEC 18004 (VERSÕES 1-6, NÍVEL M E FALLBACK NÍVEL L)
# Formato: (version, ec_level_bits, total_data_cw, ec_per_block, blocks_list, alignment_centers)
# ec_level_bits: M = 0b00 (0), L = 0b01 (1)
# =====================================================================
_QR_SPECS = [
    # Nível M (15% correção — ideal para leitura rápida em tablets)
    (1, 0b00, 16, 10, [16], []),
    (2, 0b00, 28, 16, [28], [6, 18]),
    (3, 0b00, 44, 26, [44], [6, 22]),
    (4, 0b00, 64, 18, [32, 32], [6, 26]),
    (5, 0b00, 86, 24, [43, 43], [6, 30]),
    (6, 0b00, 108, 16, [27, 27, 27, 27], [6, 34]),
    # Nível L (7% correção — fallback para URLs mais longas até 134 bytes)
    (6, 0b01, 136, 18, [68, 68], [6, 34]),
]


def _selecionar_spec(tamanho_bytes: int):
    # Em Byte mode v1-v6: 4 bits modo + 8 bits len + 8*n dados => precisa de ceil((12 + 8*n)/8) = n + 2 bytes
    for spec in _QR_SPECS:
        total_data_cw = spec[2]
        if tamanho_bytes <= total_data_cw - 2:
            return spec
    raise ValueError(f"Texto muito longo para QR Code offline ({tamanho_bytes} bytes; máximo 134 bytes).")


def _codificar_dados(payload: bytes, total_data_cw: int) -> List[int]:
    bits: List[int] = []

    def add_bits(value: int, length: int):
        for shift in range(length - 1, -1, -1):
            bits.append((value >> shift) & 1)

    # Modo Byte = 0100, contagem em 8 bits (v1-v9)
    add_bits(0b0100, 4)
    add_bits(len(payload), 8)
    for b in payload:
        add_bits(b, 8)

    max_bits = total_data_cw * 8
    # Terminador (até 4 zeros)
    term_len = min(4, max_bits - len(bits))
    add_bits(0, term_len)

    # Alinha ao limite de byte
    while len(bits) % 8 != 0:
        bits.append(0)

    # Converte bits para bytes
    codewords = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for j in range(8):
            byte_val = (byte_val << 1) | bits[i + j]
        codewords.append(byte_val)

    # Padding padrão ISO 18004 (0xEC, 0x11)
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    return codewords


def _intercalar_blocos(data_cw: List[int], blocks_list: List[int], ec_per_block: int) -> List[int]:
    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    offset = 0
    for blk_len in blocks_list:
        blk = data_cw[offset:offset + blk_len]
        offset += blk_len
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_per_block))

    resultado: List[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                resultado.append(blk[i])
    for i in range(ec_per_block):
        for ec in ec_blocks:
            resultado.append(ec[i])
    return resultado


def _calcular_format_bits(ec_level_bits: int, mask_id: int) -> int:
    data = (ec_level_bits << 3) | mask_id
    rem = data << 10
    gen = 0b10100110111  # Polinômio BCH(15, 5)
    for bit in range(14, 9, -1):
        if (rem >> bit) & 1:
            rem ^= gen << (bit - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _aplicar_mascara(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _escrever_format_info(matrix: List[List[int]], ec_level_bits: int, mask_id: int) -> None:
    size = len(matrix)
    fmt = _calcular_format_bits(ec_level_bits, mask_id)

    def bit(idx: int) -> int:
        return (fmt >> idx) & 1

    # Cópia 1 (ao redor do finder superior esquerdo)
    for i in range(6):
        matrix[8][i] = bit(14 - i)
    matrix[8][7] = bit(8)
    matrix[8][8] = bit(7)
    matrix[7][8] = bit(6)
    for i in range(6):
        matrix[5 - i][8] = bit(5 - i)

    # Cópia 2 (finder inferior esquerdo e superior direito)
    for i in range(7):
        matrix[size - 1 - i][8] = bit(14 - i)
    for i in range(8):
        matrix[8][size - 8 + i] = bit(7 - i)


def _calcular_penalidade(matrix: List[List[int]]) -> int:
    size = len(matrix)
    penalty = 0

    # Regra 1: 5 ou mais módulos consecutivos da mesma cor
    for r in range(size):
        run_color = matrix[r][0]
        run_len = 1
        for c in range(1, size):
            if matrix[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = matrix[r][c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    for c in range(size):
        run_color = matrix[0][c]
        run_len = 1
        for r in range(1, size):
            if matrix[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = matrix[r][c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    # Regra 2: blocos 2x2 da mesma cor
    for r in range(size - 1):
        for c in range(size - 1):
            v = matrix[r][c]
            if v == matrix[r][c + 1] == matrix[r + 1][c] == matrix[r + 1][c + 1]:
                penalty += 3

    # Regra 3: padrões semelhantes ao finder (1:1:3:1:1 + 4 brancos)
    p1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    p2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for r in range(size):
        row = matrix[r]
        for c in range(size - 10):
            seg = row[c:c + 11]
            if seg == p1 or seg == p2:
                penalty += 40
    for c in range(size):
        col = [matrix[r][c] for r in range(size)]
        for r in range(size - 10):
            seg = col[r:r + 11]
            if seg == p1 or seg == p2:
                penalty += 40

    # Regra 4: proporção de módulos escuros vs 50%
    dark = sum(sum(row) for row in matrix)
    total = size * size
    percent = (dark * 100) / total
    k = int(abs(percent - 50) // 5)
    penalty += k * 10
    return penalty


def gerar_matriz_qrcode(texto: str) -> List[List[int]]:
    """Gera a matriz binária (0=branco, 1=preto) ISO 18004 para o texto fornecido."""
    payload = (texto or "").encode("utf-8")
    version, ec_level_bits, total_data_cw, ec_per_block, blocks_list, align_centers = _selecionar_spec(len(payload))
    size = 17 + 4 * version

    data_cw = _codificar_dados(payload, total_data_cw)
    final_cw = _intercalar_blocos(data_cw, blocks_list, ec_per_block)

    # Bits finais
    bitstream: List[int] = []
    for cw in final_cw:
        for shift in range(7, -1, -1):
            bitstream.append((cw >> shift) & 1)

    matrix = [[0] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int):
        if 0 <= r < size and 0 <= c < size:
            matrix[r][c] = val
            is_func[r][c] = True

    # 1. Padrões Finder 7x7 + separadores brancos
    def place_finder(top: int, left: int):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = (0 <= dr <= 6 and 0 <= dc <= 6) and (dr in (0, 6) or dc in (0, 6))
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, 1 if (in_outer or in_inner) else 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # 2. Padrões de Alinhamento 5x5
    for cr in align_centers:
        for cc in align_centers:
            if is_func[cr][cc]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (max(abs(dr), abs(dc)) in (0, 2)) else 0
                    set_func(cr + dr, cc + dc, val)

    # 3. Padrões de Timing (linha 6 e coluna 6)
    for i in range(8, size - 8):
        bit_val = 1 if i % 2 == 0 else 0
        if not is_func[6][i]:
            set_func(6, i, bit_val)
        if not is_func[i][6]:
            set_func(i, 6, bit_val)

    # 4. Módulo escuro fixo
    set_func(4 * version + 9, 8, 1)

    # 5. Reserva áreas de informação de formato
    for i in range(9):
        if not is_func[8][i]:
            is_func[8][i] = True
        if not is_func[i][8]:
            is_func[i][8] = True
    for i in range(8):
        is_func[8][size - 1 - i] = True
        is_func[size - 1 - i][8] = True

    # 6. Posicionamento dos bits de dados em ziguezague de 2 colunas
    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for r in row_range:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    val = bitstream[bit_idx] if bit_idx < len(bitstream) else 0
                    bit_idx += 1
                    matrix[r][c] = val
        upward = not upward
        col -= 2

    # 7. Seleção da melhor máscara (0..7)
    melhor_matriz = None
    menor_penalidade = None
    for mask_id in range(8):
        cand = [row[:] for row in matrix]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _aplicar_mascara(mask_id, r, c):
                    cand[r][c] ^= 1
        _escrever_format_info(cand, ec_level_bits, mask_id)
        pen = _calcular_penalidade(cand)
        if menor_penalidade is None or pen < menor_penalidade:
            menor_penalidade = pen
            melhor_matriz = cand

    return melhor_matriz


def gerar_qrcode_svg(
    texto: str,
    borda: int = 4,
    cor_escura: str = "#0F172A",
    cor_clara: str = "#FFFFFF"
) -> str:
    """
    Gera um QR Code SVG vetorial nítido, autocontido e compatível com qualquer leitor/câmera.
    """
    matriz = gerar_matriz_qrcode(texto)
    n = len(matriz)
    dim = n + 2 * borda

    # Agrupa todos os módulos escuros em um único <path> compacto
    comandos_path: List[str] = []
    for r, row in enumerate(matriz):
        y = r + borda
        for c, val in enumerate(row):
            if val:
                x = c + borda
                comandos_path.append(f"M{x},{y}h1v1h-1z")

    path_d = "".join(comandos_path)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="260" height="260" shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="{cor_clara}"/>'
        f'<path d="{path_d}" fill="{cor_escura}"/>'
        f'</svg>'
    )
