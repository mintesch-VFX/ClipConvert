# -*- coding: utf-8 -*-
"""Backt die ACES-Display-LUTs für ClipConvert (nur Entwicklungswerkzeug).

Benötigt:   pip install opencolorio numpy
Aufruf:     py tools/bake_aces_luts.py [--size 49] [--out luts]

Erzeugt für jeden Quell-Farbraum (ACEScg, ACES2065-1) und jedes Display
(sRGB, Rec.709 / BT.1886) eine 3D-LUT, die im ACEScct-Shaper-Raum arbeitet,
plus eine gemeinsame 1D-Shaper-LUT (linear -> ACEScct).

FFmpeg wendet sie so an:   lut1d=shaper_acescct.cube,lut3d=aces_<...>.cube
(Der Shaper ist nötig, weil szenenlineare ACES-Werte bis weit über 1.0 gehen;
eine 3D-LUT direkt im linearen Raum hätte in den Tiefen viel zu wenig Auflösung.)

Basis: OpenColorIO Built-in-Config  cg-config-v4.0.0_aces-v2.0_ocio-v2.5 (ACES 2.0,
braucht opencolorio >= 2.5), View "ACES 2.0 - SDR 100 nits (Rec.709)" - derselbe
View wie in Nuke 17 mit ACES-2.0-Config.
"""
import argparse
from pathlib import Path

import numpy as np
import PyOpenColorIO as ocio

CONFIG = "cg-config-v4.0.0_aces-v2.0_ocio-v2.5"
VIEW = "ACES 2.0 - SDR 100 nits (Rec.709)"

# Obergrenze des szenenlinearen Bereichs. Alles darüber wird auf Weiß geklemmt.
# Die ACES-2.0-SDR-Kurve rollt sehr weich in Weiß (Szenenwert 32 -> erst Code 252,
# 128 -> 1.0), daher 128 statt der 32 aus der ACES-1.x-Variante.
LIN_MAX = 128.0
SHAPER_SIZE = 65536

# Nur ACEScg-Eingang: ACES2065-1 (AP0) wird in der FFmpeg-Kette zuerst exakt per
# Matrix nach ACEScg (AP1) gewandelt (siehe AP0_TO_AP1). Das spart zwei LUTs und
# ist genauer, weil AP0 als LUT-Eingangsraum viele Stützstellen verschwenden würde.
# Dateiname -> (Quell-Farbraum, Display)
VARIANTS = {
    "aces_acescg_to_srgb.cube":   ("ACEScg", "sRGB - Display"),
    "aces_acescg_to_rec709.cube": ("ACEScg", "Rec.1886 Rec.709 - Display"),
}
SHAPER_FILE = "shaper_acescct.cube"

# ACES2065-1 (AP0) -> ACEScg (AP1); aus OCIO ausgelesen (ColorSpaceTransform).
AP0_TO_AP1 = (
    (1.4514392614, -0.2365107536, -0.2149285674),
    (-0.0765537769, 1.1762297153, -0.0996759236),
    (0.0083161481, -0.0060324497, 0.9977163076),
)


# --- ACEScct (S-2016-001) -------------------------------------------------
def lin_to_cct(x):
    x = np.asarray(x, dtype=np.float64)
    return np.where(x <= 0.0078125,
                    10.5402377416545 * x + 0.0729055341958355,
                    (np.log2(np.maximum(x, 1e-30)) + 9.72) / 17.52)


def cct_to_lin(y):
    y = np.asarray(y, dtype=np.float64)
    return np.where(y <= 0.155251141552511,
                    (y - 0.0729055341958355) / 10.5402377416545,
                    np.exp2(y * 17.52 - 9.72))


CCT_MIN = float(lin_to_cct(0.0))
CCT_MAX = float(lin_to_cct(LIN_MAX))


def write_shaper(path: Path):
    """linear (0..LIN_MAX) -> ACEScct, auf 0..1 normiert.

    Die Normierung steckt hier im Shaper, weil FFmpegs lut3d DOMAIN_MIN/MAX
    ignoriert (die Skalierung wird dort auf <= 1 begrenzt): die 3D-LUT muss
    deshalb auf der Standard-Domäne 0..1 arbeiten."""
    lin = np.linspace(0.0, LIN_MAX, SHAPER_SIZE)
    norm = (lin_to_cct(lin) - CCT_MIN) / (CCT_MAX - CCT_MIN)
    lines = [f'TITLE "ClipConvert shaper: linear -> ACEScct (normalized 0..1)"',
             f"LUT_1D_SIZE {SHAPER_SIZE}",
             "DOMAIN_MIN 0.0 0.0 0.0",
             f"DOMAIN_MAX {LIN_MAX:.6f} {LIN_MAX:.6f} {LIN_MAX:.6f}"]
    lines += [f"{v:.7f} {v:.7f} {v:.7f}" for v in norm]
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def bake_3d(src: str, display: str, size: int) -> np.ndarray:
    """Liefert (size^3, 3) Display-Werte; Index: R am schnellsten (.cube-Konvention)."""
    cfg = ocio.Config.CreateFromBuiltinConfig(CONFIG)
    dvt = ocio.DisplayViewTransform(src=src, display=display, view=VIEW,
                                    direction=ocio.TRANSFORM_DIR_FORWARD)
    cpu = cfg.getProcessor(dvt).getDefaultCPUProcessor()

    idx = np.arange(size ** 3)
    r, g, b = idx % size, (idx // size) % size, idx // (size * size)
    grid = np.stack([r, g, b], axis=1) / (size - 1.0)          # 0..1 im Shaper-Raum
    cct = CCT_MIN + grid * (CCT_MAX - CCT_MIN)                 # ACEScct-Werte
    lin = cct_to_lin(cct).astype(np.float32)                   # zurück ins Lineare
    lin = np.ascontiguousarray(lin)
    cpu.apply(ocio.PackedImageDesc(lin, lin.shape[0], 1, 3))   # OCIO in-place
    return lin


def write_3d(path: Path, data: np.ndarray, size: int, title: str):
    head = [f'TITLE "{title}"',
            f"LUT_3D_SIZE {size}"]   # Domäne bewusst Standard 0..1 (siehe write_shaper)
    body = "\n".join(f"{a:.6f} {b:.6f} {c:.6f}" for a, b, c in data)
    path.write_text("\n".join(head) + "\n" + body + "\n", encoding="ascii")


def bake_all(out_dir: Path, size: int):
    out_dir.mkdir(parents=True, exist_ok=True)
    write_shaper(out_dir / SHAPER_FILE)
    for name, (src, display) in VARIANTS.items():
        data = bake_3d(src, display, size)
        write_3d(out_dir / name, data, size,
                 f"ClipConvert {src} -> {display} ({VIEW}), shaper ACEScct")
        print(f"  {name}: {size}^3")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", type=int, default=49, help="3D-LUT-Kantenlänge")
    ap.add_argument("--out", default=str(Path(__file__).parent.parent / "luts"))
    a = ap.parse_args()
    print(f"Backe LUTs (Größe {a.size}) nach {a.out} …")
    bake_all(Path(a.out), a.size)
    print("fertig.")
