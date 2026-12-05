# Third-party notices

ClipConvert itself is MIT-licensed (see `LICENSE`). The installer and the
portable ZIP in the GitHub releases additionally contain the third-party
software listed below, each under its own license.

## FFmpeg (bundled, `bin\ffmpeg.exe` and `bin\ffprobe.exe`)

- Build: FFmpeg 8.1.2 "essentials" build for Windows by gyan.dev
  (<https://www.gyan.dev/ffmpeg/builds/>), configured with `--enable-gpl --enable-version3`.
- License: **GNU General Public License, version 3 or later** (GPLv3+).
  Full text: <https://www.gnu.org/licenses/gpl-3.0.html> and in the file
  `bin\LICENSE` that ships next to `ffmpeg.exe`.
- FFmpeg is copyright (c) 2000-2026 the FFmpeg developers.
  Project page and legal notes: <https://ffmpeg.org/> and <https://ffmpeg.org/legal.html>
- **Source code:** the complete corresponding source of FFmpeg is available at
  <https://ffmpeg.org/download.html> (release 8.1.2 and git tags) and, for the
  exact build used here, via the links on <https://www.gyan.dev/ffmpeg/builds/>.
  The build also contains third-party libraries (for example x264 for H.264);
  their licenses are listed in the build's own `LICENSE` / `README` on the
  page above.
- ClipConvert starts FFmpeg as a separate program (command line, no linking).
  The FFmpeg binaries are not modified.

If you cannot find the source for the build you received, open an issue in
this repository.

## Python packages (inside the PyInstaller build)

| Package | License | Notes |
|---|---|---|
| PySide6 / Qt for Python (incl. QtSvg) | LGPL-3.0 | dynamically linked, replaceable DLLs in `_internal\` |
| Pillow | MIT-CMU (HPND) | WebP decoding |
| PyInstaller | GPL-2.0 with bootloader exception | the exception permits distributing the bundled app under any license |
| Python | PSF License | |

## ACES color transform (`luts\*.cube`)

The 3D/1D LUTs in `luts\` are generated offline by `tools/bake_aces_luts.py`
with OpenColorIO (BSD-3-Clause, <https://opencolorio.org/>) from the Academy's
ACES 2.0 OCIO config (`cg-config-v4.0.0_aces-v2.0_ocio-v2.5`, built into
OpenColorIO; license and details at
<https://github.com/AcademySoftwareFoundation/OpenColorIO-Config-ACES>).
ACES is a trademark of the Academy of Motion Picture Arts and Sciences.
OpenColorIO is only needed to re-bake the LUTs, it is not part of the shipped app.
