"""Gráficos ya presentes en un vídeo producido: texto en pantalla (rótulos, marca de agua, subtítulos quemados,
texto impreso en objetos), tarjetas a pantalla completa y, a partir de eso, las zonas libres para nuestros overlays.

Detector de texto: RapidOCR (PaddleOCR en ONNX, Apache-2.0) sobre onnxruntime, en CPU (~1,2 s por fotograma 1080p; en
CUDA, con `--gpu`, fue más lento: ver `_ocr_engine`).
Muestreamos el vídeo a `sample_fps` (1 por defecto), agrupamos las cajas en eventos (misma zona y texto parecido en
muestras consecutivas) y clasificamos:
  watermark   presente en más del 60 % del vídeo, siempre en el mismo sitio
  text        texto estable ≥ 1 s, recto y sin moverse: rótulos del editor o texto impreso en objetos quietos
              (el OCR no distingue un rótulo de la caja del producto sobre la mesa; para colocar overlays da igual)
  subtitle    franja inferior, centrado, cambia cada pocos segundos (subtítulos quemados)
  scene_text  texto que se mueve, está girado o dura poco: impreso en objetos que las manos mueven
  card        fotograma casi plano de un solo color (tarjeta final, transición)
Para colocar overlays da igual la clase: **todo texto en pantalla es una zona a respetar**; la clase sirve para
decidir si añadimos subtítulos (no, si ya los hay) o si tapamos con una pizarra (no, sobre su tarjeta final).
"""
from __future__ import annotations

import json
import logging
import math
from difflib import SequenceMatcher
from pathlib import Path

import cv2
import numpy as np
from .imgio import imwrite

ZONES = ["top-left", "top-center", "top-right", "mid-left", "center", "mid-right", "bottom-left", "bottom-center", "bottom-right"]


def _ocr_engine(gpu: bool | None = None, params: dict | None = None):
    """RapidOCR en CPU salvo que se pida CUDA (`--gpu` o FRAME28_ONNX=gpu). Medido el 2026-10-14 (F28-116, RTX 4060
    ocupada por otro programa, 16 núcleos): 1,2 s por fotograma en CPU y 1,5 s en CUDA, con los mismos textos, incluso
    con las formas ya vistas. En CUDA, cuDNN en HEURISTIC: onnxruntime 1.2x traduce DEFAULT al plan de reserva de
    cuDNN 9 («Fallback mode. May be extremely slow»: 98,5 s frente a 27,7 s en CPU con 20 muestras).
    `params`: más parámetros de RapidOCR (la franja de los subtítulos usa otro tamaño del detector). Sin `Global.log_level`
    en error, RapidOCR escribía una docena de líneas INFO en cada `build` aunque su logger estuviera en ERROR."""
    from .env import onnx_mode, onnx_providers
    logging.getLogger("RapidOCR").setLevel(logging.ERROR)
    try:
        from rapidocr import RapidOCR
    except ImportError as e:  # pragma: no cover
        raise SystemExit('Falta rapidocr (pip/uv: rapidocr). Reinstala el CLI con el instalador de Frame28 o, desde un clon: uv tool install --editable "./plugin/cli[probado]" --python 3.12 --reinstall') from e
    if gpu is None:
        gpu = onnx_mode() == "gpu"
    base = {"Global.log_level": "error", **(params or {})}
    if gpu and onnx_providers(True)[0] == "CUDAExecutionProvider":   # sin CUDA, onnx_providers(True) ya da el error
        return RapidOCR(params={**base, "EngineConfig.onnxruntime.use_cuda": True,
                                "EngineConfig.onnxruntime.cuda_ep_cfg.cudnn_conv_algo_search": "HEURISTIC"})
    return RapidOCR(params=base)


def _ocr_provider(eng) -> str:
    """Proveedor que usa de verdad el detector de RapidOCR (la sesión nace con el primer fotograma)."""
    try:
        return eng.text_det.session.session.get_providers()[0]
    except Exception:  # noqa: BLE001  versión de rapidocr con otra estructura interna, o sin fotogramas
        return "desconocido"


def _iou(a, b) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1]); x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    if inter == 0:
        return 0.0
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua else 0.0


def _sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _card_like(frame: np.ndarray) -> tuple[bool, str]:
    """Fotograma casi plano: > 55 % de píxeles a ±14 del color dominante y pocos bordes."""
    small = cv2.resize(frame, (192, 108))
    q = (small // 16).reshape(-1, 3)
    vals, counts = np.unique(q, axis=0, return_counts=True)
    dom = vals[counts.argmax()] * 16 + 8
    close = (np.abs(small.astype(int) - dom).sum(axis=2) < 42).mean()
    edges = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 80, 160).mean() / 255
    return bool(close > 0.55 and edges < 0.08), "#%02x%02x%02x" % (int(dom[2]), int(dom[1]), int(dom[0]))


def scan(video: str | Path, sample_fps: float = 1.0, canvas: tuple[int, int] | None = None, max_side: int = 1280,
         min_score: float = 0.6, gpu: bool | None = None) -> dict:
    from .captions import default_canvas

    cap = cv2.VideoCapture(str(video))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)); dur = n / fps
    w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cw, ch = canvas or default_canvas(w, h)
    sx, sy = cw / w, ch / h
    step = 1.0 / sample_fps
    eng = _ocr_engine(gpu)
    open_events: list[dict] = []; events: list[dict] = []; cards: list[dict] = []
    card_open: dict | None = None
    samples = 0
    t = 0.0
    while t < dur:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ok, fr = cap.read()
        if not ok:
            break
        samples += 1
        is_card, color = _card_like(fr)
        if is_card:
            if card_open and card_open["color"] == color and t - card_open["end"] <= step * 1.5:
                card_open["end"] = t
            else:
                card_open = {"kind": "card", "color": color, "start": round(t, 2), "end": round(t, 2)}
                cards.append(card_open)
        else:
            card_open = None
        scale = min(1.0, max_side / max(w, h))
        img = cv2.resize(fr, None, fx=scale, fy=scale) if scale < 1 else fr
        r = eng(img)
        boxes = []
        if r is not None and r.boxes is not None and len(r.boxes):
            boxes = list(zip(list(r.boxes), list(r.txts or []), list(r.scores or [])))
        seen = set()
        for pts, txt, sc in boxes:
            if sc < min_score or not txt.strip():
                continue
            xs = [p[0] / scale for p in pts]; ys = [p[1] / scale for p in pts]
            bb = [round(min(xs) * sx), round(min(ys) * sy), round(max(xs) * sx), round(max(ys) * sy)]
            ang = abs(math.degrees(math.atan2(pts[1][1] - pts[0][1], pts[1][0] - pts[0][0])))
            ang = min(ang, abs(180 - ang))
            best = None
            for k, e in enumerate(open_events):
                if k in seen or t - e["end"] > max(2.5, step * 1.5):
                    continue
                score = _iou(e["bbox"], bb) + 0.5 * _sim(e["text"], txt)
                if score > 0.6 and (best is None or score > best[0]):
                    best = (score, k)
            if best:
                e = open_events[best[1]]; seen.add(best[1])
                e["end"] = t; e["frames"] += 1
                e["boxes"].append(bb); e["angles"].append(ang)
                if len(txt) > len(e["text"]):
                    e["text"] = txt
            else:
                ev = {"text": txt, "bbox": bb, "boxes": [bb], "angles": [ang], "start": t, "end": t, "frames": 1}
                open_events.append(ev); events.append(ev)
        # cerrar los que llevan tiempo sin verse
        open_events = [e for e in open_events if t - e["end"] <= max(2.5, step * 1.5)]
        t += step
    cap.release()
    events = _merge_split(events, gap=3.0)
    out_events = []
    for e in events:
        if e["frames"] < 2 and (e["end"] - e["start"]) < step:
            continue  # una sola muestra: ruido
        arr = np.array(e["boxes"]); bb = [int(v) for v in np.median(arr, axis=0)]
        # desviación robusta de la caja (percentil 90 de |caja - mediana|): una lectura torcida no debe convertir
        # una marca de agua quieta en "texto que se mueve"
        jitter = float(np.percentile(np.abs(arr - np.array(bb)), 90)) if len(arr) > 1 else 0.0
        d = e["end"] - e["start"] + step
        height = bb[3] - bb[1]
        cy = (bb[1] + bb[3]) / 2 / ch; cx = (bb[0] + bb[2]) / 2 / cw
        angle = float(np.median(e["angles"])) if e.get("angles") else 0.0
        coverage = e["frames"] * step / max(d, step)  # fracción del tramo en que el OCR lo vio
        if d >= 0.5 * dur and jitter < 0.02 * cw and coverage > 0.5:
            kind = "watermark"
        elif cy > 0.78 and abs(cx - 0.5) < 0.2 and 1.0 <= d <= 8 and jitter < 0.03 * cw:
            kind = "subtitle"
        elif d >= 1.0 and jitter < 0.015 * cw and angle < 5 and height >= 0.03 * ch:
            kind = "text"
        else:
            kind = "scene_text"
        out_events.append({"kind": kind, "text": e["text"], "bbox": bb, "start": round(e["start"], 2), "end": round(e["end"] + step, 2),
                           "frames": e["frames"], "jitter_px": round(jitter), "angle_deg": round(angle, 1)})
    for c in cards:
        c["end"] = round(c["end"] + step, 2)
    cards = [c for c in cards if c["end"] - c["start"] >= 1.0]
    subs = [e for e in out_events if e["kind"] == "subtitle"]
    burned = len(subs) >= 3 and sum(e["end"] - e["start"] for e in subs) > 0.25 * dur
    out_events = watermark_pass(out_events, dur, cw)
    result = {"video": str(video), "duration": round(dur, 2), "canvas": [cw, ch], "sample_fps": sample_fps, "samples": samples,
              "provider": _ocr_provider(eng), "events": sorted(out_events, key=lambda e: e["start"]), "cards": cards,
              "burned_subtitles": burned}
    result["zones"] = zone_report(result)
    return result


def watermark_pass(events: list[dict], dur: float, cw: int, min_cover: float = 0.5) -> list[dict]:
    """Marca de agua = misma zona (IoU > 0.6, quieta) ocupada en total >= `min_cover` del vídeo, aunque el OCR la
    pierda a ratos o lea 'MARCA', 'MARCA:' o 'MAR'. Los trozos pasan a `watermark` y se añade un evento
    resumen que cubre todo el vídeo (es lo que importa para colocar overlays)."""
    groups: list[list[dict]] = []
    for e in sorted(events, key=lambda e: e["start"]):
        if e["kind"] == "subtitle" or e.get("summary"):
            continue
        for g in groups:
            if _iou(g[0]["bbox"], e["bbox"]) > 0.6:
                g.append(e); break
        else:
            groups.append([e])
    out = list(events)
    for g in groups:
        cover = sum(x["end"] - x["start"] for x in g)
        if len(g) >= 2 and cover >= min_cover * dur:
            for x in g:
                x["kind"] = "watermark"
            arr = np.array([x["bbox"] for x in g])
            out.append({"kind": "watermark", "text": max((x["text"] for x in g), key=len), "bbox": [int(v) for v in np.median(arr, axis=0)],
                        "start": 0.0, "end": round(dur, 2), "frames": sum(x["frames"] for x in g), "jitter_px": 0,
                        "angle_deg": 0.0, "coverage": round(cover / dur, 2), "summary": True})
    return out


def _merge_split(events: list[dict], gap: float = 3.0) -> list[dict]:
    """Une eventos de la misma zona (IoU > 0.5) y texto parecido separados por menos de `gap` s: el OCR pierde
    alguna muestra y partiría una marca de agua en veinte trozos."""
    events = sorted(events, key=lambda e: e["start"])
    merged: list[dict] = []
    for e in events:
        target = None
        for m in merged:
            if e["start"] - m["end"] <= gap and _iou(m["bbox"], e["bbox"]) > 0.5 and _sim(m["text"], e["text"]) > 0.5:
                target = m; break
        if target is None:
            merged.append(dict(e)); continue
        target["end"] = max(target["end"], e["end"]); target["frames"] += e["frames"]
        target["boxes"] = target["boxes"] + e["boxes"]; target["angles"] = target.get("angles", []) + e.get("angles", [])
        if len(e["text"]) > len(target["text"]):
            target["text"] = e["text"]
    return merged


def zone_report(res: dict) -> dict:
    """Ocupación de una rejilla 3×3 en % del tiempo (texto o tarjeta) y ventanas libres por zona."""
    cw, ch = res["canvas"]; dur = res["duration"]
    step = 1.0 / res["sample_fps"]; nb = max(1, int(math.ceil(dur / step)))
    occ = {z: np.zeros(nb, dtype=bool) for z in ZONES}
    for e in res["events"]:
        x0, y0, x1, y1 = e["bbox"]
        cols = {min(2, int(3 * x / cw)) for x in (x0, (x0 + x1) / 2, x1)}
        rows = {min(2, int(3 * y / ch)) for y in (y0, (y0 + y1) / 2, y1)}
        i0, i1 = int(e["start"] / step), min(nb, int(math.ceil(e["end"] / step)))
        for r in rows:
            for c in cols:
                occ[ZONES[r * 3 + c]][i0:i1] = True
    for c in res["cards"]:
        i0, i1 = int(c["start"] / step), min(nb, int(math.ceil(c["end"] / step)))
        for z in ZONES:
            occ[z][i0:i1] = True
    report = {}
    for z in ZONES:
        a = occ[z]
        busy = float(a.mean()) if nb else 0.0
        windows = []; start = None
        for i, v in enumerate(list(a) + [True]):
            if not v and start is None:
                start = i
            if v and start is not None:
                if (i - start) * step >= 3.0:
                    windows.append([round(start * step, 1), round(i * step, 1)])
                start = None
        report[z] = {"busy_pct": round(busy * 100), "free_windows": windows[:12]}
    return report


def annotate(res: dict, out_png: str | Path, video: str | Path | None = None) -> Path:
    """Mapa 3×3 de ocupación + lista de eventos sobre un fotograma de fondo (si se da el vídeo)."""
    cw, ch = res["canvas"]
    W, H = 960, round(960 * ch / cw)
    if video:
        cap = cv2.VideoCapture(str(video)); cap.set(cv2.CAP_PROP_POS_FRAMES, 30); ok, fr = cap.read(); cap.release()
        bg = cv2.resize(fr, (W, H)) if ok else np.full((H, W, 3), 40, np.uint8)
        bg = (bg * 0.45).astype(np.uint8)
    else:
        bg = np.full((H, W, 3), 40, np.uint8)
    sx, sy = W / cw, H / ch
    colors = {"watermark": (60, 60, 230), "text": (0, 197, 245), "subtitle": (200, 120, 0)}
    for e in res["events"]:
        if e["kind"] == "scene_text" or (e["end"] - e["start"]) < 2:
            continue
        x0, y0, x1, y1 = e["bbox"]
        c = colors.get(e["kind"], (200, 200, 200))
        cv2.rectangle(bg, (int(x0 * sx), int(y0 * sy)), (int(x1 * sx), int(y1 * sy)), c, 2)
    for i, z in enumerate(ZONES):
        r, c = divmod(i, 3)
        x, y = int(c * W / 3), int(r * H / 3)
        pct = res["zones"][z]["busy_pct"]
        cv2.rectangle(bg, (x, y), (int((c + 1) * W / 3), int((r + 1) * H / 3)), (255, 255, 255), 1)
        cv2.putText(bg, f"{z} {pct}%", (x + 8, y + 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    # leyenda + lista
    rows = [f"{e['start']:6.1f}-{e['end']:6.1f}  {e['kind']:<10} {e['text'][:38]}" for e in res["events"] if e["kind"] != "scene_text" and (e["end"] - e["start"]) >= 2][:40]
    rows += [f"{c['start']:6.1f}-{c['end']:6.1f}  card       {c['color']}" for c in res["cards"]]
    panel = np.full((max(H, 24 * len(rows) + 40), 640, 3), 24, np.uint8)
    cv2.putText(panel, "rojo=marca de agua  amarillo=texto estable (rotulo u objeto quieto)  naranja=subtitulo  (>= 2 s)", (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (200, 200, 200), 1, cv2.LINE_AA)
    for i, row in enumerate(rows):
        cv2.putText(panel, row, (10, 50 + 24 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (230, 230, 230), 1, cv2.LINE_AA)
    if panel.shape[0] > H:
        bg = np.vstack([bg, np.full((panel.shape[0] - H, W, 3), 24, np.uint8)])
    out = Path(out_png); out.parent.mkdir(parents=True, exist_ok=True)
    imwrite(str(out), np.hstack([bg, panel]))
    return out


# ---------- colisiones con un storyboard ----------

def overlay_bbox(o: dict, W: int, H: int, sb: dict | None = None) -> list[int] | None:
    """Caja aproximada de un overlay del storyboard (los de pantalla completa devuelven None). `sb`, el storyboard: la
    posición por defecto del CTA depende de si lleva subtítulos."""
    t = o["type"]
    if t == "box":
        return [o["x"], o["y"], o["x"] + round(54 * 0.5 * len(o["text"]) + 52), o["y"] + 80]
    if t == "kinetic":
        size = o.get("size", 124); lines = o["lines"]
        wmax = max(sum(len(w["text"]) + 1 for w in line) for line in lines) * size * 0.5
        return [o["x"], o["y"], o["x"] + round(wmax), o["y"] + round(size * 1.1 * len(lines))]
    if t == "lower_third":
        n = max(len(o["title"]) + 8, len(o.get("subtitle", "")) + 2)
        return [o["x"], o["y"], o["x"] + round(34 * 0.62 * n + 48), o["y"] + (128 if o.get("subtitle") else 68)]
    if t == "pointer":
        bx, by = o["box"]
        return [min(bx, o["dot"][0]), min(by, o["dot"][1]), max(bx + round(30 * 0.55 * len(o["text"]) + 40), o["dot"][0]), max(by + 70, o["dot"][1])]
    if t == "image":
        return [o["x"], o["y"], o["x"] + o["w"], o["y"] + o["w"]]
    if t == "draw":
        return [o["x"], o["y"], o["x"] + o["w"], o["y"] + o.get("h", o["w"])]
    if t == "broll" and o.get("pip"):
        p = o["pip"]; return [p["x"], p["y"], p["x"] + p["w"], p["y"] + p["h"]]
    narrow = W < 1400
    if t == "hook":
        x = int(o.get("x", 60)); y = int(o.get("y", 160 if narrow else 90)); w = int(o.get("w", W - 2 * x))
        size = int(o.get("size", 96 if narrow else 110)); n = len(o.get("lines") or [o.get("text", "")])
        return [x, y, x + w, y + round(size * 1.2 * n)]
    if t == "cta":
        from .build import CTA_H, cta_box
        x, y, w = cta_box(o, W, H, sb)
        return [x, y, x + w, y + CTA_H]
    if t == "steps":
        x = int(o.get("x", 60)); y = int(o.get("y", 60)); size = int(o.get("size", 34))
        longest = max((len(it["label"]) for it in o.get("items", [])), default=6)
        return [x, y, x + round(size * 0.55 * longest + 150), y + round(size * 1.9)]
    if t == "before_after":
        w = int(o.get("w", W - 120)); h = int(o.get("h", round(w * 9 / 16)))
        x = int(o.get("x", (W - w) // 2)); y = int(o.get("y", (H - h) // 2))
        return [x, y, x + w, y + h]
    return None


def collisions(sb: dict, gfx: dict, cues: list[dict] | None = None) -> list[str]:
    """Avisos: overlay del storyboard que pisa (tiempo y espacio) texto/gráficos existentes o una tarjeta del vídeo y, con
    `cues` (las cajas de los subtítulos que calcula `build`), subtítulo que tapa texto del vídeo (F28-485)."""
    W = int(sb.get("canvas", {}).get("width", 1920)); H = int(sb.get("canvas", {}).get("height", 1080))
    out = []
    full = {"card", "list_focus", "card_words", "brand_card"}
    for o in sb.get("overlays", []):
        bb = overlay_bbox(o, W, H, sb)
        for e in gfx.get("events", []):
            if e["kind"] == "scene_text" and (e["end"] - e["start"]) < 2:
                continue
            if o["end"] <= e["start"] or o["start"] >= e["end"]:
                continue
            if bb is not None and _iou(bb, e["bbox"]) > 0.02:
                out.append(f"{o['id']} ({o['type']}) pisa el texto '{e['text'][:30]}' ({e['kind']}) en {max(o['start'], e['start']):.1f}–{min(o['end'], e['end']):.1f} s")
        for c in gfx.get("cards", []):
            if o["end"] <= c["start"] or o["start"] >= c["end"]:
                continue
            if o["type"] in full or (o["type"] == "chart" and not o.get("panel")) or (o["type"] == "broll" and not o.get("pip")):
                out.append(f"{o['id']} ({o['type']}) tapa la tarjeta del propio vídeo ({c['color']}) en {max(o['start'], c['start']):.1f}–{min(o['end'], c['end']):.1f} s")
    if gfx.get("burned_subtitles") and sb.get("captions"):
        out.append("el vídeo ya trae subtítulos quemados: quita `captions` o súbelos con `caption_style.bottom`")
    elif cues:
        H = int(sb.get("canvas", {}).get("height", 1080))
        evs = [e for e in gfx.get("events", []) if not (e["kind"] == "scene_text" and (e["end"] - e["start"]) < 2)]
        out += caption_hit_warnings(caption_hits(cues, evs), H, len(cues))
    return out


# ---------- subtítulos del storyboard contra el texto del vídeo (F28-485) ----------
# En un vídeo ya producido (una animación, un tutorial con rótulos) un subtítulo nuestro puede tapar un rótulo del propio
# vídeo, y ni `check` ni `brandcheck` lo ven: el subtítulo es HTML y el rótulo son píxeles del vídeo. Pasó en el E2E de
# NemesIIS: «ASP.NET Core y .NET 5 o posterior: no afectados» (y 932–991) quedó debajo de un subtítulo y solo se vio en
# la hoja de contacto, después de un render. `build` mira con el OCR la franja de los subtítulos del vídeo de origen y
# avisa; el resultado queda en caché junto al storyboard (`.frame28/text/`), igual para todos sus idiomas.
# Solo se lee lo que lleva un segundo quieto y tiene bordes, y cada columna se relee solo cuando cambia: en un vídeo de
# persona hablando la franja cae sobre el cuerpo, que se mueve, y el OCR casi no corre. Medido el 2026-12-12 con 2
# muestras por segundo, 16 núcleos y el OCR en CPU (la primera vez; con la caché, menos de 2 s):
#   animación de 148 s, NemesIIS antes del arreglo   23 lecturas, 7,6 s: 15 rótulos y el choque de «ASP.NET Core…»
#   la misma, ya arreglada                            22 lecturas, 7,3 s: 14 rótulos, ningún choque
#   persona hablando, 66 s (clip-demo)                 5 lecturas, 6,5 s: ningún rótulo
#   persona hablando, 58 s (clip-auriculares)         18 lecturas, 7,9 s: ningún rótulo
# Leyendo la franja entera en cada muestra eran 126 s; con columnas sin exigir el segundo quieto, 110 lecturas en
# clip-auriculares y choques falsos con texto inventado sobre la ropa.
BAND_FPS = 2.0          # muestras por segundo de la franja
BAND_TILES = 8          # columnas de la franja: se decide por columna qué está quieto. Ocupan todo el alto de la franja:
                        # un rótulo con algo que se mueve en sus mismas columnas (una mano debajo) no se lee
BAND_EDGES = 0.004      # fracción mínima de bordes (Canny) en una columna para leerla
BAND_STILL = 1.5        # diferencia media (0–255, miniatura BAND_THUMB) con la muestra anterior por debajo de la cual está quieta
BAND_HOLD = 2           # muestras seguidas sin cambiar (1 s a 2 por segundo) para leer una columna: el que habla a cámara
                        # se queda quieto medio segundo a menudo, un segundo casi nunca; un rótulo dura más
BAND_SAME = 2.0         # diferencia con la miniatura de la última lectura de una columna por debajo de la cual esa lectura sirve
BAND_THUMB = (48, 24)   # miniatura de cada columna (240×216 px a 1080p): con 16×8, un rótulo nuevo en el sitio de otro
                        # del mismo largo («Azure Key Vault» tras «Microsoft Defender EASM») pasaba por el mismo
BAND_MAX_OCR = 80       # tope de lecturas del OCR por vídeo (~0,35 s cada una en CPU con la franja entera de 1920)
# El detector de RapidOCR escala por defecto el lado CORTO a 736 px: una franja de 1920×216 pasaba a 6500×736 y cada
# lectura costaba 0,66 s; con el lado largo a 1920 (sin escalar), 0,35 s y los mismos textos en 8 muestras de NemesIIS.
BAND_OCR_PARAMS = {"Det.limit_type": "max", "Det.limit_side_len": 1920}
BAND_MIN_SCORE = 0.75   # confianza mínima del OCR; y al menos 3 letras o cifras (las texturas dan «E», «ME»)
BAND_MIN_OVERLAP = 0.2  # fracción del rótulo que tiene que quedar bajo la caja del subtítulo para avisar
BAND_FORMAT = 1         # súbelo si cambia cómo se calcula: las entradas de la caché dejan de valer


def caption_band(cues: list[dict], W: int, H: int, bottom: int, room: int) -> list[int]:
    """Franja del lienzo que se lee: todo el ancho, desde `room` px (lo que ocupan tres líneas) por encima del borde de
    abajo de los subtítulos, o desde el más alto si sube más, con 40 px de margen, hasta 8 px por debajo. No depende del
    texto de cada subtítulo: la misma franja (y la misma caché) sirve a todos los idiomas de un storyboard."""
    top = min([H - bottom - room] + [int(c["bbox"][1]) for c in cues]) - 40
    return [0, max(0, top // 8 * 8), W, min(H, H - bottom + 8)]


def band_scan(video: str | Path, band: list[int], canvas: tuple[int, int], fps: float = BAND_FPS, gpu: bool | None = None,
              max_ocr: int = BAND_MAX_OCR) -> dict:
    """Texto quieto dentro de `band` (coordenadas del lienzo `canvas`) a lo largo del vídeo: eventos {text, bbox, start,
    end}, con la caja unida de todas las lecturas. Una sola pasada de ffmpeg (`fps` muestras por segundo, ya recortadas a
    la franja); por columna, se lee solo lo que lleva `BAND_HOLD` muestras sin cambiar y tiene bordes, y lo leído en una
    columna sirve mientras esa columna siga igual: el fondo quieto de un vídeo de persona hablando se lee una vez, no cada
    vez que el hablante entra o sale de una columna. `partial`: llegó al tope de `max_ocr` lecturas."""
    import subprocess
    import time
    from .env import ffmpeg
    W, H = canvas
    x0, y0, x1, y1 = band
    bw, bh = x1 - x0, y1 - y0
    t0 = time.monotonic()
    cmd = [ffmpeg(), "-v", "error", "-i", str(video), "-an", "-sn", "-vf", f"fps={fps},scale={W}:{H},crop={bw}:{bh}:{x0}:{y0}",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size, tw = bw * bh * 3, bw / BAND_TILES
    cols = [(round(j * tw), round((j + 1) * tw)) for j in range(BAND_TILES)]
    prev: list = [None] * BAND_TILES
    quiet = [0] * BAND_TILES          # cuántas muestras seguidas lleva cada columna sin cambiar
    read: list = [None] * BAND_TILES  # por columna, (miniatura, cajas) de su última lectura
    open_ev: list[dict] = []; events: list[dict] = []
    eng = None; calls = 0; partial = False; i = -1
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            i += 1; t = i / fps
            fr = np.frombuffer(buf, np.uint8).reshape(bh, bw, 3)
            gray = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
            edges = cv2.Canny(gray, 60, 160)
            active, sigs = [], {}
            for j, (a, b) in enumerate(cols):
                sig = cv2.resize(gray[:, a:b], BAND_THUMB, interpolation=cv2.INTER_AREA).astype(np.int16)
                p, prev[j] = prev[j], sig
                quiet[j] = quiet[j] + 1 if p is not None and np.abs(p - sig).mean() < BAND_STILL else 0
                if quiet[j] >= BAND_HOLD and (edges[:, a:b] > 0).mean() >= BAND_EDGES:
                    active.append(j); sigs[j] = sig
            dirty = [j for j in active if read[j] is None or np.abs(read[j][0] - sigs[j]).mean() >= BAND_SAME]
            if dirty and calls >= max_ocr:
                partial = True
                active = [j for j in active if j not in dirty]
            elif dirty:
                a = cols[max(0, dirty[0] - 1)][0]; b = cols[min(BAND_TILES - 1, dirty[-1] + 1)][1]
                if eng is None:
                    eng = _ocr_engine(gpu, BAND_OCR_PARAMS)
                r = eng(np.ascontiguousarray(fr[:, a:b]), use_cls=False)
                calls += 1
                found: dict[int, list] = {j: [] for j in dirty}
                if r is not None and r.boxes is not None and len(r.boxes):
                    for pts, txt, sc in zip(list(r.boxes), list(r.txts or []), list(r.scores or [])):
                        if sc < BAND_MIN_SCORE or sum(ch.isalnum() for ch in txt) < 3:
                            continue
                        xs = [q[0] for q in pts]; ys = [q[1] for q in pts]
                        col = min(BAND_TILES - 1, int(((min(xs) + max(xs)) / 2 + a) // tw))   # cada caja, a la columna de su centro
                        if col in found:
                            found[col].append(([round(min(xs) + a + x0), round(min(ys) + y0), round(max(xs) + a + x0), round(max(ys) + y0)], txt.strip()))
                for j in dirty:
                    read[j] = (sigs[j], found[j])
            boxes: list = [bx for j in active for bx in read[j][1]]
            seen: set[int] = set()
            for bb, txt in boxes:
                best = None
                for k, e in enumerate(open_ev):
                    if k in seen:
                        continue
                    sim = _sim(e["text"], txt)   # en el mismo sitio cambian los rótulos: solo se une el mismo texto
                    score = _iou(e["bbox"], bb) + 0.5 * sim
                    if sim >= 0.6 and score > 0.6 and (best is None or score > best[0]):
                        best = (score, k)
                if best:
                    e = open_ev[best[1]]; seen.add(best[1]); e["end"] = t
                    e["bbox"] = [min(e["bbox"][0], bb[0]), min(e["bbox"][1], bb[1]), max(e["bbox"][2], bb[2]), max(e["bbox"][3], bb[3])]
                    if len(txt) > len(e["text"]):
                        e["text"] = txt
                else:
                    ev = {"text": txt, "bbox": list(bb), "start": t, "end": t}
                    open_ev.append(ev); events.append(ev)
            open_ev = [e for e in open_ev if t - e["end"] <= 1.0]
    finally:
        proc.stdout.close()
        proc.wait()
    step = 1.0 / fps   # quieto desde BAND_HOLD muestras antes, y sigue hasta la siguiente
    out = [{"kind": "text", "text": e["text"], "bbox": e["bbox"], "start": round(max(0.0, e["start"] - BAND_HOLD * step), 2),
            "end": round(e["end"] + step, 2)} for e in events]
    return {"events": out, "samples": i + 1, "ocr_calls": calls, "partial": partial, "seconds": round(time.monotonic() - t0, 1),
            **({"provider": _ocr_provider(eng)} if eng is not None else {})}


def caption_hits(cues: list[dict], events: list[dict], min_overlap: float = BAND_MIN_OVERLAP) -> list[dict]:
    """Subtítulo (caja estimada por `build`) que coincide en el tiempo con un texto del vídeo y le tapa al menos
    `min_overlap` de su caja."""
    out = []
    for k, c in enumerate(cues):
        cx0, cy0, cx1, cy1 = c["bbox"]
        for e in events:
            if c["end"] <= e["start"] or c["start"] >= e["end"]:
                continue
            ex0, ey0, ex1, ey1 = e["bbox"]
            iw = min(cx1, ex1) - max(cx0, ex0); ih = min(cy1, ey1) - max(cy0, ey0)
            if iw <= 0 or ih <= 0 or iw * ih < min_overlap * max(1, (ex1 - ex0) * (ey1 - ey0)):
                continue
            out.append({"caption": k, "start": round(max(c["start"], e["start"]), 2), "end": round(min(c["end"], e["end"]), 2),
                        "caption_text": c["text"], "text": e["text"], "bbox": list(e["bbox"]), "caption_bbox": list(c["bbox"])})
    return out


def _short(text: str, n: int = 40) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def caption_hit_warnings(hits: list[dict], H: int, n_captions: int = 0, limit: int = 5) -> list[str]:
    """Un aviso por choque (hasta `limit`) con lo que se puede hacer; si chocan casi todos, seguramente el vídeo ya trae
    subtítulos."""
    out = []
    for h in hits[:limit]:
        need = H - int(h["bbox"][1]) + 12
        out.append(f"subtítulo {h['caption'] + 1} ({h['start']:.1f}–{h['end']:.1f} s, «{_short(h['caption_text'])}») tapa el texto "
                   f"del vídeo «{_short(h['text'])}» (y {h['bbox'][1]}–{h['bbox'][3]}): acorta o parte esa frase, mueve el rótulo "
                   f"o sube los subtítulos (caption_style.bottom >= {need})")
    if len(hits) > limit:
        out.append(f"… y {len(hits) - limit} choques más de subtítulos con texto del vídeo (todos en text_check.hits)")
    if n_captions >= 4 and len({h["caption"] for h in hits}) > 0.5 * n_captions:
        out.append("más de la mitad de los subtítulos tapan texto del vídeo: ¿ya trae subtítulos quemados? Quita `captions` o súbelos")
    return out


def caption_text_check(sb: dict, sb_dir: str | Path, cues: list[dict], canvas: tuple[int, int], bottom: int, room: int,
                       gpu: bool | None = None) -> dict:
    """¿Algún subtítulo tapa texto del vídeo de origen? Lee la franja (`band_scan`) o la toma de la caché de la carpeta del
    storyboard y cruza los textos con las cajas de los subtítulos. Nunca para el build: sin vídeo, sin ffmpeg o con un
    vídeo que no se puede leer queda `skipped` con el motivo."""
    import hashlib
    res: dict = {"status": "ok", "hits": [], "warnings": []}
    src = (sb.get("source") or {}).get("video")
    video = Path(sb_dir) / src if src else None
    if video is None or not video.is_file():
        return {**res, "status": "skipped", "reason": "sin vídeo de origen"}
    cap = cv2.VideoCapture(str(video))
    vw, vh = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()
    W, H = canvas
    if vw <= 0 or vh <= 0:   # OpenCV da 0 o -1 según la versión cuando no puede abrirlo
        return {**res, "status": "skipped", "reason": f"no se puede leer {video.name}"}
    if abs(vw / vh - W / H) > 0.02:
        return {**res, "status": "skipped", "reason": f"{video.name} ({vw}×{vh}) no tiene la proporción del lienzo ({W}×{H})"}
    band = caption_band(cues, W, H, bottom, room)
    st = video.stat()
    key = hashlib.sha256(json.dumps({"video": str(video.resolve()), "size": st.st_size, "mtime": st.st_mtime_ns, "band": band,
                                     "canvas": [W, H], "fps": BAND_FPS, "format": BAND_FORMAT,
                                     "params": [BAND_TILES, BAND_EDGES, BAND_STILL, BAND_HOLD, BAND_SAME, list(BAND_THUMB),
                                                BAND_MIN_SCORE, BAND_OCR_PARAMS]},
                                    sort_keys=True).encode()).hexdigest()[:20]
    cache = Path(sb_dir) / ".frame28" / "text" / f"{key}.json"
    cached = cache.exists()
    if cached:
        scan_res = json.loads(cache.read_text(encoding="utf-8"))
    else:
        try:
            scan_res = band_scan(video, band, (W, H), gpu=gpu)
        except SystemExit as e:   # sin ffmpeg (env.ffmpeg lo dice así)
            return {**res, "status": "skipped", "reason": str(e).splitlines()[0][:200] if str(e) else "sin ffmpeg"}
        if not scan_res["samples"]:
            return {**res, "status": "skipped", "reason": f"ffmpeg no sacó fotogramas de {video.name}"}
        if not scan_res["partial"]:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(scan_res, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache)
    hits = caption_hits(cues, scan_res["events"])
    warnings = caption_hit_warnings(hits, H, len(cues))
    if scan_res.get("partial"):
        warnings.append(f"texto bajo los subtítulos: comprobación parcial, llegó al tope de {BAND_MAX_OCR} lecturas del OCR "
                        f"(mucho texto quieto en la franja de abajo); revisa la hoja de contacto")
    return {**res, "status": "partial" if scan_res.get("partial") else "ok", "band": band, "cached": cached,
            "events": len(scan_res["events"]), "samples": scan_res["samples"], "ocr_calls": 0 if cached else scan_res["ocr_calls"],
            "seconds": 0.0 if cached else scan_res["seconds"], "hits": hits, "warnings": warnings}
