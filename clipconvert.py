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
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import (Qt, QThread, Signal, QSettings, QSize, QMutex,
                            QWaitCondition, QTimer, QElapsedTimer, QRectF,
                            QPointF)
from PySide6.QtGui import QIcon, QFont, QPixmap, QPainter, QColor, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QLineEdit, QPushButton, QTreeWidget, QTreeWidgetItem, QProgressBar,
    QMessageBox, QStyleFactory, QDialog, QSizePolicy,
)

APP_NAME = "ClipConvert"
APP_VERSION = "1.5.0"

VIDEO_EXTS = {
    ".mov", ".mp4", ".m4v", ".mxf", ".avi", ".mkv", ".webm", ".mpg", ".mpeg",
    ".mts", ".m2ts", ".m2v", ".wmv", ".flv", ".vob", ".ts", ".mp4v", ".3gp",
    ".dv", ".y4m", ".ogv", ".gif",
}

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
            "has_video": False, "fps": 0.0, "frames": 0}
    try:
        info["duration"] = float(data.get("format", {}).get("duration", 0.0))
    except (TypeError, ValueError):
        pass
    for s in data.get("streams", []):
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
    if info["fps"] > 0 and info["duration"] > 0:
        info["frames"] = max(1, round(info["duration"] * info["fps"]))
    return info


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


def build_command(src: str, preset: Preset, res_key: str,
                  suffix: str, info: dict, out_path: Path = None,
                  start: float = None, end: float = None) -> tuple:
    """Erzeugt (ffmpeg-Kommando, Ausgabepfad).

    out_path: fertigen Pfad vorgeben (statt selbst zu berechnen).
    start/end (Sekunden): nur diesen Bereich rendern (In/Out-Trim).
    """
    src_path = Path(src)
    if out_path is None:
        out_path = unique_output(
            src_path.with_name(f"{src_path.stem}{suffix}{preset.container}"))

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

    cmd = [FFMPEG, "-hide_banner", "-y"]
    if start is not None:  # schneller, framegenauer Seek beim Re-Encode
        cmd += ["-ss", f"{max(0.0, start):.3f}"]
    cmd += ["-i", src, "-map", "0:v:0", "-map", "0:a?"]
    if start is not None and end is not None and end > start:
        cmd += ["-t", f"{end - start:.3f}"]  # Output-Timeline startet bei 0
    cmd += [*preset.video_args, "-pix_fmt", pix_fmt]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    cmd += [*preset.audio_args,
            "-map_metadata", "0",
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
        info = probe(job.src)
        if not info.get("has_video"):
            self.job_done.emit(job.row_id, False, "No video track found")
            return
        if job.start is not None and job.end is not None:
            duration = max(0.001, job.end - job.start)
        else:
            duration = info.get("duration", 0.0)
        cmd, out_path = build_command(job.src, job.preset, job.res_key,
                                      job.suffix, info, out_path=job.out_path,
                                      start=job.start, end=job.end)
        job.out_path = out_path
        self.job_started.emit(job.row_id, out_path.name)

        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.job_done.emit(job.row_id, False, f"FFmpeg failed to start: {exc}")
            return

        for line in self._proc.stdout:
            if self._stop:
                break
            m = re.match(r"out_time_ms=(\d+)", line)
            if m and duration > 0:
                pct = min(99, int(int(m.group(1)) / 10000 / duration))
                self.progress.emit(job.row_id, pct)

        stderr_tail = self._proc.stderr.read()[-2000:] if self._proc.stderr else ""
        rc = self._proc.wait()
        self._proc = None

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

        # Zeile 1: Frame zurück · Play · Frame vor – mittig unter dem Player
        pos = QHBoxLayout()
        self.prev_btn = QPushButton("◀ Frame")
        self.prev_btn.clicked.connect(lambda: self._step(-1))
        self.play_btn = QPushButton("▶ Play")
        self.play_btn.clicked.connect(self._toggle_play)
        self.next_btn = QPushButton("Frame ▶")
        self.next_btn.clicked.connect(lambda: self._step(1))
        pos.addStretch(1)
        pos.addWidget(self.prev_btn)
        pos.addWidget(self.play_btn)
        pos.addWidget(self.next_btn)
        pos.addStretch(1)
        root.addLayout(pos)

        # Zeile 2: Go to In · Set In … [Zeit + In/Out] … Set Out · Go to Out
        mark = QHBoxLayout()
        self.goto_in_btn = QPushButton("Go to In")
        self.goto_in_btn.clicked.connect(lambda: self._goto_frame(self.in_frame))
        self.set_in_btn = QPushButton("Set In")
        self.set_in_btn.clicked.connect(self._set_in)
        self.info_label = QLabel()
        self.info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info_label.setStyleSheet("color:#c8ccd0;")
        self.set_out_btn = QPushButton("Set Out")
        self.set_out_btn.clicked.connect(self._set_out)
        self.goto_out_btn = QPushButton("Go to Out")
        self.goto_out_btn.clicked.connect(lambda: self._goto_frame(self.out_frame))
        mark.addWidget(self.goto_in_btn)
        mark.addWidget(self.set_in_btn)
        mark.addStretch(1)
        mark.addWidget(self.info_label)
        mark.addStretch(1)
        mark.addWidget(self.set_out_btn)
        mark.addWidget(self.goto_out_btn)
        root.addLayout(mark)

        btn = QHBoxLayout()
        self.full_btn = QPushButton("Full clip")
        self.full_btn.clicked.connect(self._use_full)
        self.skip_btn = QPushButton("Skip")
        self.skip_btn.clicked.connect(self.reject)
        self.ok_btn = QPushButton("Apply")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self._accept)
        btn.addWidget(self.full_btn)
        btn.addStretch(1)
        btn.addWidget(self.skip_btn)
        btn.addWidget(self.ok_btn)
        root.addLayout(btn)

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

    def closeEvent(self, e):
        self.settings.setValue("preset", self.preset_box.currentData())
        self.settings.setValue("resolution", self.res_box.currentData())
        self.settings.setValue("trim_mode", self.trim_btn.isChecked())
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

    def _suffix_edited(self):
        self._suffix_dirty = True

    def add_files(self, paths):
        preset = self._current_preset()
        res_key = self.res_box.currentData()
        suffix = self.suffix_edit.text().strip() or preset.suffix
        suffix = re.sub(r'[\\/:*?"<>|]', "_", suffix)
        trim = self.trim_btn.isChecked()

        # Bei aktivem Trim-Modus zuerst pro Datei den In/Out-Dialog abfragen.
        prepared = []   # (path, start, end, out_path)
        for path in paths:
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

        if not prepared:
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
                                start=start, end=end))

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
