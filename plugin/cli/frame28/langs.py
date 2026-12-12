"""Render multilingüe (F28-482): la base se renderiza una sola vez, sin subtítulos, y cada idioma es una capa transparente
que ffmpeg compone encima.

Antes, cada idioma era un render completo de HyperFrames aunque entre idiomas solo cambiaran los subtítulos y la tarjeta
de cierre: en un vídeo de 152 s, cuatro idiomas eran 880 s de máquina, el 85 % del montaje.

Cómo:
- Se comparan los storyboards de los idiomas ya resueltos (anclas a la voz en segundos). La base es lo común: el vídeo, la
  voz y los overlays iguales en todos. La capa de cada idioma lleva sus subtítulos, la marca de agua y los overlays que
  cambian, con fondo transparente (`build_project(..., layer_only=True)`).
- La capa solo cambia en unos pocos instantes: una frase es fija entre su `start` y su `end`, así que basta un PNG por
  estado, y `hyperframes snapshot` guarda el alfa (medido: RGBA, bordes suavizados). Los overlays que cambian se capturan
  fotograma a fotograma en su tramo. Las capturas de los idiomas corren a la vez que el render de la base.
- ffmpeg compone la base con la capa de cada idioma en una sola pasada (concat de PNG con duraciones + overlay), copia el
  audio y codifica cada idioma como el render normal (NVENC si la máquina lo tiene). Cada salida tiene que tener los
  fotogramas de la base; si no, ese idioma se renderiza entero.

Medido el 2026-12-12 (vídeo producido de 152 s, ES/EN/PT/FR, RTX 4060 + 16 núcleos): un idioma con el render completo,
161 s; los cuatro, 188 s (base 134 s con las cuatro capas capturándose a la vez, 66 s cada una; composición 30 s; hojas de
contacto 12 s), frente a unos 645 s uno tras otro (880 s en el caso real). Contra el render completo de cada idioma, la
diferencia media es de 0,02 a 0,11 niveles por píxel y menos del 0,04 % de los píxeles se aparta más de 24 niveles (los
bordes del texto).
- Un idioma que no se puede aislar sale con el render completo de siempre, y se dice por qué: subtítulos por palabras
  (pages, karaoke), un overlay que cambia detrás del hablante o con vídeo dentro, algo de la base por encima de su capa,
  otro lienzo, vídeo o duración, o tramos que cambian demasiado largos para capturarlos uno a uno.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import HYPERFRAMES_VERSION

LANG_SUFFIX = re.compile(r"^(?P<root>.+)\.(?P<lang>[a-z]{2,3}(?:-[A-Za-z]{2,4})?)$")
LAYER_KEYS = ("captions", "caption_style", "meta", "overlays", "watermark", "words")   # lo que puede cambiar de un idioma a otro
MEDIA_TYPES = {"broll", "before_after"}   # traen vídeo: un fotograma suelto de snapshot no garantiza el mismo que el render
MAX_ANIMATED_SHARE = 0.15   # tramos que cambian por encima de esta parte del vídeo: capturar uno a uno cuesta más que renderizar
SNAPSHOT_CHUNK = 300        # instantes por llamada a `hyperframes snapshot` (la orden no pasa de unos KB)
BASE_CRF_DROP = 6           # la base se codifica dos veces: sale con más calidad para que la segunda pasada no se note
CAPTIONS_RANK = (9, 10 ** 6)        # capa 9, después de todos los overlays (orden del HTML que genera build)
WATERMARK_RANK = (20, 10 ** 6 + 1)


def lang_of(sb: dict) -> str:
    return (sb.get("meta") or {}).get("lang") or "es"


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def find_storyboards(storyboard: str | Path, langs: list[str]) -> dict[str, Path]:
    """El storyboard de cada idioma: el dado si es de ese idioma, y si no `<raíz>.<idioma>.json` a su lado, que es lo que
    deja `frame28 i18n apply` (storyboard.json → storyboard.en.json). Vale pasar cualquiera de los dos."""
    p = Path(storyboard)
    own = lang_of(_read(p))
    m = LANG_SUFFIX.match(p.stem)
    root = m.group("root") if m and m.group("lang") == own else p.stem
    out: dict[str, Path] = {}
    missing = []
    for lang in langs:
        cands = ([p] if lang == own else []) + [p.with_name(f"{root}.{lang}.json"), p.with_name(f"{root}.json")]
        found = next((c for c in cands if c.exists() and lang_of(_read(c)) == lang), None)
        if found is None:
            missing.append(lang)
        else:
            out[lang] = found
    if missing:
        raise SystemExit(f"falta el storyboard de {', '.join(missing)} junto a {p.name} (se busca {root}.<idioma>.json "
                         f"con meta.lang de ese idioma). Créalo con `frame28 i18n apply {p.name} strings.<idioma>.json --lang <idioma>`")
    return out


def caption_mode(sb: dict) -> str:
    return (sb.get("caption_style") or {}).get("preset", "phrase")


def global_diff(a: dict, b: dict) -> list[str]:
    """Claves de primer nivel que cambian y no son de la capa del idioma (lienzo, vídeo, duración, marca…)."""
    keys = (set(a) | set(b)) - set(LAYER_KEYS)
    return sorted(k for k in keys if a.get(k) != b.get(k))


def overlay_blocker(o: dict) -> str | None:
    """Por qué un overlay que cambia entre idiomas no puede ir en la capa transparente, o None si puede."""
    if o.get("type") == "behind" or o.get("layer") == "behind":
        return f"{o.get('id')} va detrás del hablante: su capa queda debajo de la máscara, que está en la base"
    if o.get("type") in MEDIA_TYPES:
        return f"{o.get('id')} ({o['type']}) lleva vídeo: la captura de un fotograma suelto no garantiza el mismo que el render"
    return None


def split_overlays(sbs: dict[str, dict]) -> tuple[list[str], dict[str, list[dict]]]:
    """Ids de los overlays iguales en todos los idiomas (van en la base) y, por idioma, los suyos que cambian."""
    langs = list(sbs)
    first = sbs[langs[0]].get("overlays", [])
    shared = []
    for o in first:
        same = all(any(x.get("id") == o.get("id") and x == o for x in sbs[lang].get("overlays", [])) for lang in langs[1:])
        if same:
            shared.append(o["id"])
    per = {lang: [o for o in sbs[lang].get("overlays", []) if o.get("id") not in shared] for lang in langs}
    return shared, per


def window_frames(overlays: list[dict], fps: int, n_frames: int) -> set[int]:
    """Fotogramas en los que algún overlay que cambia está en pantalla, con uno de margen a cada lado."""
    frames: set[int] = set()
    for o in overlays:
        a = int(float(o["start"]) * fps) - 1
        b = int(float(o["end"]) * fps + 0.999) + 1
        frames.update(range(max(0, a), min(n_frames, b + 1)))
    return frames


def layer_segments(captions: list[dict], animated: set[int], fps: int, n_frames: int) -> tuple[list[tuple[int, int, tuple]], dict[tuple, int]]:
    """Tramos de fotogramas en los que la capa no cambia y el fotograma que se captura de cada estado.

    Fuera de los tramos animados, el estado es qué frases están a la vista: como en el HTML (`tl.set` visible en
    `start`, oculta en `end`), una frase se ve en t si start <= t < end. Dentro de un tramo animado, cada fotograma es
    su propio estado. El fotograma que se captura de un estado fijo es el del medio de su primer tramo: lejos de los bordes."""
    def key(k: int) -> tuple:
        if k in animated:
            return ("f", k)
        t = k / fps
        return ("c",) + tuple(i for i, c in enumerate(captions) if float(c["start"]) <= t < float(c["end"]))

    segs: list[tuple[int, int, tuple]] = []
    for k in range(n_frames):
        kk = key(k)
        if segs and segs[-1][2] == kk:
            segs[-1] = (segs[-1][0], k + 1, kk)
        else:
            segs.append((k, k + 1, kk))
    reps: dict[tuple, int] = {}
    for k0, k1, kk in segs:
        if kk not in reps:
            reps[kk] = kk[1] if kk[0] == "f" else (k0 + k1 - 1) // 2
    return segs, reps


def concat_text(segments: list[tuple[int, int, str]], fps: int) -> str:
    """Lista ffconcat de la capa: cada PNG con su duración. Los cambios caen medio fotograma antes del fotograma en que
    se ven, para que la composición elija siempre el PNG correcto; y cada PNG lleva `framerate` 2×fps, porque con la
    base de tiempo por defecto del PNG (1/25) el concat redondea los cambios a 40 ms (medido en ffmpeg 9.0.2). El último
    PNG no se repite: el overlay lo mantiene hasta el final de la base (`eof_action=repeat`) y así no sobra un fotograma."""
    merged: list[list] = []
    for k0, k1, name in segments:
        if merged and merged[-1][2] == name and merged[-1][1] == k0:
            merged[-1][1] = k1
        else:
            merged.append([k0, k1, name])
    lines = ["ffconcat version 1.0"]
    rate = 2 * int(fps)
    for i, (k0, k1, name) in enumerate(merged):
        start = 0.0 if i == 0 else (k0 - 0.5) / fps
        end = k1 / fps if i == len(merged) - 1 else (k1 - 0.5) / fps
        lines += [f"file '{name}'", f"option framerate {rate}", f"duration {end - start:.6f}"]
    return "\n".join(lines) + "\n"


TAG_RE = re.compile(r"\s*<(\w+)\b([^>]*)>")


def _attr(attrs: str, name: str) -> str | None:
    m = re.search(rf'\b{name}="([^"]*)"', attrs)
    return m.group(1) if m else None


def stack_of(entries: list[str], sb: dict, dur: float) -> list[dict]:
    """Capa y tramo de cada elemento de primer nivel del HTML (`Builder.html`): id, rango (z-index, orden en el HTML) e
    instantes. Sin data-start (el broll se muestra por opacidad), el tramo del overlay de ese id o el vídeo entero."""
    order = {o["id"]: n for n, o in enumerate(sb.get("overlays", []))}
    spans = {o["id"]: (float(o["start"]), float(o["end"])) for o in sb.get("overlays", [])}
    out = []
    for e in entries:
        m = TAG_RE.match(e)
        if not m:
            continue
        attrs = m.group(2); eid = _attr(attrs, "id") or ""
        z = re.search(r"z-index:\s*(\d+)", attrs)
        if not z:
            continue   # el audio, sin capa
        owner = next((oid for oid in order if eid == oid or eid.startswith(oid + "-")), None)
        if eid == "caps":
            rank = CAPTIONS_RANK
        elif eid == "wm":
            rank = WATERMARK_RANK
        else:
            rank = (int(z.group(1)), order.get(owner, -1) if eid != "bg" else -1)
        s, d = _attr(attrs, "data-start"), _attr(attrs, "data-duration")
        if s is not None and d is not None:
            start, end = float(s), float(s) + float(d)
        else:
            start, end = spans.get(owner, (0.0, dur))
        out.append({"id": eid, "owner": owner, "rank": rank, "start": start, "end": end})
    return out


def conflicts(base: list[dict], layer: list[dict], order: dict[str, int]) -> list[str]:
    """Elementos de la capa que en el render completo quedarían debajo de algo de la base en el mismo instante: componer
    la capa encima los pondría delante. `order` es el orden de los overlays en el storyboard del idioma (decide a igual capa)."""
    out = []
    for e in layer:
        er = (e["rank"][0], order.get(e["owner"], e["rank"][1])) if e["owner"] else e["rank"]
        for b in base:
            br = (b["rank"][0], order.get(b["owner"], b["rank"][1])) if b["owner"] else b["rank"]
            if br > er and b["start"] < e["end"] and e["start"] < b["end"]:
                out.append(f"{e['id']} queda debajo de {b['id']} de la base entre {round(max(b['start'], e['start']), 2)} y "
                           f"{round(min(b['end'], e['end']), 2)} s")
                break
    return out


def plan(sbs: dict[str, dict], fps: int) -> dict:
    """Qué idiomas salen por composición y cuáles con render completo (con el motivo), sin construir nada. Lo que solo se
    ve en el HTML (qué queda encima de qué) lo comprueba `render_langs` después de construir."""
    full: dict[str, str] = {}
    for lang, sb in sbs.items():
        mode = caption_mode(sb)
        if mode != "phrase":
            full[lang] = (f"subtítulos por palabras (caption_style.preset {mode}): se animan palabra a palabra y no caben "
                          "en un PNG por frase")
    cands = [lang for lang in sbs if lang not in full]
    if cands:
        ref = cands[0]
        for lang in cands[1:]:
            d = global_diff(sbs[ref], sbs[lang])
            if d:
                full[lang] = f"cambia {', '.join(d)} respecto a {ref}: no comparten la base"
    while True:
        cands = [lang for lang in sbs if lang not in full]
        if len(cands) < 2:
            for lang in cands:
                full.setdefault(lang, "un solo idioma por composición no ahorra nada: render normal")
            return {"composite": [], "full": full, "shared": [], "per_lang": {}}
        shared, per = split_overlays({lang: sbs[lang] for lang in cands})
        dur = float(sbs[cands[0]].get("duration", sbs[cands[0]]["source"]["duration"]))
        n = int(round(dur * fps))
        changed = False
        for lang in cands:
            why = next((w for w in (overlay_blocker(o) for o in per[lang]) if w), None)
            if why is None:
                share = len(window_frames(per[lang], fps, n)) / max(n, 1)
                if share > MAX_ANIMATED_SHARE:
                    why = (f"los overlays que cambian ocupan {round(share * dur, 1)} de {round(dur, 1)} s: capturarlos uno a uno "
                           "cuesta más que el render completo")
            if why:
                full[lang] = why; changed = True
        if not changed:
            return {"composite": cands, "full": full, "shared": shared, "per_lang": per, "duration": dur, "frames": n}


def base_storyboard(sb: dict, shared: list[str]) -> dict:
    """La base: el storyboard sin subtítulos, sin marca de agua y solo con los overlays comunes."""
    out = json.loads(json.dumps(sb))
    out["captions"] = []
    for k in ("caption_style", "watermark"):
        out.pop(k, None)
    out["overlays"] = [o for o in out.get("overlays", []) if o.get("id") in shared]
    return out


def layer_storyboard(sb: dict, per_lang: list[dict]) -> dict:
    """La capa de un idioma: sus subtítulos, la marca de agua y sus overlays que cambian (sin vídeo, fondo transparente)."""
    out = json.loads(json.dumps(sb))
    ids = {o["id"] for o in per_lang}
    out["overlays"] = [o for o in out.get("overlays", []) if o.get("id") in ids]
    return out


def stack_for(sb: dict, sb_path: Path, project_dir: Path, layer_only: bool) -> list[dict]:
    """Capas del HTML que generaría build, sin escribir nada (las máscaras del hablante, en la capa 3, no hacen falta:
    lo que va detrás nunca va en la capa del idioma)."""
    from .build import Builder
    from .motion import resolve_storyboard
    sb, _ = resolve_storyboard(sb, sb_path.parent)
    b = Builder(sb, project_dir, layer_only=layer_only)
    b.sb_dir = sb_path.parent
    b.build()
    return stack_of(b.html, sb, b.dur)


def _fmt(t: float) -> str:
    return (f"{t:.6f}".rstrip("0").rstrip(".")) or "0"


def snapshot(project: Path, times: list[float], out_dir: Path, timeout: int = 1800) -> list[Path]:
    """Captura `times` (en orden) con `hyperframes snapshot` y devuelve los PNG en el mismo orden. Con fondo
    transparente, los PNG llevan alfa (medido con HyperFrames 0.8.105)."""
    from .env import env_with_ffmpeg, npx_cmd, run
    project = Path(project).resolve(); out_dir = Path(out_dir).resolve()
    files: list[Path] = []
    for n in range(0, len(times), SNAPSHOT_CHUNK):
        chunk = times[n:n + SNAPSHOT_CHUNK]
        d = out_dir / f"c{n // SNAPSHOT_CHUNK}"
        if d.exists():
            shutil.rmtree(d)
        r = run([*npx_cmd(), "--yes", f"hyperframes@{HYPERFRAMES_VERSION}", "snapshot", "--at", ",".join(_fmt(t) for t in chunk),
                 "--no-end", "--describe", "false", "-o", str(d), str(project)], cwd=str(project), env=env_with_ffmpeg(),
                timeout=timeout, stdin=subprocess.DEVNULL)
        got = {}
        for p in d.glob("frame-*-at-*.png") if d.exists() else []:
            m = re.match(r"frame-(\d+)-at-", p.name)
            if m:
                got[int(m.group(1))] = p
        if r.returncode != 0 or len(got) != len(chunk):
            tail = ((r.stdout or "") + (r.stderr or "")).strip()[-800:]
            raise SystemExit(f"hyperframes snapshot de {project.name}: {len(got)} de {len(chunk)} capturas (código {r.returncode})\n{tail}")
        files += [got[i] for i in range(len(chunk))]
    return files


def frame_count(video: Path) -> int | None:
    """Fotogramas del vídeo según el contenedor (sin decodificarlo)."""
    from .env import run
    from .media import ffprobe
    r = run([ffprobe(), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=nb_frames", "-of", "default=nw=1:nk=1", str(video)])
    m = re.search(r"\d+", r.stdout or "")   # con csv sale a veces «4560,»
    return int(m.group(0)) if m else None


def encoder(crf: int, gpu: bool) -> list[str]:
    """Como el render normal: NVENC con `-cq` = crf, o libx264 con `-crf`. NVENC en p3 y no en p5 como los intermedios:
    la composición codifica todos los idiomas a la vez en el único codificador de la GPU, y con p5 era el cuello de
    botella. Medido con 4 idiomas de 152 s (RTX 4060): p5 62,8 s y 15,3 MB por idioma, p3 28,8 s y 17,3 MB (lo mismo que el
    render completo de HyperFrames, 17,2 MB), p1 22,8 s y 17,5 MB."""
    if gpu:
        return ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf)]


def composite_cmd(ffmpeg: str, base: Path, layers: list[tuple[Path, Path]], crf: int, gpu: bool, frames: int | None = None) -> list[str]:
    """Una sola pasada de ffmpeg: la base se lee una vez y cada idioma compone su capa (concat de PNG) encima, con el
    audio de la base copiado. El PNG es sRGB: pasa a YUV con la matriz BT.709 de la base (la de por defecto es BT.601 y
    cambiaría los colores de la tarjeta de cierre), y la salida lleva las mismas etiquetas que el render de HyperFrames."""
    n = len(layers)
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(base)]
    for concat, _ in layers:
        cmd += ["-f", "concat", "-safe", "0", "-i", str(concat)]
    fc = [f"[0:v]split={n}" + "".join(f"[b{i}]" for i in range(n))]
    for i in range(n):
        fc.append(f"[{i + 1}:v]scale=out_color_matrix=bt709:out_range=tv,format=yuva420p[l{i}]")
        fc.append(f"[b{i}][l{i}]overlay=eof_action=repeat:format=yuv420[o{i}]")
    cmd += ["-filter_complex", ";".join(fc)]
    for i, (_, out) in enumerate(layers):
        cmd += ["-map", f"[o{i}]", "-map", "0:a?", "-c:a", "copy", *(["-frames:v", str(frames)] if frames else []), *encoder(crf, gpu), "-pix_fmt", "yuv420p",
                "-colorspace", "bt709", "-color_range", "tv", str(out)]
    return cmd


def out_name(output: Path, lang: str) -> Path:
    """out/video.mp4 → out/video-es.mp4."""
    return output.with_name(f"{output.stem}-{lang}{output.suffix or '.mp4'}")


def build_layer(lang: str, sb_path: Path, sb: dict, per_lang: list[dict], fps: int, n_frames: int, work: Path) -> dict:
    """Construye el proyecto de la capa del idioma y calcula sus estados (qué capturar y cuánto dura cada uno)."""
    from .build import build_project
    proj = work / f"langs-{lang}"
    lay = layer_storyboard(sb, per_lang)
    r = build_project(sb_path, proj, sb=lay, layer_only=True, make_matte=False)
    segs, reps = layer_segments(lay.get("captions", []), window_frames(per_lang, fps, n_frames), fps, n_frames)
    keys = sorted(reps, key=lambda kk: reps[kk])
    return {"project": proj, "segments": segs, "keys": keys, "frames": [reps[kk] for kk in keys], "warnings": r["warnings"]}


def png_has_alpha(path: Path) -> bool:
    """¿El PNG lleva alfa? Byte de tipo de color de la cabecera IHDR: 6 = RGBA, 4 = gris con alfa."""
    with open(path, "rb") as f:
        head = f.read(26)
    return len(head) == 26 and head[25] in (4, 6)


def ensure_rgba(src: Path, dst: Path) -> None:
    """Copia la captura como RGBA. Chrome guarda sin canal alfa las capturas que no tienen nada transparente (una tarjeta
    de cierre a pantalla completa) y, si el formato cambia a mitad del concat, ffmpeg rehace el grafo de filtros y pierde
    fotogramas: medio segundo de la tarjeta de cierre desaparecía del vídeo compuesto (medido con ffmpeg 9.0.2)."""
    if png_has_alpha(src):
        shutil.copy2(src, dst)
        return
    import cv2
    from .imgio import imread, imwrite
    img = imread(src, cv2.IMREAD_UNCHANGED)
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)
    else:
        img = cv2.cvtColor(img[..., :3], cv2.COLOR_BGR2BGRA)
    imwrite(dst, img)


def capture_layer(layer: dict, fps: int) -> dict:
    """Captura los estados de la capa y escribe su lista ffconcat."""
    t0 = time.monotonic()
    proj: Path = layer["project"]
    pngs = snapshot(proj, [k / fps for k in layer["frames"]], proj / "snapshots")
    frames = proj / "frames"
    if frames.exists():
        shutil.rmtree(frames)
    frames.mkdir()
    names = {}
    for n, (kk, png) in enumerate(zip(layer["keys"], pngs)):
        name = f"s{n:05d}.png"
        ensure_rgba(png, frames / name)
        names[kk] = name
    concat = frames / "layer.ffconcat"
    concat.write_text(concat_text([(k0, k1, names[kk]) for k0, k1, kk in layer["segments"]], fps), encoding="utf-8")
    return {"concat": concat, "states": len(pngs), "seconds": round(time.monotonic() - t0, 1)}


def render_langs(storyboard: str | Path, langs: list[str], output: str | Path, quality: str = "high", crf: int = 18,
                 fps: int | None = None, make_sheet: bool = True, workers: int | None = None, gpu: bool | None = None,
                 parallel: bool = True) -> dict:
    """Renderiza cada idioma de `langs` a `<output>-<idioma>.mp4`: la base una vez y una capa por idioma encima; los idiomas
    que no se pueden aislar, con el render completo (y el motivo en `full`). Devuelve rutas, motivos y tiempos."""
    from .build import build_project
    from .env import ffmpeg, run, use_gpu_encoder
    from .media import probe, sheet, sheet_plan
    from .motion import resolve_storyboard
    from .render import render as hf_render, sheet_marks
    t_all = time.monotonic()
    if gpu is None:
        gpu = use_gpu_encoder()
    output = Path(output).resolve(); output.parent.mkdir(parents=True, exist_ok=True)
    paths = find_storyboards(storyboard, langs)
    sbs = {}
    for lang, p in paths.items():
        sb, errs = resolve_storyboard(_read(p), p.parent)
        if errs:
            raise SystemExit(f"{p.name}:\n  - " + "\n  - ".join(errs))
        sbs[lang] = sb
    ref = sbs[langs[0]]
    fps = int(fps or (ref.get("canvas") or {}).get("fps", 30))
    work = paths[langs[0]].parent
    times: dict = {}
    results: dict[str, dict] = {}
    warnings: list[str] = []

    # 1) Qué va por composición; lo que solo se ve en el HTML (qué queda encima de qué), tras construir
    while True:
        p = plan(sbs, fps)
        comp = p["composite"]
        if not comp:
            break
        base_sb = base_storyboard(sbs[comp[0]], p["shared"])
        base_stack = stack_for(base_sb, paths[comp[0]], work / "langs-base", layer_only=False)
        bad = {}
        for lang in comp:
            lay_stack = stack_for(layer_storyboard(sbs[lang], p["per_lang"][lang]), paths[lang], work / f"langs-{lang}", layer_only=True)
            order = {o["id"]: n for n, o in enumerate(sbs[lang].get("overlays", []))}
            c = conflicts(base_stack, lay_stack, order)
            if c:
                bad[lang] = "en el render completo queda debajo de la base: " + "; ".join(c[:2])
        if not bad:
            break
        for lang, why in bad.items():   # se renderiza completo y se repite el plan sin él
            sbs_full = sbs.pop(lang)
            results[lang] = {"mode": "full", "reason": why, "_sb": sbs_full}
    full = dict(p["full"])
    for lang, r in results.items():
        full[lang] = r["reason"]
    if comp:
        t0 = time.monotonic()
        base_proj = work / "langs-base"
        rb = build_project(paths[comp[0]], base_proj, sb=base_sb)
        warnings += [f"base: {w}" for w in rb["warnings"]]
        layers = {lang: build_layer(lang, paths[lang], sbs[lang], p["per_lang"][lang], fps, p["frames"], work) for lang in comp}
        for lang, lay in layers.items():
            warnings += [f"{lang}: {w}" for w in lay["warnings"]]
        times["build"] = round(time.monotonic() - t0, 1)

        # 2) Render de la base y capturas de cada idioma, a la vez
        base_mp4 = base_proj / "base.mp4"
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=(1 + len(comp)) if parallel else 1) as ex:
            fb = ex.submit(hf_render, base_proj, base_mp4, quality, max(0, crf - BASE_CRF_DROP), fps, False, workers, gpu)
            fl = {lang: ex.submit(capture_layer, layers[lang], fps) for lang in comp}
            base_r = fb.result()
            caps = {lang: f.result() for lang, f in fl.items()}
        times["base_and_layers"] = round(time.monotonic() - t0, 1)
        times["base_render"] = base_r.get("time")
        times["layers"] = {lang: c["seconds"] for lang, c in caps.items()}
        if not base_r["ok"]:
            raise SystemExit("el render de la base falló:\n" + base_r["log_tail"])

        # 3) Composición: una pasada de ffmpeg para todos los idiomas
        t0 = time.monotonic()
        outs = [(caps[lang]["concat"], out_name(output, lang)) for lang in comp]
        want = frame_count(base_mp4)
        r = run(composite_cmd(ffmpeg(), base_mp4, outs, crf, gpu, want), timeout=3600)
        if r.returncode != 0 and gpu:
            warnings.append("la composición con NVENC falló; repetida con libx264: " + (r.stderr or "").strip()[-300:])
            r = run(composite_cmd(ffmpeg(), base_mp4, outs, crf, False, want), timeout=3600)
        if r.returncode != 0:
            raise SystemExit("la composición de los idiomas falló:\n" + (r.stderr or r.stdout or "").strip()[-1200:])
        times["composite"] = round(time.monotonic() - t0, 1)
        for lang, (_, mp4) in zip(comp, outs):
            got = frame_count(mp4)
            if want and got != want:   # un vídeo con huecos no sale: ese idioma se renderiza entero
                full[lang] = f"la composición dejó {got} fotogramas de {want}: render completo"
                continue
            results[lang] = {"mode": "composite", "output": str(mp4), "states": caps[lang]["states"],
                             "per_lang_overlays": [o["id"] for o in p["per_lang"][lang]]}
        times_base = {"base": str(base_mp4)}
    else:
        times_base = {}

    # 4) Los que no se pueden aislar: render completo, como siempre
    for lang in [x for x in langs if x in full]:
        t0 = time.monotonic()
        proj = work / f"langs-full-{lang}"
        build_project(paths[lang], proj)
        mp4 = out_name(output, lang)
        rr = hf_render(proj, mp4, quality, crf, fps, False, workers, gpu)
        if not rr["ok"]:
            raise SystemExit(f"el render completo de {lang} falló:\n" + rr["log_tail"])
        results[lang] = {"mode": "full", "reason": full[lang], "output": str(mp4)}
        times.setdefault("full", {})[lang] = round(time.monotonic() - t0, 1)

    # 5) Hoja de contacto de cada idioma, como el render normal
    if make_sheet:
        t0 = time.monotonic()
        for lang in langs:
            mp4 = Path(results[lang]["output"])
            every, cols, rows = sheet_plan(probe(mp4, loudness=False)["duration"])
            proj = work / (f"langs-{lang}" if results[lang]["mode"] == "composite" else f"langs-full-{lang}")
            results[lang]["sheet"] = str(sheet(mp4, mp4.with_name(mp4.stem + "_sheet.png"), every, cols, rows, marks=sheet_marks(proj) or sheet_marks(work / "langs-base")))
        times["sheets"] = round(time.monotonic() - t0, 1)
    times["total"] = round(time.monotonic() - t_all, 1)
    for r in results.values():
        r.pop("_sb", None)
    return {"ok": True, "langs": {lang: results[lang] for lang in langs}, **times_base, "times": times, "warnings": warnings}
