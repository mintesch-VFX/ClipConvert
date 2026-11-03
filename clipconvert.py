# -*- coding: utf-8 -*-
"""
ClipConvert – einfacher Drag&Drop-Videokonverter auf FFmpeg-Basis.

Presets:
  * ProRes 422 HQ  (optimal für Nuke)
  * ProRes 4444    (für Material mit Alpha)
  * H.264 – kleine / mittlere / hohe Bitrate

Auflösung: nativ, 1080p oder 4K (UHD). Ausgabe landet neben der Quelldatei,
gleicher Name mit Namenszusatz hinten (z.B. clip_prores.mov).
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import (Qt, QThread, Signal, QSettings, QSize, QMutex,
                            QWaitCondition, QTimer, QElapsedTimer, QRectF,
                            QPointF)
from PySide6.QtGui import QIcon, QFont, QPixmap, QPainter, QColor, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QLineEdit, QPushButton, QTreeWidget, QTreeWidgetItem, QProgressBar,
    QMessageBox, QStyleFactory, QDialog, QSizePolicy, QCheckBox,
)

APP_NAME = "ClipConvert"
APP_VERSION = "1.12.0"

VIDEO_EXTS = {
    ".mov", ".mp4", ".m4v", ".mxf", ".avi", ".mkv", ".webm", ".mpg", ".mpeg",
    ".mts", ".m2ts", ".m2v", ".wmv", ".flv", ".vob", ".ts", ".mp4v", ".3gp",
    ".dv", ".y4m", ".ogv", ".gif", ".webp", ".svg", ".svgz", ".exr",
}

# Bilddateien, die direkt zu PNG gewandelt werden (kein Video-Preset, kein Trim)
SVG_EXTS = {".svg", ".svgz"}
IMAGE_EXTS = {".webp"} | SVG_EXTS

# Wird von ffmpeg nicht immer sauber gemeldet – Prozess-Prio für Windows
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def resource_dir() -> Path:
    """Basisverzeichnis für mitgelieferte Ressourcen (ffmpeg)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


def find_tool(name: str) -> str:
    """ffmpeg/ffprobe zuerst neben der App suchen, dann im PATH."""
    exe = f"{name}.exe" if os.name == "nt" else name
    for cand in (resource_dir() / "bin" / exe, resource_dir() / exe):
        if cand.is_file():
            return str(cand)
    return name  # PATH als Fallback


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


def make_settings() -> QSettings:
    """Portable: settings.ini neben der App. Fallback auf Benutzerprofil,
    wenn der App-Ordner schreibgeschützt ist (z.B. Program Files)."""
    ini = resource_dir() / "settings.ini"
    try:
        with open(ini, "a", encoding="utf-8"):
            pass
        return QSettings(str(ini), QSettings.Format.IniFormat)
    except OSError:
        return QSettings(QSettings.Format.IniFormat,
                         QSettings.Scope.UserScope, "ClipConvert", "ClipConvert")


# --------------------------------------------------------------------------
# Presets
# --------------------------------------------------------------------------

@dataclass
class Preset:
    key: str
    label: str
    suffix: str
    container: str          # Dateiendung inkl. Punkt
    video_args: list
    audio_args: list
    pix_fmt: str            # "" = im Preset per Quelle entscheiden
    force_even: bool = True
    audio_only: bool = False   # reines Audio-Export-Preset (MP3/WAV)


PRESETS = [
    Preset(
        key="prores_hq",
        label="ProRes 422 HQ  (Nuke)",
        suffix="_prores",
        container=".mov",
        video_args=["-c:v", "prores_ks", "-profile:v", "3",
                    "-vendor", "apl0", "-qscale:v", "9"],
        audio_args=["-c:a", "pcm_s16le"],
        pix_fmt="yuv422p10le",
    ),
    Preset(
        key="prores_4444",
        label="ProRes 4444  (with alpha)",
        suffix="_prores4444",
        container=".mov",
        video_args=["-c:v", "prores_ks", "-profile:v", "4",
                    "-vendor", "apl0", "-qscale:v", "9"],
        audio_args=["-c:a", "pcm_s16le"],
        pix_fmt="",  # yuva444p10le wenn Quelle Alpha hat, sonst yuv444p10le
    ),
    Preset(
        key="h264_low",
        label="H.264 – low bitrate",
        suffix="_h264_low",
        container=".mp4",
        video_args=["-c:v", "libx264", "-preset", "slow", "-crf", "26",
                    "-movflags", "+faststart"],
        audio_args=["-c:a", "aac", "-b:a", "160k"],
        pix_fmt="yuv420p",
    ),
    Preset(
        key="h264_med",
        label="H.264 – medium bitrate",
        suffix="_h264_med",
        container=".mp4",
        video_args=["-c:v", "libx264", "-preset", "slow", "-crf", "21",
                    "-movflags", "+faststart"],
        audio_args=["-c:a", "aac", "-b:a", "192k"],
        pix_fmt="yuv420p",
    ),
    Preset(
        key="h264_high",
        label="H.264 – high bitrate",
        suffix="_h264_high",
        container=".mp4",
        video_args=["-c:v", "libx264", "-preset", "slow", "-crf", "16",
                    "-movflags", "+faststart"],
        audio_args=["-c:a", "aac", "-b:a", "256k"],
        pix_fmt="yuv420p",
    ),
    Preset(
        key="mp3",
        label="MP3 – audio only (320 kbps)",
        suffix="",
        container=".mp3",
        video_args=[],
        audio_args=["-c:a", "libmp3lame", "-b:a", "320k"],
        pix_fmt="",
        audio_only=True,
    ),
    Preset(
        key="wav",
        label="WAV – audio only (PCM 24-bit)",
        suffix="",
        container=".wav",
        video_args=[],
        audio_args=["-c:a", "pcm_s24le"],
        pix_fmt="",
        audio_only=True,
    ),
]

RESOLUTIONS = [
    ("native", "Native (as source)", None),
    ("1080", "1080p  (max. 1920×1080)", (1920, 1080)),
    ("2160", "4K UHD  (max. 3840×2160)", (3840, 2160)),
]


# --------------------------------------------------------------------------
# FFmpeg-Hilfen
# --------------------------------------------------------------------------

def probe(path: str) -> dict:
    """Liefert ffprobe-Infos (Dauer, pix_fmt, Maße) oder {}."""
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        data = json.loads(out or "{}")
    except Exception:
        return {}
    info = {"duration": 0.0, "pix_fmt": "", "width": 0, "height": 0,
            "has_video": False, "has_audio": False, "fps": 0.0, "fps_avg": 0.0,
            "frames": 0}
    try:
        info["duration"] = float(data.get("format", {}).get("duration", 0.0))
    except (TypeError, ValueError):
        pass
    for s in data.get("streams", []):
        if s.get("codec_type") == "audio":
            info["has_audio"] = True
        if s.get("codec_type") == "video" and not info["has_video"]:
            info["has_video"] = True
            info["pix_fmt"] = s.get("pix_fmt", "") or ""
            info["width"] = int(s.get("width", 0) or 0)
            info["height"] = int(s.get("height", 0) or 0)
            if not info["duration"]:
                try:
                    info["duration"] = float(s.get("duration", 0.0))
                except (TypeError, ValueError):
                    pass
            info["fps"] = _parse_fps(s.get("r_frame_rate")
                                     or s.get("avg_frame_rate") or "")
            info["fps_avg"] = _parse_fps(s.get("avg_frame_rate") or "")
    if info["fps"] > 0 and info["duration"] > 0:
        info["frames"] = max(1, round(info["duration"] * info["fps"]))
    # fps_avg als stabiler Mittelwert (auch bei VFR); Fallback frames/duration
    if info["fps_avg"] <= 0 and info["duration"] > 0 and info["frames"] > 0:
        info["fps_avg"] = info["frames"] / info["duration"]
    if info["fps_avg"] <= 0:
        info["fps_avg"] = info["fps"]
    return info


def cfr_target(fps: float) -> int:
    """Ziel-Framerate für die CFR-Konformierung: 29,97→30, 59,94→60.
    0 = kein Snap (andere Raten bleiben unberührt)."""
    if 28.5 < fps < 31.5:
        return 30
    if 58.5 < fps < 61.5:
        return 60
    return 0


def _parse_fps(rate: str) -> float:
    """'30000/1001' oder '25/1' → float. Ungültig → 0.0."""
    try:
        if "/" in rate:
            num, den = rate.split("/", 1)
            den = float(den)
            return float(num) / den if den else 0.0
        return float(rate)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def extract_frame(src: str, t_sec: float, height: int = 360) -> bytes:
    """Ein einzelnes Frame an Position t als PNG-Bytes (schneller Seek)."""
    try:
        return subprocess.run(
            [FFMPEG, "-hide_banner", "-nostdin", "-ss", f"{max(0.0, t_sec):.3f}",
             "-i", src, "-frames:v", "1", "-vf", f"scale=-2:{height}",
             "-f", "image2", "-vcodec", "png", "pipe:1"],
            capture_output=True, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        ).stdout or b""
    except Exception:
        return b""


def format_tc(t_sec: float, fps: float) -> str:
    """Sekunden → HH:MM:SS:FF (Frames anhand fps)."""
    if fps <= 0:
        fps = 25.0
    total = max(0, round(t_sec * fps))
    ff = int(total % round(fps))
    secs = total // round(fps)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}:{ff:02d}"


def source_has_alpha(pix_fmt: str) -> bool:
    return bool(re.search(r"a(?![m])", pix_fmt)) and any(
        tag in pix_fmt for tag in ("yuva", "rgba", "argb", "bgra", "abgr", "gbrap", "ya")
    )


def unique_output(path: Path) -> Path:
    """Existierende Dateien nicht überschreiben: _1, _2 … anhängen."""
    if not path.exists():
        return path
    n = 1
    while True:
        cand = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not cand.exists():
            return cand
        n += 1


def numbered_output(src_path: Path, suffix: str, container: str,
                    reserved: set) -> Path:
    """Nächstes freies {stem}{suffix}_NN{container} (2-stellig, ab _01).
    Prüft Platte und die reservierten (noch nicht geschriebenen) Pfade."""
    n = 1
    while True:
        cand = src_path.with_name(
            f"{src_path.stem}{suffix}_{n:02d}{container}")
        if not cand.exists() and cand not in reserved:
            reserved.add(cand)
            return cand
        n += 1


# --------------------------------------------------------------------------
# EXR-Sequenzen: ACES (ACEScg / ACES2065-1) → sRGB / Rec.709
# --------------------------------------------------------------------------
# Farbtransformation: ACES 2.0 Output Transform, "SDR 100 nits (Rec.709)" (wie in
# Nuke 17 mit ACES-2.0-Config). FFmpeg hat
# keinen OCIO-Filter, daher wird die Transformation vorab (tools/bake_aces_luts.py,
# OpenColorIO) als 3D-LUT gebacken und hier per lut1d (Log-Shaper) + lut3d
# angewendet. ACES2065-1 (AP0) geht vorher exakt per Matrix nach ACEScg (AP1).

ACES_SOURCES = [("acescg", "ACEScg (AP1)"), ("aces2065", "ACES2065-1 (AP0)")]
ACES_DISPLAYS = [("srgb", "sRGB"), ("rec709", "Rec.709 (BT.1886)")]
SEQ_FPS = [("24000/1001", "23.976"), ("24", "24"), ("25", "25"),
           ("30000/1001", "29.97"), ("30", "30"), ("50", "50"),
           ("60000/1001", "59.94"), ("60", "60")]
ACES_SHAPER = "shaper_acescct.cube"
# Transfer-Tag des Ausgabevideos je Display (Primaries/Matrix sind immer BT.709)
DISPLAY_TRC = {"srgb": "iec61966-2-1", "rec709": "bt709"}
# ACES2065-1 (AP0) → ACEScg (AP1), aus OpenColorIO
AP0_TO_AP1 = (
    (1.4514392614, -0.2365107536, -0.2149285674),
    (-0.0765537769, 1.1762297153, -0.0996759236),
    (0.0083161481, -0.0060324497, 0.9977163076),
)
_FRAME_RE = re.compile(r"^(?P<prefix>.*?)(?P<num>\d+)$")


def luts_dir() -> Path:
    return resource_dir() / "luts"


def aces_lut_name(display: str) -> str:
    return f"aces_acescg_to_{display}.cube"


def fps_value(fps: str) -> float:
    """'24000/1001' → 23.976…, '24' → 24.0."""
    if "/" in fps:
        a, b = fps.split("/", 1)
        return float(a) / float(b)
    return float(fps)


def find_exr_sequences(paths: list) -> tuple:
    """Trennt paths in (Nicht-EXR-Pfade, EXR-Sequenzen).

    EXR-Dateien werden zu Sequenzen zusammengefasst. Wird nur ein einzelnes Bild
    (oder ein Teil) gezogen, werden die übrigen Frames derselben Sequenz im Ordner
    automatisch ergänzt. Jede Sequenz ist ein dict mit dir, prefix, pad, ext,
    start, end, count, missing, pattern (FFmpeg-Muster), first, name, out_stem."""
    others, exr = [], []
    for p in paths:
        (exr if Path(p).suffix.lower() == ".exr" else others).append(Path(p))
    if not exr:
        return [str(p) for p in others], []

    # (Ordner, Prefix)-Schlüssel der gezogenen Dateien; unnummerierte → Einzelbild
    wanted, singles = set(), []
    for p in exr:
        m = _FRAME_RE.match(p.stem)
        if m:
            wanted.add((p.parent, m.group("prefix")))
        else:
            singles.append(p)

    groups = {}   # (dir, prefix) -> {num_str: Path}
    for d in sorted({k[0] for k in wanted}, key=str):
        try:
            siblings = [f for f in d.iterdir() if f.suffix.lower() == ".exr"]
        except OSError:
            siblings = [p for p in exr if p.parent == d]
        for f in siblings:
            m = _FRAME_RE.match(f.stem)
            if m and (d, m.group("prefix")) in wanted:
                groups.setdefault((d, m.group("prefix")), {})[m.group("num")] = f

    seqs = []
    for (d, prefix), files in sorted(groups.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])):
        # Mit führenden Nullen → je Stellenzahl eigene Sequenz; ohne → ungepolstert
        padded = any(len(n) > 1 and n.startswith("0") for n in files)
        buckets = {}
        for num, f in files.items():
            buckets.setdefault(len(num) if padded else 0, {})[int(num)] = f
        for pad_key, frames in sorted(buckets.items()):
            nums = sorted(frames)
            first = frames[nums[0]]
            ext = first.suffix
            pad = pad_key if padded else 0      # ohne führende Nullen: "%d"
            fmt = f"%0{pad}d" if pad else "%d"
            present = set(nums)
            missing = [n for n in range(nums[0], nums[-1] + 1) if n not in present]
            count = len(nums)
            pref_ff = prefix.replace("%", "%%")
            if count > 1:
                shown = (f"{nums[0]:0{pad}d}-{nums[-1]:0{pad}d}" if pad
                         else f"{nums[0]}-{nums[-1]}")
                name = f"{prefix}[{shown}]{ext}"
                out_stem = prefix.rstrip("._- ") or d.name
            else:
                name = first.name
                out_stem = first.stem
            seqs.append({"dir": d, "prefix": prefix, "pad": pad, "ext": ext,
                         "start": nums[0], "end": nums[-1], "count": count,
                         "missing": missing, "first": first, "name": name,
                         "pattern": f"{pref_ff}{fmt}{ext}", "out_stem": out_stem})
    for p in singles:   # EXR ohne Bildnummer = Einzelbild
        seqs.append({"dir": p.parent, "prefix": "", "pad": 0, "ext": p.suffix,
                     "start": 0, "end": 0, "count": 1, "missing": [], "first": p,
                     "name": p.name, "pattern": p.name.replace("%", "%%"),
                     "out_stem": p.stem})
    return [str(p) for p in others], seqs


def _fit_even(iw: int, ih: int, box) -> tuple:
    """Zielgröße: in die Box einpassen (Seitenverhältnis bleibt), gerade Maße."""
    s = min(box[0] / iw, box[1] / ih) if box else 1.0
    return max(2, int(iw * s) // 2 * 2), max(2, int(ih * s) // 2 * 2)


def build_sequence_command(seq: dict, info: dict, preset: Preset, res_key: str,
                           aces_src: str, aces_display: str, fps: str,
                           out_path: Path) -> tuple:
    """FFmpeg-Kommando für EXR-Sequenz → Video. Muss mit cwd=luts_dir() laufen
    (relative LUT-Pfade, vermeidet Windows-Pfad-Escaping im Filtergraphen).

    Reihenfolge ist wichtig: FFmpegs `scale`/`format` klemmen Float-Werte auf 1.0,
    szenenlineare ACES-Werte gehen aber weit darüber. Bis einschließlich der LUT
    wird deshalb nichts skaliert oder konvertiert; Alpha-Verwerfen, Skalieren und
    die YUV-Wandlung (zscale, ohne Klemmung) passieren erst danach im 0..1-Bereich."""
    pix_fmt = preset.pix_fmt or "yuv444p10le"   # ProRes 4444: Alpha wird nicht übernommen
    trc = DISPLAY_TRC[aces_display]
    filters = []
    if info.get("pix_fmt") not in ("gbrpf32le", "gbrapf32le"):
        # Half-Float-EXR (gbrpf16le, der Normalfall bei Renderings) und Exoten: nach Float32
        # wandeln. NICHT per `format=` allein: swscale klemmt dabei auf 1.0 und kappt alle
        # Highlights; zscale wandelt verlustfrei.
        filters += ["zscale", "format=gbrpf32le"]

    if aces_src == "aces2065":
        m = AP0_TO_AP1
        filters.append("colorchannelmixer=" + ":".join(
            f"{a}{b}={m[i][j]:.10f}" for i, a in enumerate("rgb") for j, b in enumerate("rgb")))

    iw, ih = info.get("width", 0) or 2, info.get("height", 0) or 2
    target = next(r[2] for r in RESOLUTIONS if r[0] == res_key)
    w, h = _fit_even(iw, ih, target)
    filters += [f"lut1d=file={ACES_SHAPER}:interp=linear",
                f"lut3d=file={aces_lut_name(aces_display)}:interp=tetrahedral",
                # Display-Werte auf 0..1 begrenzen (Out-of-Gamut aus der ODT, wie beim
                # Schreiben in Nuke) und Alpha verwerfen; 16 bit reichen völlig.
                "format=gbrp16le",
                f"setparams=color_primaries=bt709:color_trc={trc}",
                f"zscale=w={w}:h={h}:filter=lanczos:matrix=709:range=limited:"
                f"dither=error_diffusion",
                f"format={pix_fmt}"]

    cmd = [FFMPEG, "-hide_banner", "-y", "-f", "image2", "-framerate", fps,
           "-start_number", str(seq["start"]),
           "-i", str(Path(seq["dir"]) / seq["pattern"]),
           "-vf", ",".join(filters), "-an",
           *preset.video_args, "-pix_fmt", pix_fmt,
           "-colorspace", "bt709", "-color_primaries", "bt709",
           "-color_trc", DISPLAY_TRC[aces_display], "-color_range", "tv",
           "-progress", "pipe:1", "-nostats", str(out_path)]
    return cmd, out_path


def webp_to_png(src: str) -> list:
    """WebP → PNG mit Alpha. Statisch → eine PNG, animiert → PNG-Sequenz
    (jedes Frame als _0001.png …). Gibt die geschriebenen Pfade zurück."""
    from PIL import Image  # lazy; wird von PyInstaller mitgebündelt

    src_path = Path(src)
    outputs = []
    with Image.open(src) as im:
        n = getattr(im, "n_frames", 1)
        if n > 1:
            width = max(4, len(str(n)))  # z.B. 0001
            for i in range(n):
                im.seek(i)
                out = unique_output(src_path.with_name(
                    f"{src_path.stem}_{i + 1:0{width}d}.png"))
                im.convert("RGBA").save(out, "PNG")
                outputs.append(out)
        else:
            out = unique_output(src_path.with_name(f"{src_path.stem}.png"))
            im.convert("RGBA").save(out, "PNG")
            outputs.append(out)
    return outputs


def svg_to_png(src: str, max_w: int = 3840, max_h: int = 2160) -> Path:
    """SVG → PNG mit Alpha, skaliert (auch hoch) auf max. max_w×max_h bei
    erhaltenem Seitenverhältnis. Rendert mit QtSvg (in PySide6 enthalten)."""
    from PySide6.QtSvg import QSvgRenderer  # lazy; wird von PyInstaller gebündelt
    from PySide6.QtGui import QImage

    renderer = QSvgRenderer(str(src))
    if not renderer.isValid():
        raise ValueError("not a valid SVG file")
    size = renderer.defaultSize()
    if size.isEmpty():  # kein width/height → viewBox verwenden
        size = renderer.viewBoxF().size().toSize()
    iw, ih = size.width(), size.height()
    if iw <= 0 or ih <= 0:
        raise ValueError("SVG has no size (missing width/height/viewBox)")

    scale = min(max_w / iw, max_h / ih)
    w, h = max(1, round(iw * scale)), max(1, round(ih * scale))
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)  # vollständig transparent
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter, QRectF(0, 0, w, h))
    painter.end()

    src_path = Path(src)
    out = unique_output(src_path.with_name(f"{src_path.stem}.png"))
    if not img.save(str(out), "PNG"):
        raise OSError(f"could not write {out.name}")
    return out


def build_command(src: str, preset: Preset, res_key: str,
                  suffix: str, info: dict, out_path: Path = None,
                  start: float = None, end: float = None,
                  cfr: bool = True, audio: bool = True) -> tuple:
    """Erzeugt (ffmpeg-Kommando, Ausgabepfad).

    out_path: fertigen Pfad vorgeben (statt selbst zu berechnen).
    start/end (Sekunden): nur diesen Bereich rendern (In/Out-Trim).
    cfr: 29,97/59,94 (auch VFR) auf exakt 30/60 fps CFR konformieren (ohne
         Framedrop – jedes Quell-Frame wird 1:1 auf das CFR-Raster gelegt).
    audio: Tonspur mit übernehmen/transcodieren (False = ohne Ton, -an).
    """
    src_path = Path(src)
    if out_path is None:
        out_path = unique_output(
            src_path.with_name(f"{src_path.stem}{suffix}{preset.container}"))

    if preset.audio_only:  # reiner Audio-Export (MP3/WAV), kein Video/CFR/Scale
        cmd = [FFMPEG, "-hide_banner", "-y"]
        if start is not None:
            cmd += ["-ss", f"{max(0.0, start):.3f}"]
        cmd += ["-i", src, "-vn", "-map", "0:a:0?"]
        if start is not None and end is not None and end > start:
            cmd += ["-t", f"{end - start:.3f}"]
        cmd += [*preset.audio_args,
                "-map_metadata", "0",
                "-progress", "pipe:1", "-nostats",
                str(out_path)]
        return cmd, out_path

    pix_fmt = preset.pix_fmt
    if not pix_fmt:  # ProRes 4444: Alpha nur wenn die Quelle welches hat
        pix_fmt = ("yuva444p10le" if source_has_alpha(info.get("pix_fmt", ""))
                   else "yuv444p10le")

    target = next(r[2] for r in RESOLUTIONS if r[0] == res_key)
    filters = []
    if target:
        w, h = target
        filters.append(
            f"scale=w={w}:h={h}:force_original_aspect_ratio=decrease:"
            f"force_divisible_by=2:flags=lanczos")
    elif preset.force_even:
        # native Auflösung: nur auf gerade Maße bringen (No-Op wenn schon gerade)
        if info.get("width", 0) % 2 or info.get("height", 0) % 2:
            filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    # CFR-Konformierung auf 30/60: jedes Frame 1:1 aufs Raster (kein Drop)
    fps_avg = info.get("fps_avg", 0.0) or 0.0
    fps_out = cfr_target(fps_avg) if cfr else 0
    if fps_out and abs(fps_avg - fps_out) < 0.01:
        fps_out = 0  # schon exakt am Ziel – nichts zu tun
    audio_filter = []
    if fps_out:
        filters.append(f"setpts=N/({fps_out}*TB)")
        if audio and info.get("has_audio") and fps_avg > 0:
            ratio = fps_out / fps_avg          # ~1,001 – Ton mitziehen (Sync)
            if 0.5 < ratio < 2.0 and abs(ratio - 1.0) > 1e-4:
                audio_filter = ["-af", f"atempo={ratio:.6f}"]

    cmd = [FFMPEG, "-hide_banner", "-y"]
    if start is not None:  # schneller, framegenauer Seek beim Re-Encode
        cmd += ["-ss", f"{max(0.0, start):.3f}"]
    cmd += ["-i", src, "-map", "0:v:0"]
    if audio:
        cmd += ["-map", "0:a?"]
    if start is not None and end is not None and end > start:
        cmd += ["-t", f"{end - start:.3f}"]  # Output-Timeline startet bei 0
    cmd += [*preset.video_args, "-pix_fmt", pix_fmt]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    if fps_out:
        cmd += ["-r", str(fps_out), "-fps_mode", "cfr"]
    if audio:
        cmd += [*preset.audio_args, *audio_filter]
    else:
        cmd += ["-an"]
    cmd += ["-map_metadata", "0",
            "-progress", "pipe:1", "-nostats",
            str(out_path)]
    return cmd, out_path


# --------------------------------------------------------------------------
# Worker-Thread
# --------------------------------------------------------------------------

@dataclass
class Job:
    src: str
    preset: Preset
    res_key: str
    suffix: str
    row_id: int
    out_path: Path = field(default=None)
    start: float = field(default=None)   # In-Punkt in Sekunden (None = ganzer Clip)
    end: float = field(default=None)     # Out-Punkt in Sekunden
    cfr: bool = field(default=True)      # 29,97/59,94 → 30/60 CFR konformieren
    audio: bool = field(default=True)    # Tonspur mit übernehmen
    seq: dict = field(default=None)      # EXR-Sequenz (siehe find_exr_sequences)
    aces_src: str = field(default="acescg")     # "acescg" | "aces2065"
    aces_display: str = field(default="srgb")   # "srgb" | "rec709"
    fps: str = field(default="24")              # Bildrate der EXR-Sequenz


class ConvertWorker(QThread):
    progress = Signal(int, int)          # row_id, prozent
    job_started = Signal(int, str)       # row_id, ausgabename
    job_done = Signal(int, bool, str)    # row_id, ok, meldung
    all_done = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.jobs = []
        self._stop = False
        self._proc = None

    def add(self, job: Job):
        self.jobs.append(job)

    def stop(self):
        self._stop = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def run(self):
        while self.jobs and not self._stop:
            job = self.jobs.pop(0)
            self._run_job(job)
        self.all_done.emit()

    def _run_job(self, job: Job):
        if job.seq is not None:
            self._run_sequence(job)
            return
        suffix = Path(job.src).suffix.lower()
        if suffix == ".webp":
            self._run_webp(job)
            return
        if suffix in SVG_EXTS:
            self._run_svg(job)
            return
        info = probe(job.src)
        if job.preset.audio_only:
            if not info.get("has_audio"):
                self.job_done.emit(job.row_id, False, "No audio track found")
                return
        elif not info.get("has_video"):
            self.job_done.emit(job.row_id, False, "No video track found")
            return
        if job.start is not None and job.end is not None:
            duration = max(0.001, job.end - job.start)
        else:
            duration = info.get("duration", 0.0)
        cmd, out_path = build_command(job.src, job.preset, job.res_key,
                                      job.suffix, info, out_path=job.out_path,
                                      start=job.start, end=job.end, cfr=job.cfr,
                                      audio=job.audio)
        job.out_path = out_path
        self.job_started.emit(job.row_id, out_path.name)
        self._execute(job, cmd, out_path, duration)

    def _run_sequence(self, job: Job):
        """EXR-Sequenz (ACES) → Video in sRGB / Rec.709."""
        seq = job.seq
        if job.preset.audio_only:
            self.job_done.emit(job.row_id, False,
                               "Audio presets can't be used for image sequences")
            return
        if seq["missing"]:
            miss = seq["missing"]
            shown = ", ".join(str(n) for n in miss[:6]) + (" …" if len(miss) > 6 else "")
            self.job_done.emit(job.row_id, False,
                               f"Missing frames ({len(miss)}): {shown}")
            return
        needed = [ACES_SHAPER, aces_lut_name(job.aces_display)]
        if any(not (luts_dir() / f).is_file() for f in needed):
            self.job_done.emit(job.row_id, False,
                               "ACES LUT files not found (luts folder missing)")
            return
        info = probe(str(seq["first"]))
        if not info.get("has_video"):
            self.job_done.emit(job.row_id, False, "Could not read EXR frames")
            return
        out_path = job.out_path or unique_output(
            Path(seq["dir"]) / f"{seq['out_stem']}{job.suffix}{job.preset.container}")
        cmd, out_path = build_sequence_command(
            seq, info, job.preset, job.res_key, job.aces_src, job.aces_display,
            job.fps, out_path)
        job.out_path = out_path
        self.job_started.emit(job.row_id, out_path.name)
        duration = seq["count"] / max(0.001, fps_value(job.fps))
        self._execute(job, cmd, out_path, duration, cwd=str(luts_dir()))

    def _execute(self, job: Job, cmd: list, out_path: Path, duration: float,
                 cwd: str = None):
        """Startet FFmpeg, meldet den Fortschritt und das Ergebnis."""
        # stderr in eine Tempdatei statt in eine Pipe: sonst kann der 64-KB-
        # Pipe-Puffer bei vielen FFmpeg-Warnungen (v.a. VFR) volllaufen, FFmpeg
        # blockiert beim Schreiben und die Konvertierung hängt (z.B. bei 98%).
        err_file = tempfile.TemporaryFile(mode="w+b")
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=err_file,
                text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW, cwd=cwd,
            )
        except OSError as exc:
            err_file.close()
            self.job_done.emit(job.row_id, False, f"FFmpeg failed to start: {exc}")
            return

        for line in self._proc.stdout:
            if self._stop:
                break
            m = re.match(r"out_time_ms=(\d+)", line)
            if m and duration > 0:
                pct = min(99, int(int(m.group(1)) / 10000 / duration))
                self.progress.emit(job.row_id, pct)

        rc = self._proc.wait()
        self._proc = None
        try:
            err_file.seek(0)
            stderr_tail = err_file.read()[-2000:].decode("utf-8", "replace")
        except Exception:
            stderr_tail = ""
        finally:
            err_file.close()

        if self._stop:
            out_path.unlink(missing_ok=True)
            self.job_done.emit(job.row_id, False, "Cancelled")
        elif rc == 0:
            self.progress.emit(job.row_id, 100)
            self.job_done.emit(job.row_id, True, out_path.name)
        else:
            out_path.unlink(missing_ok=True)
            last = [l for l in stderr_tail.strip().splitlines() if l.strip()]
            self.job_done.emit(job.row_id, False,
                               last[-1] if last else f"FFmpeg error (code {rc})")

    def _run_svg(self, job: Job):
        """SVG → PNG mit Alpha in 4K (bei Auflösung '1080p' in 1080p)."""
        box = (1920, 1080) if job.res_key == "1080" else (3840, 2160)
        self.job_started.emit(job.row_id, Path(job.src).stem + ".png")
        try:
            out = svg_to_png(job.src, *box)
        except Exception as exc:
            self.job_done.emit(job.row_id, False, f"SVG → PNG failed: {exc}")
            return
        self.progress.emit(job.row_id, 100)
        self.job_done.emit(job.row_id, True, out.name)

    def _run_webp(self, job: Job):
        """WebP → PNG mit Alpha (kein FFmpeg)."""
        self.job_started.emit(job.row_id, Path(job.src).stem + ".png")
        try:
            outs = webp_to_png(job.src)
        except Exception as exc:
            self.job_done.emit(job.row_id, False, f"WebP → PNG failed: {exc}")
            return
        if self._stop:
            self.job_done.emit(job.row_id, False, "Cancelled")
            return
        self.progress.emit(job.row_id, 100)
        msg = outs[0].name if len(outs) == 1 else f"{len(outs)} PNG frames"
        self.job_done.emit(job.row_id, True, msg)


# --------------------------------------------------------------------------
# In/Out-Trim-Fenster
# --------------------------------------------------------------------------

class FrameExtractor(QThread):
    """Extrahiert Vorschau-Frames im Hintergrund. Schnelle Slider-Bewegungen
    werden zusammengefasst – es wird immer nur die neueste Position gerendert."""
    frame_ready = Signal(float, bytes)   # angeforderte Zeit, PNG-Bytes

    def __init__(self, src: str, height: int = 360, parent=None):
        super().__init__(parent)
        self.src = src
        self.height = height
        self._mutex = QMutex()
        self._cond = QWaitCondition()
        self._pending = None      # (Zeit, Höhe) oder None
        self._abort = False

    def request(self, t_sec: float, height: int = None):
        self._mutex.lock()
        self._pending = (t_sec, height or self.height)
        self._cond.wakeOne()
        self._mutex.unlock()

    def stop(self):
        self._mutex.lock()
        self._abort = True
        self._cond.wakeOne()
        self._mutex.unlock()

    def run(self):
        while True:
            self._mutex.lock()
            while self._pending is None and not self._abort:
                self._cond.wait(self._mutex)
            if self._abort:
                self._mutex.unlock()
                return
            t, h = self._pending
            self._pending = None
            self._mutex.unlock()

            data = extract_frame(self.src, t, h)
            if not self._abort and data:
                self.frame_ready.emit(t, data)


class Timeline(QWidget):
    """Zeitleiste mit Playhead und In-/Out-Markern. In/Out lassen sich direkt
    per Drag&Drop verschieben, sonst scrubbt ein Klick den Playhead. Blauer
    Balken NUR im In–Out-Bereich. API bewusst slider-ähnlich
    (value/setValue/valueChanged/sliderPressed)."""
    valueChanged = Signal(int)
    sliderPressed = Signal()
    markersChanged = Signal(int, int, str)   # in, out, aktiver Marker ("in"/"out")
    PAD = 10
    GRAB = 9                                   # Fangradius für die Marker (px)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._max = 1
        self._val = 0
        self._in = 0
        self._out = 1
        self._drag = None      # None / "in" / "out" / "seek"
        self.setMinimumHeight(44)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    # slider-ähnliche API
    def setRange(self, lo, hi):
        self._max = max(1, hi)
        self._out = self._max
        self.update()

    def value(self):
        return self._val

    def setValue(self, v):
        v = max(0, min(self._max, int(v)))
        changed = v != self._val
        self._val = v
        self.update()
        if changed and not self.signalsBlocked():
            self.valueChanged.emit(v)

    def set_in_out(self, in_frame, out_frame):
        self._in, self._out = in_frame, out_frame
        self.update()

    # Geometrie
    def _x(self, frame):
        span = max(1, self.width() - 2 * self.PAD)
        return self.PAD + span * frame / self._max

    def _frame_at(self, xpix):
        span = max(1, self.width() - 2 * self.PAD)
        return round((xpix - self.PAD) / span * self._max)

    def _hit(self, x):
        din = abs(x - self._x(self._in))
        dout = abs(x - self._x(self._out))
        if din <= self.GRAB and din <= dout:
            return "in"
        if dout <= self.GRAB:
            return "out"
        return "seek"

    # Maus: In/Out-Marker ziehen, sonst Playhead scrubben
    def mousePressEvent(self, e):
        self.sliderPressed.emit()
        x = e.position().x()
        self._drag = self._hit(x)
        if self._drag == "seek":
            self.setValue(self._frame_at(x))
        else:
            self._drag_marker(x)

    def mouseMoveEvent(self, e):
        x = e.position().x()
        if (e.buttons() & Qt.MouseButton.LeftButton) and self._drag:
            if self._drag == "seek":
                self.setValue(self._frame_at(x))
            else:
                self._drag_marker(x)
        else:
            near = self._hit(x) in ("in", "out")
            self.setCursor(Qt.CursorShape.SplitHCursor if near
                           else Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, e):
        self._drag = None

    def _drag_marker(self, x):
        f = self._frame_at(x)
        if self._drag == "in":
            self._in = max(0, min(self._out - 1, f))
        else:
            self._out = max(self._in + 1, min(self._max, f))
        self.update()
        self.markersChanged.emit(self._in, self._out, self._drag)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        h = self.height()
        cy = h / 2
        th = 6
        x0 = self._x(0)
        x1 = self._x(self._max)
        ix = self._x(max(0, min(self._max, self._in)))
        ox = self._x(max(0, min(self._max, self._out)))

        # Grund-Track
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#2d3135"))
        p.drawRoundedRect(QRectF(x0, cy - th / 2, x1 - x0, th), 3, 3)
        # Blauer Balken NUR im In–Out-Bereich
        p.setBrush(QColor("#3d6fa5"))
        p.drawRoundedRect(QRectF(ix, cy - th / 2, max(2.0, ox - ix), th), 3, 3)
        # Marker als schlichte Linien (ohne Pfeile)
        p.setPen(QPen(QColor("#46c46a"), 3))      # In grün
        p.drawLine(QPointF(ix, 4), QPointF(ix, h - 4))
        p.setPen(QPen(QColor("#e0863d"), 3))      # Out orange
        p.drawLine(QPointF(ox, 4), QPointF(ox, h - 4))
        px = self._x(self._val)                   # Playhead weiß
        p.setPen(QPen(QColor("#f0f0f0"), 2))
        p.drawLine(QPointF(px, 6), QPointF(px, h - 6))


class TrimDialog(QDialog):
    """Set in/out point via FFmpeg frame scrubber (works with any codec)."""
    PLAY_H = 360          # kleinere, schnellere Frames während der Wiedergabe

    def __init__(self, src: str, info: dict, parent=None):
        super().__init__(parent)
        self.src = src
        self.duration = max(0.001, info.get("duration", 0.0))
        self.fps = info.get("fps", 0.0) or 25.0
        self.frames = info.get("frames", 0) or max(
            1, round(self.duration * self.fps))
        self.in_frame = 0
        self.out_frame = self.frames - 1
        self.result_range = None
        self.playing = False
        self._play_clock = QElapsedTimer()

        # Viewer ~2,5× (360→900), aber nie größer als der Bildschirm.
        vid_w = info.get("width", 0) or 16
        vid_h = info.get("height", 0) or 9
        avail = QApplication.primaryScreen().availableGeometry()
        self.view_h = max(360, min(900, int(avail.height() * 0.62)))
        win_w = min(avail.width() - 80,
                    int(self.view_h * vid_w / max(1, vid_h)) + 60)
        win_h = min(avail.height() - 80, self.view_h + 210)

        self.setWindowTitle(f"Set In/Out — {Path(src).name}")
        self.setModal(True)
        self._build_ui()
        self.resize(max(720, win_w), win_h)

        self.extractor = FrameExtractor(src, self.view_h, self)
        self.extractor.frame_ready.connect(self._on_frame)
        self.extractor.start()
        self._goto_frame(0)

    # ---------- UI ----------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.setContentsMargins(12, 12, 12, 12)

        self.preview = QLabel("Loading preview …")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(self.view_h)
        self.preview.setStyleSheet("background:#111; border:1px solid #44494e;")
        root.addWidget(self.preview, 1)

        self.slider = Timeline()
        self.slider.setRange(0, self.frames - 1)
        self.slider.set_in_out(self.in_frame, self.out_frame)
        self.slider.valueChanged.connect(self._slider_changed)
        self.slider.sliderPressed.connect(self._pause)
        self.slider.markersChanged.connect(self._on_markers)
        root.addWidget(self.slider)

        # Zeile 1: Go to In · Set In … ◀ Frame · Play · Frame ▶ … Set Out · Go to Out
        row1 = QHBoxLayout()
        self.goto_in_btn = QPushButton("Go to In")
        self.goto_in_btn.clicked.connect(lambda: self._goto_frame(self.in_frame))
        self.set_in_btn = QPushButton("Set In")
        self.set_in_btn.clicked.connect(self._set_in)
        self.prev_btn = QPushButton("◀ Frame")
        self.prev_btn.clicked.connect(lambda: self._step(-1))
        self.play_btn = QPushButton("▶ Play")
        self.play_btn.clicked.connect(self._toggle_play)
        self.next_btn = QPushButton("Frame ▶")
        self.next_btn.clicked.connect(lambda: self._step(1))
        self.set_out_btn = QPushButton("Set Out")
        self.set_out_btn.clicked.connect(self._set_out)
        self.goto_out_btn = QPushButton("Go to Out")
        self.goto_out_btn.clicked.connect(lambda: self._goto_frame(self.out_frame))
        row1.addWidget(self.goto_in_btn)
        row1.addWidget(self.set_in_btn)
        row1.addStretch(1)
        row1.addWidget(self.prev_btn)
        row1.addWidget(self.play_btn)
        row1.addWidget(self.next_btn)
        row1.addStretch(1)
        row1.addWidget(self.set_out_btn)
        row1.addWidget(self.goto_out_btn)
        root.addLayout(row1)

        # Zeile 2: Full clip … [Zeit + In/Out + Dauer] … Skip · Apply
        row2 = QHBoxLayout()
        self.full_btn = QPushButton("Full clip")
        self.full_btn.clicked.connect(self._use_full)
        self.info_label = QLabel()
        self.info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info_label.setStyleSheet("color:#c8ccd0;")
        self.skip_btn = QPushButton("Skip")
        self.skip_btn.clicked.connect(self.reject)
        self.ok_btn = QPushButton("Apply")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self._accept)
        row2.addWidget(self.full_btn)
        row2.addStretch(1)
        row2.addWidget(self.info_label)
        row2.addStretch(1)
        row2.addWidget(self.skip_btn)
        row2.addWidget(self.ok_btn)
        root.addLayout(row2)

        self._update_labels()

    # ---------- Navigation ----------
    def _slider_changed(self, val):
        self.extractor.request(val / self.fps)
        self._update_labels()

    def _goto_frame(self, frame):
        self._pause()
        frame = max(0, min(self.frames - 1, frame))
        self.slider.blockSignals(True)
        self.slider.setValue(frame)
        self.slider.blockSignals(False)
        self.extractor.request(frame / self.fps)
        self._update_labels()

    def _step(self, delta):
        self._goto_frame(self.slider.value() + delta)

    def _set_in(self):
        self.in_frame = self.slider.value()
        if self.out_frame <= self.in_frame:
            self.out_frame = min(self.frames - 1, self.in_frame + 1)
        self._update_labels()

    def _set_out(self):
        self.out_frame = self.slider.value()
        if self.in_frame >= self.out_frame:
            self.in_frame = max(0, self.out_frame - 1)
        self._update_labels()

    def _update_labels(self):
        cur = self.slider.value()
        self.slider.set_in_out(self.in_frame, self.out_frame)
        cur_tc = format_tc(cur / self.fps, self.fps)
        in_tc = format_tc(self.in_frame / self.fps, self.fps)
        out_tc = format_tc((self.out_frame + 1) / self.fps, self.fps)
        dur = (self.out_frame - self.in_frame + 1) / self.fps
        self.info_label.setText(
            f"{cur_tc}      In {in_tc}   →   Out {out_tc}      "
            f"Duration {dur:.2f}s")

    def _on_markers(self, in_frame, out_frame, which):
        """In/Out per Drag verschoben: übernehmen + gezogenes Frame zeigen."""
        self.in_frame, self.out_frame = in_frame, out_frame
        frame = in_frame if which == "in" else out_frame
        if self.extractor is not None:
            self.extractor.request(frame / self.fps, self.view_h)
        self._update_labels()

    # ---------- Wiedergabe (nicht realtime, frame-getrieben) ----------
    def _toggle_play(self):
        self._pause() if self.playing else self._play()

    def _play(self):
        if self.frames <= 1:
            return
        # Am Ende? Dann von In (bzw. Anfang) neu starten.
        if self.slider.value() >= self._play_end():
            self._goto_frame(self.in_frame if self.out_frame > self.in_frame else 0)
        self.playing = True
        self.play_btn.setText("⏸ Pause")
        self._request_play_frame(self.slider.value())

    def _pause(self):
        if not self.playing:
            return
        self.playing = False
        self.play_btn.setText("▶ Play")
        # aktuelles Frame nochmal scharf (view_h) nachladen
        self.extractor.request(self.slider.value() / self.fps, self.view_h)

    def _play_end(self):
        return self.out_frame if self.out_frame > self.in_frame else self.frames - 1

    def _request_play_frame(self, frame):
        self._play_clock.restart()
        self.extractor.request(frame / self.fps, self.PLAY_H)

    def _play_advance(self):
        if not self.playing:
            return
        nf = self.slider.value() + 1
        if nf > self._play_end() or nf >= self.frames:
            self._pause()
            return
        self.slider.blockSignals(True)
        self.slider.setValue(nf)
        self.slider.blockSignals(False)
        self._update_labels()
        self._request_play_frame(nf)

    # ---------- Vorschau ----------
    def _on_frame(self, t_sec, data):
        pm = QPixmap()
        if pm.loadFromData(data, "PNG"):
            self.preview.setPixmap(pm.scaled(
                self.preview.width(), self.preview.height(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))
        if self.playing:
            # nie schneller als Realtime; bei langsamer Extraktion eben langsamer
            interval = 1000.0 / self.fps
            delay = max(0, int(interval - self._play_clock.elapsed()))
            QTimer.singleShot(delay, self._play_advance)

    # ---------- Abschluss ----------
    def _use_full(self):
        self.result_range = (0.0, self.duration)
        self._finish()

    def _accept(self):
        # Out-Punkt inklusive → +1 Frame in Sekunden; auf Dauer begrenzen
        start = self.in_frame / self.fps
        end = min(self.duration, (self.out_frame + 1) / self.fps)
        if end <= start:
            QMessageBox.information(self, APP_NAME,
                                    "Out point must be after the in point.")
            return
        self.result_range = (start, end)
        self._finish()

    def _finish(self):
        self.playing = False
        self._stop_extractor()
        self.accept()

    def reject(self):
        self.playing = False
        self._stop_extractor()
        super().reject()

    def closeEvent(self, e):
        self.playing = False
        self._stop_extractor()
        super().closeEvent(e)

    def _stop_extractor(self):
        if self.extractor is not None:
            self.extractor.stop()
            self.extractor.wait(2000)
            self.extractor = None


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

DARK_QSS = """
QWidget { background: #232629; color: #e8e8e8; font-size: 13px; }
QComboBox, QLineEdit {
    background: #2d3135; border: 1px solid #44494e; border-radius: 4px;
    padding: 5px 8px; min-height: 20px;
}
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView { background: #2d3135; selection-background-color: #3d6fa5; }
QPushButton {
    background: #3a3f44; border: 1px solid #50565c; border-radius: 4px;
    padding: 6px 14px;
}
QPushButton:hover { background: #454b51; }
QPushButton:disabled { color: #777; }
QPushButton:checked { background: #3d6fa5; border-color: #4d84c4; }
QTreeWidget {
    background: #1d2023; border: 2px dashed #4a5056; border-radius: 8px;
}
QTreeWidget::item { padding: 4px 2px; }
QHeaderView::section {
    background: #2d3135; border: none; padding: 5px; font-weight: bold;
}
QProgressBar {
    background: #2d3135; border: 1px solid #44494e; border-radius: 4px;
    text-align: center; min-height: 16px;
}
QProgressBar::chunk { background: #3d8f5f; border-radius: 3px; }
"""


class DropList(QTreeWidget):
    files_dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setHeaderLabels(["File", "Status"])
        self.setRootIsDecorated(False)
        self.setSelectionMode(QTreeWidget.NoSelection)
        self.header().setStretchLastSection(False)
        self.header().resizeSection(0, 340)
        self.header().setSectionResizeMode(0, self.header().ResizeMode.Stretch)
        self.header().resizeSection(1, 170)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = []
        for url in e.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.is_dir():
                paths += sorted(str(f) for f in p.iterdir()
                                if f.suffix.lower() in VIDEO_EXTS)
            elif p.suffix.lower() in VIDEO_EXTS:
                paths.append(str(p))
        if paths:
            self.files_dropped.emit(paths)
        e.acceptProposedAction()


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.setMinimumSize(QSize(560, 480))
        self.settings = make_settings()
        self.worker = None
        self._row_counter = 0
        self._items = {}          # row_id -> QTreeWidgetItem
        self._suffix_dirty = False
        self._reserved = set()    # bereits vergebene _NN-Ausgabepfade
        self._build_ui()
        self._restore_settings()

    # ---------- UI ----------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.setContentsMargins(14, 14, 14, 14)

        title = QLabel("Drop clips here — done.")
        f = QFont()
        f.setPointSize(13)
        f.setBold(True)
        title.setFont(f)
        root.addWidget(title)

        row = QHBoxLayout()
        row.addWidget(QLabel("Format:"))
        self.preset_box = QComboBox()
        for p in PRESETS:
            self.preset_box.addItem(p.label, p.key)
        self.preset_box.currentIndexChanged.connect(self._preset_changed)
        row.addWidget(self.preset_box, 2)

        row.addWidget(QLabel("Resolution:"))
        self.res_box = QComboBox()
        for key, label, _ in RESOLUTIONS:
            self.res_box.addItem(label, key)
        row.addWidget(self.res_box, 1)
        root.addLayout(row)

        prow = QHBoxLayout()
        prow.addWidget(QLabel("Suffix:"))
        self.suffix_edit = QLineEdit(PRESETS[0].suffix)
        self.suffix_edit.textEdited.connect(self._suffix_edited)
        prow.addWidget(self.suffix_edit, 1)
        self.trim_btn = QPushButton("Set In/Out")
        self.trim_btn.setCheckable(True)
        self.trim_btn.setToolTip(
            "When active, dropping a clip opens a window to set an in/out "
            "point per clip. Outputs are numbered _01, _02 …")
        prow.addWidget(self.trim_btn)
        root.addLayout(prow)

        crow = QHBoxLayout()
        self.cfr_check = QCheckBox("Snap 29.97 / 59.94 → 30 / 60 fps (CFR)")
        self.cfr_check.setChecked(True)
        self.cfr_check.setToolTip(
            "Convert variable / 29.97 / 59.94 fps clips to exactly 30 or 60 fps "
            "constant frame rate — no dropped frames (length may change slightly, "
            "audio is kept in sync). Other rates (24/25/50) are left untouched.")
        self.audio_check = QCheckBox("Include audio")
        self.audio_check.setChecked(True)
        self.audio_check.setToolTip(
            "Transcode the audio track into the output (ProRes → PCM, H.264 → AAC). "
            "Uncheck for silent video (e.g. Nuke plates).")
        crow.addWidget(self.cfr_check)
        crow.addSpacing(16)
        crow.addWidget(self.audio_check)
        crow.addStretch(1)
        root.addLayout(crow)

        erow = QHBoxLayout()
        erow.addWidget(QLabel("EXR sequence:"))
        self.aces_src_box = QComboBox()
        for key, label in ACES_SOURCES:
            self.aces_src_box.addItem(label, key)
        erow.addWidget(self.aces_src_box, 2)
        erow.addWidget(QLabel("→"))
        self.aces_disp_box = QComboBox()
        for key, label in ACES_DISPLAYS:
            self.aces_disp_box.addItem(label, key)
        erow.addWidget(self.aces_disp_box, 2)
        erow.addWidget(QLabel("at"))
        self.fps_box = QComboBox()
        for key, label in SEQ_FPS:
            self.fps_box.addItem(label, key)
        self.fps_box.setCurrentIndex(self.fps_box.findData("24"))
        erow.addWidget(self.fps_box, 1)
        erow.addWidget(QLabel("fps"))
        tip = ("Drop an EXR sequence (or any frame of it) to render a video with "
               "the ACES 2.0 SDR output transform (100 nits).\n"
               "Source: colour space of the EXR frames. Display: output encoding "
               "(sRGB or Rec.709 / BT.1886).\n"
               "Use the Format list for H.264 MP4 or ProRes QuickTime. "
               "Trim and audio don't apply to sequences.")
        for w in (self.aces_src_box, self.aces_disp_box, self.fps_box):
            w.setToolTip(tip)
        root.addLayout(erow)

        self.drop_list = DropList()
        self.drop_list.files_dropped.connect(self.add_files)
        root.addWidget(self.drop_list, 1)

        self.total_bar = QProgressBar()
        self.total_bar.setValue(0)
        self.total_bar.setFormat("Ready")
        root.addWidget(self.total_bar)

        brow = QHBoxLayout()
        self.clear_btn = QPushButton("Clear list")
        self.clear_btn.clicked.connect(self.clear_list)
        self.stop_btn = QPushButton("Cancel")
        self.stop_btn.clicked.connect(self.stop_all)
        self.stop_btn.setEnabled(False)
        brow.addWidget(self.clear_btn)
        brow.addStretch(1)
        brow.addWidget(self.stop_btn)
        root.addLayout(brow)

        hint = QLabel("Output: same folder, same name with suffix appended. "
                      "Existing files are never overwritten.")
        hint.setStyleSheet("color:#9aa0a6; font-size:11px;")
        root.addWidget(hint)

        hint2 = QLabel("SVG / WebP → PNG with alpha (SVG at 4K). EXR sequences → "
                       "ACES to sRGB / Rec.709 video (no trim, no audio).")
        hint2.setStyleSheet("color:#9aa0a6; font-size:11px;")
        root.addWidget(hint2)

    # ---------- Einstellungen ----------
    def _restore_settings(self):
        key = self.settings.value("preset", PRESETS[0].key)
        idx = self.preset_box.findData(key)
        if idx >= 0:
            self.preset_box.setCurrentIndex(idx)
        res = self.settings.value("resolution", "native")
        idx = self.res_box.findData(res)
        if idx >= 0:
            self.res_box.setCurrentIndex(idx)
        self.suffix_edit.setText(self._current_preset().suffix)
        self.trim_btn.setChecked(
            str(self.settings.value("trim_mode", "false")).lower() == "true")
        self.cfr_check.setChecked(
            str(self.settings.value("cfr_snap", "true")).lower() == "true")
        self.audio_check.setChecked(
            str(self.settings.value("audio_on", "true")).lower() == "true")
        for box, key, default in ((self.aces_src_box, "aces_src", "acescg"),
                                  (self.aces_disp_box, "aces_display", "srgb"),
                                  (self.fps_box, "seq_fps", "24")):
            idx = box.findData(self.settings.value(key, default))
            if idx >= 0:
                box.setCurrentIndex(idx)
        self._update_controls_enabled()

    def closeEvent(self, e):
        self.settings.setValue("preset", self.preset_box.currentData())
        self.settings.setValue("resolution", self.res_box.currentData())
        self.settings.setValue("trim_mode", self.trim_btn.isChecked())
        self.settings.setValue("cfr_snap", self.cfr_check.isChecked())
        self.settings.setValue("audio_on", self.audio_check.isChecked())
        self.settings.setValue("aces_src", self.aces_src_box.currentData())
        self.settings.setValue("aces_display", self.aces_disp_box.currentData())
        self.settings.setValue("seq_fps", self.fps_box.currentData())
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(3000)
        e.accept()

    # ---------- Logik ----------
    def _current_preset(self) -> Preset:
        key = self.preset_box.currentData()
        return next(p for p in PRESETS if p.key == key)

    def _preset_changed(self):
        if not self._suffix_dirty:
            self.suffix_edit.setText(self._current_preset().suffix)
        self._update_controls_enabled()

    def _update_controls_enabled(self):
        # Auflösung/CFR/Audio-Toggle sind bei reinen Audio-Presets ohne Funktion
        audio_only = self._current_preset().audio_only
        self.res_box.setEnabled(not audio_only)
        self.cfr_check.setEnabled(not audio_only)
        self.audio_check.setEnabled(not audio_only)

    def _suffix_edited(self):
        self._suffix_dirty = True

    def add_files(self, paths):
        preset = self._current_preset()
        res_key = self.res_box.currentData()
        suffix = self.suffix_edit.text().strip() or preset.suffix
        suffix = re.sub(r'[\\/:*?"<>|]', "_", suffix)
        trim = self.trim_btn.isChecked()
        cfr = self.cfr_check.isChecked()
        audio = self.audio_check.isChecked()

        # EXR-Frames zu Sequenzen bündeln (kein Trim); der Rest läuft wie bisher.
        paths, sequences = find_exr_sequences(paths)

        # Bei aktivem Trim-Modus zuerst pro Datei den In/Out-Dialog abfragen.
        prepared = []   # (path, start, end, out_path)
        for path in paths:
            if Path(path).suffix.lower() in IMAGE_EXTS:
                prepared.append((path, None, None, None))  # WebP/SVG → PNG, kein Trim
                continue
            if not trim:
                prepared.append((path, None, None, None))
                continue
            info = probe(path)
            if not info.get("has_video"):
                QMessageBox.warning(self, APP_NAME,
                                    f"No video track:\n{Path(path).name}")
                continue
            dlg = TrimDialog(path, info, self)
            if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_range:
                continue  # übersprungen
            start, end = dlg.result_range
            out_path = numbered_output(Path(path), suffix, preset.container,
                                       self._reserved)
            prepared.append((path, start, end, out_path))

        if not prepared and not sequences:
            return

        if self.worker is None or not self.worker.isRunning():
            self.worker = ConvertWorker(self)
            self.worker.progress.connect(self._on_progress)
            self.worker.job_started.connect(self._on_started)
            self.worker.job_done.connect(self._on_done)
            self.worker.all_done.connect(self._on_all_done)
            fresh = True
        else:
            fresh = False

        for path, start, end, out_path in prepared:
            self._row_counter += 1
            rid = self._row_counter
            item = QTreeWidgetItem([Path(path).name, "Waiting …"])
            item.setToolTip(0, path)
            if start is not None:
                item.setText(0, f"{Path(path).name}  ✂")
                item.setToolTip(0, f"{path}\nRange {start:.2f}s – {end:.2f}s")
            self.drop_list.addTopLevelItem(item)
            self._items[rid] = item
            self.worker.add(Job(src=path, preset=preset, res_key=res_key,
                                suffix=suffix, row_id=rid, out_path=out_path,
                                start=start, end=end, cfr=cfr, audio=audio))

        for seq in sequences:
            self._row_counter += 1
            rid = self._row_counter
            item = QTreeWidgetItem([seq["name"], "Waiting …"])
            item.setToolTip(0, f"{seq['first']}\n{seq['count']} frame(s)")
            self.drop_list.addTopLevelItem(item)
            self._items[rid] = item
            self.worker.add(Job(
                src=str(seq["first"]), preset=preset, res_key=res_key,
                suffix=suffix, row_id=rid, seq=seq,
                aces_src=self.aces_src_box.currentData(),
                aces_display=self.aces_disp_box.currentData(),
                fps=self.fps_box.currentData()))

        self.stop_btn.setEnabled(True)
        self.total_bar.setFormat("Converting … %p%")
        if fresh:
            self.worker.start()

    def clear_list(self):
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, APP_NAME,
                                    "Please cancel or wait until everything is finished.")
            return
        self.drop_list.clear()
        self._items.clear()
        self.total_bar.setValue(0)
        self.total_bar.setFormat("Ready")

    def stop_all(self):
        if self.worker:
            self.worker.stop()

    # ---------- Worker-Signale ----------
    def _on_started(self, rid, outname):
        item = self._items.get(rid)
        if item:
            item.setText(1, "0 %")
            item.setToolTip(1, f"→ {outname}")

    def _on_progress(self, rid, pct):
        item = self._items.get(rid)
        if item:
            item.setText(1, f"{pct} %")
        done = sum(1 for it in self._items.values()
                   if it.text(1).startswith(("✓", "✗")))
        total = len(self._items)
        if total:
            self.total_bar.setValue(int((done * 100 + pct) / total))

    def _on_done(self, rid, ok, msg):
        item = self._items.get(rid)
        if item:
            if ok:
                item.setText(1, f"✓ done")
                item.setToolTip(1, msg)
                item.setForeground(1, Qt.GlobalColor.green)
            else:
                item.setText(1, f"✗ {msg[:60]}")
                item.setToolTip(1, msg)
                item.setForeground(1, Qt.GlobalColor.red)

    def _on_all_done(self):
        self.stop_btn.setEnabled(False)
        ok = sum(1 for it in self._items.values() if it.text(1).startswith("✓"))
        fail = sum(1 for it in self._items.values() if it.text(1).startswith("✗"))
        self.total_bar.setValue(100)
        self.total_bar.setFormat(f"Done – {ok} ok"
                                 + (f", {fail} failed" if fail else ""))


def main():
    app = QApplication(sys.argv)
    app.setStyle(QStyleFactory.create("Fusion"))
    app.setStyleSheet(DARK_QSS)
    app.setApplicationName(APP_NAME)

    icon_path = resource_dir() / "clipconvert.ico"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))

    win = MainWindow()
    win.resize(620, 560)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
