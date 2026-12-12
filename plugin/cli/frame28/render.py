"""check + render de un proyecto HyperFrames, con ffmpeg garantizado en PATH y hoja de contacto de revisión."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from . import HYPERFRAMES_VERSION
from .env import env_with_ffmpeg, npx_cmd
from .media import probe, sheet, sheet_plan


def _hf(args: list[str], cwd: Path, timeout: int = 1800, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = env_with_ffmpeg(); env.update(extra_env or {})
    return subprocess.run([*npx_cmd(), "--yes", f"hyperframes@{HYPERFRAMES_VERSION}", *args], cwd=str(cwd), env=env,
                          text=True, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)


NODE_HEAP_MB = 8192   # el heap por defecto de Node (~4 GB) aguanta unos 5 trabajadores de captura (lo avisa HyperFrames)


def render_args(output: Path, quality: str = "high", crf: int = 18, fps: int | None = None, workers: int | None = None,
                gpu: bool = False, node_options: str = "") -> tuple[list[str], dict]:
    """Argumentos y entorno de `hyperframes render`. El tiempo se va en capturar cada fotograma con Chrome (que ya usa
    la GPU del navegador por defecto), repartido entre trabajadores: HyperFrames elige ~6; con más núcleos y memoria,
    `workers` lo sube (y el heap de Node con él). `gpu` codifica con la GPU (NVENC): algo más rápido, fichero mayor.
    Medido en 16 núcleos, 32 GB y RTX 4060 con un clip de 10 s: 6 → 81 s; 10 → 68 s; 14 → 76 s; 10 + gpu → 57 s.

    No se pasan opciones de GPU del navegador ni de captura rápida (F28-117, medido el 2026-10-14 con HyperFrames 0.8.105
    en la regresión de clip-javier, 585 fotogramas, `-w 10 --gpu`): `--browser-gpu` ya está en auto y aquí detecta la
    RTX 4060 (ANGLE D3D11), pero la captura por pantallazo tarda igual en software (SwiftShader: 51-75 s frente a
    49-76 s, 5-6 renders intercalados). `--experimental-fast-capture` (drawElementImage) cae a pantallazo porque el ~9 %
    de los fotogramas anima `clip-path` (lo hacen el tecleo y los rótulos); forzada, con 10 trabajadores la captura
    sube a 105-131 s. Volver a medir si HyperFrames cambia la captura o si las animaciones dejan `clip-path`."""
    args = ["render", "-o", str(output), "-q", quality, "--crf", str(crf)]
    env: dict = {}
    if fps:
        args += ["-f", str(fps)]
    if workers:
        args += ["-w", str(int(workers))]
        if int(workers) > 5 and "max-old-space-size" not in node_options:
            env["NODE_OPTIONS"] = (node_options + f" --max-old-space-size={NODE_HEAP_MB}").strip()
    if gpu:
        args.append("--gpu")
    return args, env


def parse_check(returncode: int, out: str) -> dict:
    """Lee la salida de `hyperframes check`. Antes bastaba con no ver líneas ✗ para aprobar: si npx fallaba (sin red la
    primera vez, Node viejo, error de npm) no había ✗ y salía «check pasó» (F28-81). Ahora solo aprueba si HyperFrames se
    ejecutó de verdad (su resumen «N error(s)» o «Check passed/failed») y no hay errores reales; el texto detrás del
    hablante (text_occluded) y los avisos de contraste se separan para que el agente decida. text_occluded cuenta como
    falso positivo con cualquier elemento detrás (F28-340): tapar es justo lo que se busca."""
    marks = [l.strip() for l in out.splitlines() if "✗" in l]
    occluded = [e for e in marks if "text_occluded" in e]          # el falso positivo conocido: lo que va detrás del hablante
    contrast = [e for e in marks if "(need " in e]                  # HyperFrames lo da como aviso: sombra, caja u otro color
    real = [e for e in marks if e not in occluded and e not in contrast]
    totals = [int(n) for n in re.findall(r"(\d+) error\(s\)", out)]
    ran = bool(re.search(r"Check (passed|failed)", out) or totals)
    if not ran:
        tail = " · ".join(l.strip() for l in out.strip().splitlines()[-4:] if l.strip())[:400]
        real = [f"HyperFrames no llegó a ejecutarse (código {returncode}): {tail or 'sin salida'}. Mira `frame28 doctor` "
                "(node, npx y la red: la primera vez npx descarga HyperFrames)"]
    unexplained = sum(totals) > len(occluded) + len(contrast) and "Check passed" not in out
    if ran and not real and unexplained:                            # cuenta errores que no sabemos leer: no aprobar a ciegas
        real = [f"HyperFrames cuenta {sum(totals)} error(es) que no se pudieron leer de su salida: revisa «raw»"]
    return {"passed": ran and not real, "ran": ran, "errors": real, "contrast_warnings": contrast,
            "known_false_positives": occluded, "returncode": returncode, "raw": out[-3000:]}


def check(project: str | Path) -> dict:
    try:
        r = _hf(["check"], Path(project), timeout=600)
    except FileNotFoundError:
        return parse_check(127, "npx no encontrado: instala Node.js 22 o superior")
    except subprocess.TimeoutExpired:
        return parse_check(124, "hyperframes check no terminó en 10 minutos")
    return {**parse_check(r.returncode, r.stdout + r.stderr), "matte_warnings": matte_warnings(Path(project))}


def check_summary(r: dict) -> str:
    """La última línea de `frame28 check` (F28-488), siempre con la misma forma para leerla sin filtrar la salida:
    «0 errores · 2 avisos (contraste 1, máscara 1) · 3 text_occluded ignorados». Los ignorados, solo si hay."""
    def n(k, one, many):
        return f"{k} {one if k == 1 else many}"
    contrast, matte = len(r.get("contrast_warnings") or []), len(r.get("matte_warnings") or [])
    detail = ", ".join(f"{name} {k}" for name, k in (("contraste", contrast), ("máscara", matte)) if k)
    parts = [n(len(r.get("errors") or []), "error", "errores"),
             n(contrast + matte, "aviso", "avisos") + (f" ({detail})" if detail else "")]
    ignored = len(r.get("known_false_positives") or [])
    if ignored:
        parts.append(n(ignored, "text_occluded ignorado", "text_occluded ignorados"))
    return " · ".join(parts)


def matte_warnings(project: Path) -> list[str]:
    """El aviso de coste de la máscara que dejó `build`: quien solo lee `check` también tiene que verlo."""
    try:
        return json.loads((project / "matte-plan.json").read_text(encoding="utf-8")).get("warnings", [])
    except (OSError, ValueError):
        return []


def render_timeout(project: Path) -> int:
    """Segundos que se deja al render: FRAME28_RENDER_TIMEOUT si está; si no, 60 s por segundo de vídeo (unos 2 s por
    fotograma: un portátil modesto) con un mínimo de una hora. Antes era una hora fija y un vídeo largo reventaba."""
    env = os.environ.get("FRAME28_RENDER_TIMEOUT", "").strip()
    if env.isdigit():
        return int(env)
    try:
        durs = [float(x) for x in re.findall(r'data-duration="([\d.]+)"', (project / "index.html").read_text(encoding="utf-8"))]
    except OSError:
        durs = []
    return max(3600, int(60 * max(durs, default=0)))


def render(project: str | Path, output: str | Path, quality: str = "high", crf: int = 18, fps: int | None = None, make_sheet: bool = True,
           workers: int | None = None, gpu: bool | None = None) -> dict:
    """`gpu=None`: NVENC si la máquina lo tiene (env.use_gpu_encoder), si no libx264."""
    if gpu is None:
        from .env import use_gpu_encoder
        gpu = use_gpu_encoder()
    project = Path(project); output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    args, env = render_args(output, quality, crf, fps, workers, gpu, os.environ.get("NODE_OPTIONS", ""))
    limit = render_timeout(project)
    try:
        r = _hf(args, project, timeout=limit, extra_env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": str(output), "time": None,
                "log_tail": f"el render no terminó en {limit} s: sube FRAME28_RENDER_TIMEOUT, usa --quality draft o más --workers"}
    except FileNotFoundError:
        return {"ok": False, "output": str(output), "time": None, "log_tail": "npx no encontrado: instala Node.js 22 o superior"}
    out = r.stdout + r.stderr
    ok = output.exists() and "Render complete" in out
    m = re.search(r"rendered in ([\dm\s.]+s)", out)
    res = {"ok": ok, "output": str(output), "time": m.group(1).strip() if m else None, "log_tail": out[-1500:],
           **({"workers": int(workers)} if workers else {}), **({"gpu": True} if gpu else {})}
    if ok and make_sheet:
        every, cols, rows = sheet_plan(probe(output, loudness=False)["duration"])
        res["sheet"] = str(sheet(output, output.with_name(output.stem + "_sheet.png"), every, cols, rows, marks=sheet_marks(project)))
        res["sheet_every"] = every
    return res


SHEET_BAND_COLOR = "yellow@0.85"   # franja de los subtítulos, en todos los fotogramas
SHEET_HIT_COLOR = "red@0.95"       # texto del vídeo tapado por un subtítulo, mientras dura el choque
SHEET_MAX_HITS = 40
SHEET_HIT_PAD = 10      # px del lienzo alrededor del texto tapado: el trazo de drawbox va por dentro de la caja


def sheet_marks(project: str | Path) -> list[dict]:
    """Lo que la hoja de contacto dibuja encima (F28-485): la franja que ocupan los subtítulos y, en rojo y solo mientras
    dura, cada texto del vídeo que un subtítulo tapa (con `SHEET_HIT_PAD` px de aire, para que el trazo no tape el
    texto). Lo deja `build` en `caption-band.json`; sin él, nada. El rojo sale solo si la hoja coge un fotograma de
    ese tramo (en un vídeo largo, uno cada ~3 s): la lista completa son los avisos de `build`."""
    f = Path(project) / "caption-band.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    marks = [{"bbox": d["band"], "color": SHEET_BAND_COLOR}] if d.get("band") else []
    pad = SHEET_HIT_PAD
    marks += [{"bbox": [max(0, h["bbox"][0] - pad), max(0, h["bbox"][1] - pad), h["bbox"][2] + pad, h["bbox"][3] + pad],
               "color": SHEET_HIT_COLOR, "start": h["start"], "end": h["end"]} for h in d.get("hits", [])[:SHEET_MAX_HITS]]
    return marks


# ---------- export web (F28-483) ----------
WEB_HEIGHT = 720       # lado corto: 1280×720 en apaisado, 720×1280 en vertical
WEB_CRF = 27
WEB_AUDIO_KBPS = 96
# libx264 y no NVENC: lo que importa aquí es el peso, y NVENC sale un 50 % mayor con la misma calidad. Medido con el caso
# NemesIIS (152 s a 1080p, 17,2 MB del render): 720p, CRF 27, preset medium y AAC 96k, 3,37 MB en 14 s; preset slow,
# 3,41 MB en 15 s (no gana en una animación con poco movimiento).
WEB_PRESET = "medium"


def web_size(width: int, height: int, short: int = WEB_HEIGHT) -> tuple[int, int]:
    """Tamaño web: el lado corto a `short` (sin agrandar nunca) y el otro proporcional y par."""
    s = min(width, height)
    if s <= short:
        return width - width % 2, height - height % 2
    k = short / s
    w, h = (round(width * k / 2) * 2, short) if width >= height else (short, round(height * k / 2) * 2)
    return int(w), int(h)


def web_args(src: Path, dst: Path, size: tuple[int, int], src_size: tuple[int, int], has_audio: bool, crf: int = WEB_CRF,
             audio_kbps: int = WEB_AUDIO_KBPS) -> list[str]:
    """Orden de ffmpeg para el MP4 web: H.264 High yuv420p con el índice al principio (`faststart`: empieza a reproducirse
    antes de bajarlo entero) y AAC."""
    from .env import ffmpeg
    vf = ["-vf", f"scale={size[0]}:{size[1]}:flags=lanczos"] if tuple(size) != tuple(src_size) else []
    audio = ["-c:a", "aac", "-b:a", f"{audio_kbps}k"] if has_audio else ["-an"]
    return [ffmpeg(), "-v", "error", "-y", "-i", str(src), *vf, "-c:v", "libx264", "-preset", WEB_PRESET, "-crf", str(crf),
            "-profile:v", "high", "-pix_fmt", "yuv420p", *audio, "-movflags", "+faststart", str(dst)]


def moov_first(path: str | Path) -> bool:
    """¿El índice (moov) va antes de los datos (mdat)? Es lo que hace `faststart`."""
    import struct
    with open(path, "rb") as f:
        while True:
            head = f.read(8)
            if len(head) < 8:
                return False
            size, kind = struct.unpack(">I4s", head)
            if kind in (b"moov", b"mdat"):
                return kind == b"moov"
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]; f.seek(size - 16, 1)
            elif size < 8:
                return False
            else:
                f.seek(size - 8, 1)


def _lang_storyboard(storyboard: Path, video: Path, warnings: list[str]) -> Path | None:
    """Storyboard del idioma del vídeo: `x-en.mp4` busca `storyboard.en.json` (lo que deja `render --langs`). Sin sufijo
    de idioma, o si el sufijo no es un idioma y no hay traducciones, el storyboard dado."""
    from .langs import find_storyboards
    m = re.search(r"-([a-z]{2,3}(?:-[A-Za-z]{2,4})?)$", video.stem)
    if not m:
        return storyboard
    lang = m.group(1)
    try:
        return find_storyboards(storyboard, [lang])[lang]
    except SystemExit:
        if not list(storyboard.parent.glob(storyboard.stem.split(".")[0] + ".*.json")):
            return storyboard   # «-cut», «-web»…: no era un idioma y no hay traducciones
        warnings.append(f"{video.name}: no hay storyboard en «{lang}» junto a {storyboard.name}: sin VTT")
        return None


def export_web(videos: list[str | Path], out_dir: str | Path | None = None, storyboard: str | Path | None = None,
               clean: str | Path | None = None, poster_at: float | None = None, short: int = WEB_HEIGHT, crf: int = WEB_CRF,
               audio_kbps: int = WEB_AUDIO_KBPS) -> dict:
    """`frame28 export web`: por cada vídeo, un MP4 liviano con faststart, un póster WebP sin subtítulos (del clip limpio:
    `clean` o el `source.video` del storyboard) y los subtítulos en VTT (del storyboard de su idioma)."""
    import time
    from .captions import export as captions_export
    from .cover import poster
    from .env import run_ok
    t0 = time.monotonic()
    warnings: list[str] = []
    sb_path = Path(storyboard).resolve() if storyboard else None
    clean_src = Path(clean) if clean else None
    if clean_src is None and sb_path is not None:
        src = json.loads(sb_path.read_text(encoding="utf-8-sig")).get("source") or {}
        if src.get("video"):
            clean_src = sb_path.parent / src["video"]
            if not clean_src.exists():
                warnings.append(f"el vídeo limpio del storyboard ({src['video']}) no está: el póster sale del vídeo montado")
                clean_src = None
    if clean_src is None:
        warnings.append("sin --storyboard ni --clean, el póster sale del vídeo montado y puede llevar subtítulos")
    outputs = []
    for v in videos:
        v = Path(v).resolve()
        d = Path(out_dir).resolve() if out_dir else v.parent / "web"
        mp4 = d / (v.stem + ".mp4")
        if mp4 == v:
            raise SystemExit(f"la salida pisaría el vídeo de entrada ({v}): elegí otra carpeta con -o")
        d.mkdir(parents=True, exist_ok=True)
        info = probe(v, loudness=False)
        vi = info["video"] or {}
        src_size = (int(vi.get("width") or 0), int(vi.get("height") or 0))
        size = web_size(*src_size, short=short)
        run_ok(web_args(v, mp4, size, src_size, bool(info["audio"]), crf, audio_kbps), f"export web de {v.name}")
        item = {"video": str(v), "mp4": str(mp4), "size": list(size), "mb": round(mp4.stat().st_size / 1e6, 2),
                "source_mb": round(v.stat().st_size / 1e6, 2), "faststart": moov_first(mp4)}
        p = poster(clean_src or v, d / (v.stem + ".webp"), poster_at, size)
        item.update({"poster": p["poster"], "poster_at": p["at"], "poster_from": Path(p["source"]).name})
        sb_lang = _lang_storyboard(sb_path, v, warnings) if sb_path else None
        if sb_lang is not None:
            sb = json.loads(sb_lang.read_text(encoding="utf-8-sig"))
            if sb.get("captions") or (sb.get("caption_style") or {}).get("words"):
                c = captions_export(sb_lang, d / (v.stem + ".vtt"))
                item.update({"vtt": c["output"], "cues": c["cues"]})
                warnings += [f"{v.name}: {w}" for w in c["warnings"][:3]]
            else:
                warnings.append(f"{v.name}: {sb_lang.name} no tiene subtítulos: sin VTT")
        elif sb_path is None:
            warnings.append(f"{v.name}: sin --storyboard no hay VTT")
        outputs.append(item)
    return {"ok": True, "outputs": outputs, "warnings": warnings, "seconds": round(time.monotonic() - t0, 1)}
