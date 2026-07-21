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

from PySide6.QtCore import Qt, QThread, Signal, QSettings, QSize
from PySide6.QtGui import QIcon, QFont
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QLineEdit, QPushButton, QTreeWidget, QTreeWidgetItem, QProgressBar,
    QMessageBox, QStyleFactory,
)

APP_NAME = "ClipConvert"
APP_VERSION = "1.1.0"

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
        label="ProRes 4444  (mit Alpha)",
        suffix="_prores4444",
        container=".mov",
        video_args=["-c:v", "prores_ks", "-profile:v", "4",
                    "-vendor", "apl0", "-qscale:v", "9"],
        audio_args=["-c:a", "pcm_s16le"],
        pix_fmt="",  # yuva444p10le wenn Quelle Alpha hat, sonst yuv444p10le
    ),
    Preset(
        key="h264_low",
        label="H.264 – kleine Bitrate",
        suffix="_h264_klein",
        container=".mp4",
        video_args=["-c:v", "libx264", "-preset", "slow", "-crf", "26",
                    "-movflags", "+faststart"],
        audio_args=["-c:a", "aac", "-b:a", "160k"],
        pix_fmt="yuv420p",
    ),
    Preset(
        key="h264_med",
        label="H.264 – mittlere Bitrate",
        suffix="_h264_mittel",
        container=".mp4",
        video_args=["-c:v", "libx264", "-preset", "slow", "-crf", "21",
                    "-movflags", "+faststart"],
        audio_args=["-c:a", "aac", "-b:a", "192k"],
        pix_fmt="yuv420p",
    ),
    Preset(
        key="h264_high",
        label="H.264 – hohe Bitrate",
        suffix="_h264_hoch",
        container=".mp4",
        video_args=["-c:v", "libx264", "-preset", "slow", "-crf", "16",
                    "-movflags", "+faststart"],
        audio_args=["-c:a", "aac", "-b:a", "256k"],
        pix_fmt="yuv420p",
    ),
]

RESOLUTIONS = [
    ("native", "Nativ (wie Quelle)", None),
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
            "has_video": False}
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
    return info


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


def build_command(src: str, preset: Preset, res_key: str,
                  suffix: str, info: dict) -> tuple:
    """Erzeugt (ffmpeg-Kommando, Ausgabepfad)."""
    src_path = Path(src)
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

    cmd = [FFMPEG, "-hide_banner", "-y", "-i", src,
           "-map", "0:v:0", "-map", "0:a?",
           *preset.video_args, "-pix_fmt", pix_fmt]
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
            self.job_done.emit(job.row_id, False, "Keine Videospur gefunden")
            return
        duration = info.get("duration", 0.0)
        cmd, out_path = build_command(job.src, job.preset, job.res_key,
                                      job.suffix, info)
        job.out_path = out_path
        self.job_started.emit(job.row_id, out_path.name)

        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.job_done.emit(job.row_id, False, f"FFmpeg-Start fehlgeschlagen: {exc}")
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
            self.job_done.emit(job.row_id, False, "Abgebrochen")
        elif rc == 0:
            self.progress.emit(job.row_id, 100)
            self.job_done.emit(job.row_id, True, out_path.name)
        else:
            out_path.unlink(missing_ok=True)
            last = [l for l in stderr_tail.strip().splitlines() if l.strip()]
            self.job_done.emit(job.row_id, False,
                               last[-1] if last else f"FFmpeg-Fehler (Code {rc})")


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
        self.setHeaderLabels(["Datei", "Status"])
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
        self._build_ui()
        self._restore_settings()

    # ---------- UI ----------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.setContentsMargins(14, 14, 14, 14)

        title = QLabel("Clips hier reinziehen – fertig.")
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

        row.addWidget(QLabel("Auflösung:"))
        self.res_box = QComboBox()
        for key, label, _ in RESOLUTIONS:
            self.res_box.addItem(label, key)
        row.addWidget(self.res_box, 1)
        root.addLayout(row)

        prow = QHBoxLayout()
        prow.addWidget(QLabel("Namenszusatz:"))
        self.suffix_edit = QLineEdit(PRESETS[0].suffix)
        self.suffix_edit.textEdited.connect(self._suffix_edited)
        prow.addWidget(self.suffix_edit, 1)
        prow.addStretch(2)
        root.addLayout(prow)

        self.drop_list = DropList()
        self.drop_list.files_dropped.connect(self.add_files)
        root.addWidget(self.drop_list, 1)

        self.total_bar = QProgressBar()
        self.total_bar.setValue(0)
        self.total_bar.setFormat("Bereit")
        root.addWidget(self.total_bar)

        brow = QHBoxLayout()
        self.clear_btn = QPushButton("Liste leeren")
        self.clear_btn.clicked.connect(self.clear_list)
        self.stop_btn = QPushButton("Abbrechen")
        self.stop_btn.clicked.connect(self.stop_all)
        self.stop_btn.setEnabled(False)
        brow.addWidget(self.clear_btn)
        brow.addStretch(1)
        brow.addWidget(self.stop_btn)
        root.addLayout(brow)

        hint = QLabel("Ausgabe: gleicher Ordner, gleicher Name mit Zusatz hinten. "
                      "Vorhandene Dateien werden nicht überschrieben.")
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

    def closeEvent(self, e):
        self.settings.setValue("preset", self.preset_box.currentData())
        self.settings.setValue("resolution", self.res_box.currentData())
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

        if self.worker is None or not self.worker.isRunning():
            self.worker = ConvertWorker(self)
            self.worker.progress.connect(self._on_progress)
            self.worker.job_started.connect(self._on_started)
            self.worker.job_done.connect(self._on_done)
            self.worker.all_done.connect(self._on_all_done)
            fresh = True
        else:
            fresh = False

        for path in paths:
            self._row_counter += 1
            rid = self._row_counter
            item = QTreeWidgetItem([Path(path).name, "Wartet …"])
            item.setToolTip(0, path)
            self.drop_list.addTopLevelItem(item)
            self._items[rid] = item
            self.worker.add(Job(src=path, preset=preset, res_key=res_key,
                                suffix=suffix, row_id=rid))

        self.stop_btn.setEnabled(True)
        self.total_bar.setFormat("Konvertiere … %p%")
        if fresh:
            self.worker.start()

    def clear_list(self):
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, APP_NAME,
                                    "Bitte erst abbrechen oder warten, bis alles fertig ist.")
            return
        self.drop_list.clear()
        self._items.clear()
        self.total_bar.setValue(0)
        self.total_bar.setFormat("Bereit")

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
                item.setText(1, f"✓ fertig")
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
        self.total_bar.setFormat(f"Fertig – {ok} ok"
                                 + (f", {fail} Fehler" if fail else ""))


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
