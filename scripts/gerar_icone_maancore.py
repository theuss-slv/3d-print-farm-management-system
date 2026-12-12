"""
Gerador High-DPI de Ícones Oficiais Maancore (scripts/gerar_icone_maancore.py)
Renderiza a geometria oficial do SVG assets/maancore_logo.svg com supersampling 8x (960x960)
via Pillow puro (zero dependências externas de Cairo/Inkscape) e exporta:
- assets/app.ico (multi-resolução Windows: 16, 24, 32, 48, 64, 128, 256 px)
- assets/maancore_icon_256.png (PNG transparente High-DPI para interfaces CustomTkinter)
- static/favicon.ico (ícone web compatível com navegadores)
"""

import math
import os
import shutil
import sys
from pathlib import Path
from typing import List, Tuple

from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

ASSETS_DIR = PROJECT_ROOT / "assets"
STATIC_DIR = PROJECT_ROOT / "static"

COLOR_HEXAGON = "#2E1065"   # Índigo Profundo
COLOR_MONOGRAM = "#090712"  # Obsidiana
COLOR_CORE = "#7C3AED"      # Roxo Elétrico
COLOR_BG_TILE = "#FAF8FF"   # Branco Lavanda


def _draw_thick_segment(
    draw: ImageDraw.ImageDraw,
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    width: float,
    color: str,
) -> None:
    """Desenha um segmento de reta com espessura vetorial exata e terminações circulares (round cap/join)."""
    x1, y1 = p1
    x2, y2 = p2
    dx = x2 - x1
    dy = y2 - y1
    length = math.hypot(dx, dy)
    r = width / 2.0
    if length > 0:
        nx = -dy / length * r
        ny = dx / length * r
        quad = [
            (x1 + nx, y1 + ny),
            (x2 + nx, y2 + ny),
            (x2 - nx, y2 - ny),
            (x1 - nx, y1 - ny),
        ]
        draw.polygon(quad, fill=color)
    draw.ellipse((x1 - r, y1 - r, x1 + r, y1 + r), fill=color)
    draw.ellipse((x2 - r, y2 - r, x2 + r, y2 + r), fill=color)


def _draw_polyline(
    draw: ImageDraw.ImageDraw,
    pts: List[Tuple[float, float]],
    width: float,
    color: str,
    closed: bool = False,
) -> None:
    total = len(pts) if closed else len(pts) - 1
    for i in range(total):
        _draw_thick_segment(draw, pts[i], pts[(i + 1) % len(pts)], width, color)


def renderizar_logo_maancore(size_px: int = 256, com_fundo_cartao: bool = False) -> Image.Image:
    """
    Renderiza o logotipo oficial Maancore (viewBox 0 0 120 120) com anti-aliasing 8x.
    Geometria fiel ao SVG oficial:
      - Hexágono externo: (60,12) (102,36) (102,84) (60,108) (18,84) (18,36), stroke #2E1065, width 6
      - Monograma M:      (36,80) (36,42) (60,62) (84,42) (84,80), stroke #090712, width 7
      - Losango núcleo:   (60,70) (69,79) (60,88) (51,79), fill #7C3AED
    """
    ss = 8
    canvas_size = 120 * ss  # 960x960
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def sc(pt: Tuple[float, float]) -> Tuple[float, float]:
        return (pt[0] * ss, pt[1] * ss)

    if com_fundo_cartao:
        pad = 4 * ss
        draw.rounded_rectangle(
            (pad, pad, canvas_size - pad, canvas_size - pad),
            radius=24 * ss,
            fill=COLOR_BG_TILE,
            outline="#E9E3F5",
            width=2 * ss,
        )

    hex_pts = [sc(p) for p in [(60, 12), (102, 36), (102, 84), (60, 108), (18, 84), (18, 36)]]
    _draw_polyline(draw, hex_pts, width=6 * ss, color=COLOR_HEXAGON, closed=True)

    m_pts = [sc(p) for p in [(36, 80), (36, 42), (60, 62), (84, 42), (84, 80)]]
    _draw_polyline(draw, m_pts, width=7 * ss, color=COLOR_MONOGRAM, closed=False)

    diamond_pts = [sc(p) for p in [(60, 70), (69, 79), (60, 88), (51, 79)]]
    draw.polygon(diamond_pts, fill=COLOR_CORE)

    return img.resize((size_px, size_px), Image.Resampling.LANCZOS)


def gerar_todos_icones() -> dict:
    """Gera assets/app.ico (multi-resolução), assets/maancore_icon_256.png e static/favicon.ico."""
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    img_transparente = renderizar_logo_maancore(256, com_fundo_cartao=False)
    png_path = ASSETS_DIR / "maancore_icon.png"
    img_transparente.save(png_path, format="PNG")
    png_256_path = ASSETS_DIR / "maancore_icon_256.png"
    img_transparente.save(png_256_path, format="PNG")

    # ICO com fundo Lavanda sutil para nitidez máxima na barra de tarefas clara e escura do Windows
    img_ico = renderizar_logo_maancore(256, com_fundo_cartao=True)
    ico_path = ASSETS_DIR / "app.ico"
    tamanhos = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img_ico.save(ico_path, format="ICO", sizes=tamanhos)

    favicon_path = STATIC_DIR / "favicon.ico"
    shutil.copy2(ico_path, favicon_path)

    return {
        "app_ico": str(ico_path),
        "maancore_icon_png": str(png_path),
        "icon_256_png": str(png_256_path),
        "favicon_ico": str(favicon_path),
    }


if __name__ == "__main__":
    saida = gerar_todos_icones()
    print("[+] Ícones oficiais Maancore gerados com sucesso:")
    for chave, caminho in saida.items():
        tam = os.path.getsize(caminho) if os.path.isfile(caminho) else 0
        print(f"    - {chave}: {caminho} ({tam:,} bytes)")
