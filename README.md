# ClipConvert

Kleiner Drag&Drop-Videokonverter auf FFmpeg-Basis – als einfacher Ersatz für
Adobe Media Encoder bei Standard-Konvertierungen.

## Funktionen

- **Clips ins Fenster ziehen** (einzelne Dateien oder ganze Ordner) – Konvertierung startet sofort
- **Formate:**
  - ProRes 422 HQ (optimal für Nuke, 10 bit, `.mov`)
  - ProRes 4444 (mit Alpha, falls die Quelle Alpha hat, `.mov`)
  - H.264 in kleiner / mittlerer / hoher Bitrate (`.mp4`)
  - MP3 (nur Ton, 320 kbps) und WAV (nur Ton, PCM 24 bit)
- **Auflösung:** nativ, 1080p oder 4K UHD (Seitenverhältnis bleibt erhalten)
- **CFR 30/60** (Checkbox, standardmäßig an): Clips mit 29,97/59,94 fps oder
  variabler Framerate werden auf exakt 30 bzw. 60 fps CFR konformiert – **ohne
  Framedrop** (jedes Frame bleibt, Länge ändert sich minimal, Ton bleibt synchron).
  Andere Raten (24/25/50) bleiben unberührt.
- Ausgabe: **gleicher Ordner, gleicher Name mit Namenszusatz hinten**
  (z.B. `clip_prores.mov` – der Zusatz ist anpassbar)
- **Set In/Out** (Toggle): Beim Reinziehen öffnet sich pro Clip ein großes
  Fenster mit Frame-Scrubber und **Play-Button** (FFmpeg-Vorschau, framegenau,
  funktioniert mit ProRes/MXF/allem). In- und Out-Punkt setzen, nur dieser
  Bereich wird gerendert. Getrimmte Ausgaben werden durchnummeriert
  (`clip_prores_01.mov`, `_02`, `_03` …) – erneutes Reinziehen überschreibt nichts.
- Oberfläche komplett in **Englisch**.
- Timeline zeigt **In-/Out-Marker** und den blauen Balken nur im gewählten
  Bereich; In-/Out-Marker lassen sich direkt **per Drag&Drop** verschieben.
- **Ton** wird standardmäßig mitkonvertiert (ProRes → PCM, H.264 → AAC);
  Checkbox **„Include audio"** zum Abschalten (z.B. für stumme Nuke-Plates).
- **WebP → PNG**: Wird eine `.webp`-Datei reingezogen, wird sie zu **PNG mit
  Alpha** gewandelt (statisch → eine PNG, animiert → PNG-Sequenz). Presets/
  Auflösung/Trim gelten dafür nicht.
- **SVG → PNG in 4K**: `.svg`/`.svgz` werden zu **PNG mit Alpha** gerendert,
  standardmäßig eingepasst in **3840×2160** (Seitenverhältnis bleibt, es wird
  auch hochskaliert – Vektor bleibt scharf). Bei Auflösung „1080p" wird in
  1920×1080 gerendert. Ausgabe `name.png` neben der Quelle, Hintergrund
  transparent. Presets/Trim gelten dafür nicht.
- **EXR-Sequenz → Video (ACES → sRGB / Rec.709)**: EXR-Frames (ein Frame, mehrere
  oder ein ganzer Ordner) werden zu einer Sequenz gebündelt und mit der
  **ACES-2.0-SDR-Transformation (100 nits)** in ein Video gewandelt – derselbe
  Output-Transform wie in Nuke 17 mit ACES-2.0-Config.
  - Quelle: **ACEScg (AP1)** oder **ACES2065-1 (AP0)**
  - Display: **sRGB** oder **Rec.709 (BT.1886)** – das Video wird passend getaggt
    (BT.709, tv-range, Transfer sRGB bzw. BT.709)
  - Ausgabe über die normale Formatliste: **H.264 MP4** oder **ProRes
    (QuickTime .mov)**; Bildrate frei wählbar (Default 24)
  - Auflösung nativ / 1080p / 4K; Alpha wird nicht übernommen; Lücken in der
    Sequenz werden als Fehler gemeldet. Trim und Audio gelten dafür nicht.
  - Ausgabe `name_<suffix>.mp4` im Ordner der Frames (ohne Bildnummer)
- Vorhandene Dateien werden nie überschrieben (`_1`, `_2`, … wird angehängt)

## Entwicklung

```
py clipconvert.py
```

Benötigt Python 3.10+, PySide6 (inkl. QtSvg für SVG→PNG), Pillow (für WebP→PNG) und
`bin\ffmpeg.exe` / `bin\ffprobe.exe`
(FFmpeg-Build von https://www.gyan.dev/ffmpeg/builds/) sowie den Ordner `luts\`
(ACES-LUTs, siehe unten).

### ACES-LUTs (`luts\`)

FFmpeg hat keinen OCIO-Filter. Die ACES-Transformation wird deshalb einmalig mit
OpenColorIO als 3D-LUT gebacken und zur Laufzeit per `lut1d` (ACEScct-Shaper) +
`lut3d` angewendet; ACES2065-1 geht vorher exakt per Matrix nach ACEScg. Die
fertigen Dateien liegen im Repo (`luts\*.cube`, ~17 MB) – OpenColorIO ist zur
Laufzeit **nicht** nötig. Neu backen (nur bei Änderungen, braucht
`pip install opencolorio numpy`):

```
py tools\bake_aces_luts.py --size 65
```

Basis ist die OCIO-Built-in-Config `cg-config-v4.0.0_aces-v2.0_ocio-v2.5`
(braucht `opencolorio` >= 2.5; View „ACES 2.0 – SDR 100 nits (Rec.709)“ auf den
Displays „sRGB – Display“ bzw. „Rec.1886 Rec.709 – Display“). Es gibt bewusst nur
ACES 2.0, keine ACES-1.x-Variante. Die ACES-2.0-Kurve rollt sehr weich in Weiß
(Szenenwert 16 → Code 249, erst ab ~128 → 255), deshalb reicht der Shaper bis 128;
höhere Werte werden auf Weiß geklemmt.

Gemessen gegen die OCIO-Referenz (Ende-zu-Ende über FFmpeg, 8-Bit-Codes):
- Testfelder (H.264 und ProRes): neutral max. ~1,2 Codes, farbig max. ~1,4 (sRGB)
  bzw. ~3,7 (Rec.709, reines Blau 0/0/0,18)
- 512×512 Zufallsfarben: natürliche Farben max. 1,2 (99,9 % unter 0,6),
  gesättigte max. 3,6 (99,9 % unter 1,0). Stark übersättigte Extremfarben
  außerhalb des Display-Gamuts weichen mehr ab (bis ~13 Codes sRGB, ~23 Rec.709;
  LUT-Näherung des Gamut-Mappings). Größere LUTs (97³) halbieren den Fehler bei
  gesättigten Farben (3,6 → 1,6), bei den Extremfarben bringen sie nur ~25 %, und
  sie kosten 51 statt 15 MB – deshalb bleibt es bei 65³.

## Build & Weitergabe

```powershell
# 1. EXE bauen
py -m PyInstaller --noconfirm --clean --windowed --name ClipConvert --icon clipconvert.ico clipconvert.py

# 2. FFmpeg, ACES-LUTs und Lizenzdateien in den Build kopieren
Copy-Item bin -Destination dist\ClipConvert -Recurse
Copy-Item luts -Destination dist\ClipConvert -Recurse
Copy-Item LICENSE, THIRD_PARTY_NOTICES.md -Destination dist\ClipConvert

# 3. Installer bauen (Inno Setup 6)
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" installer.iss
```

Der fertige Installer liegt danach in `installer_out\ClipConvert-Setup-x.x.x.exe` –
diese eine Datei kannst du weitergeben. Der Installer braucht keine Adminrechte.

**Portable Version:** Der Ordner `dist\ClipConvert` ist komplett eigenständig –
als ZIP gepackt (`installer_out\ClipConvert-Portable-x.x.x.zip`) einfach
irgendwo entpacken und `ClipConvert.exe` starten, keine Installation nötig.
Einstellungen landen in einer `settings.ini` im App-Ordner (echte Portable,
keine Registry-Einträge). Ist der Ordner schreibgeschützt, weicht die App
auf das Benutzerprofil aus.

```powershell
Compress-Archive -Path dist\ClipConvert -DestinationPath installer_out\ClipConvert-Portable-1.12.0.zip
```

## Technische Details

| Preset | Codec-Einstellungen |
|---|---|
| ProRes 422 HQ | `prores_ks` Profil 3, `yuv422p10le`, Audio PCM 16 bit |
| ProRes 4444 | `prores_ks` Profil 4, `yuv(a)444p10le`, Audio PCM 16 bit |
| H.264 klein | `libx264` CRF 26, preset slow, AAC 160k |
| H.264 mittel | `libx264` CRF 21, preset slow, AAC 192k |
| H.264 hoch | `libx264` CRF 16, preset slow, AAC 256k |
| MP3 (nur Ton) | `libmp3lame` 320k CBR, `.mp3`, `-vn` |
| WAV (nur Ton) | `pcm_s24le`, `.wav`, `-vn` |

Reine Audio-Presets (MP3/WAV) extrahieren nur die Tonspur (`-vn`); Auflösung,
CFR und der Audio-Toggle sind dabei ohne Funktion und werden ausgegraut.
In/Out-Trim funktioniert auch hier (schneidet den Audiobereich).

Skalierung mit Lanczos, Seitenverhältnis bleibt erhalten, Maße werden auf
gerade Werte gebracht (Codec-Anforderung). H.264 bekommt `+faststart`
(streamingfähig). Metadaten der Quelle werden übernommen.

Beim Trimmen wird per `-ss` (vor `-i`, schneller framegenauer Seek) und `-t`
(Dauer) nur der gewählte Bereich neu enkodiert. Der Out-Punkt ist inklusive
(Bereichslänge = Out − In + 1 Frame). Die Vorschau extrahiert einzelne Frames
über FFmpeg, damit alle Codecs (auch ProRes/MXF) framegenau scrubbar sind.

CFR-Konformierung: bei 29,97/59,94 fps (oder VFR) wird per `setpts=N/(T*TB)`
jedes Frame neu auf ein 30- bzw. 60-fps-Raster indiziert und mit `-r T
-fps_mode cfr` als CFR ausgegeben – kein Frame wird gedroppt. Der Ton wird per
`atempo=T/fps_avg` (~0,1%) mitgezogen, damit er synchron bleibt.

FFmpeg-`stderr` läuft in eine temporäre Datei (nicht in eine Pipe), damit der
Pipe-Puffer bei vielen Warnungen (v.a. VFR) nicht volllaufen und die
Konvertierung blockieren kann.

## Lizenz

ClipConvert steht unter der [MIT-Lizenz](LICENSE).

Die Release-Pakete (Installer und Portable-ZIP) enthalten außerdem **FFmpeg**
(GPLv3-Build von gyan.dev) sowie Qt/PySide6 und weitere Bibliotheken unter deren
eigenen Lizenzen. Details und Quellcode-Hinweise stehen in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
