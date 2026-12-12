"""graphics: cajas de los overlays (las mismas que pinta build), colisiones con el texto del vídeo, marca de agua y zonas
libres. Sin OCR ni vídeo (F28-95: era el único módulo sin pruebas)."""
from __future__ import annotations

import json
import re

import pytest

from frame28 import build
from frame28 import graphics as G
from conftest import write_json


def _cta_in_html(sb: dict, tmp_path, name: str) -> tuple[int, int]:
    r = build.build_project(write_json(tmp_path / f"{name}.json", sb), tmp_path / name)
    html = open(r["index"], encoding="utf-8").read()
    cid = next(o["id"] for o in sb["overlays"] if o["type"] == "cta")
    tag = re.search(rf'<div id="{cid}"[^>]*>', html).group(0)
    m = re.search(r"left:(\d+)px; top:(\d+)px", tag)
    return int(m.group(1)), int(m.group(2))


@pytest.mark.parametrize("variant", ["caption_style", "sin subtítulos", "subtítulos sin estilo"])
def test_cta_box_is_where_build_puts_it(tmp_path, tutorial_short, variant):
    # F28-95: overlay_bbox suponía subtítulos con su propia cuenta; en vertical sin subtítulos build ponía el CTA en
    # y=1376 y los avisos de plataforma y de marca de agua lo buscaban en y=938
    sb = json.loads(json.dumps(tutorial_short)); sb["brand"] = "think28"
    if variant != "caption_style":
        sb.pop("caption_style", None)
    if variant == "subtítulos sin estilo":
        sb["captions"] = [{"start": 0.5, "end": 2.0, "text": "hola"}]
    W, H = sb["canvas"]["width"], sb["canvas"]["height"]
    cta = next(o for o in sb["overlays"] if o["type"] == "cta")
    cta.pop("x", None); cta.pop("y", None)
    x, y = _cta_in_html(sb, tmp_path, "p")
    bb = G.overlay_bbox(cta, W, H, sb)
    assert bb[:2] == [x, y]
    if variant == "sin subtítulos":
        assert y == H - 80 - build.CTA_H - 24


def test_full_screen_overlays_have_no_box():
    assert G.overlay_bbox({"type": "card", "id": "c"}, 1920, 1080) is None
    assert G.overlay_bbox({"type": "box", "id": "b", "x": 100, "y": 200, "text": "abcd"}, 1920, 1080) == [100, 200, 260, 280]


def _sb(*overlays, **kw):
    return {"canvas": {"width": 1920, "height": 1080}, "overlays": list(overlays), **kw}


def test_collisions_report_text_and_cards_under_overlays():
    box = {"id": "b1", "type": "box", "x": 100, "y": 900, "text": "Paso uno", "start": 1.0, "end": 4.0}
    card = {"id": "k1", "type": "card", "start": 10.0, "end": 12.0}
    gfx = {"events": [{"kind": "editor_text", "text": "SPEED 1", "bbox": [120, 890, 400, 960], "start": 2.0, "end": 6.0},
                      {"kind": "scene_text", "text": "etiqueta", "bbox": [120, 890, 400, 960], "start": 1.0, "end": 2.5},
                      {"kind": "editor_text", "text": "lejos", "bbox": [1500, 50, 1800, 120], "start": 1.0, "end": 4.0}],
           "cards": [{"color": "#f0a020", "start": 11.0, "end": 13.0}], "burned_subtitles": True}
    out = G.collisions(_sb(box, card, captions=[{"start": 0, "end": 1, "text": "x"}]), gfx)
    assert any(x.startswith("b1 (box) pisa el texto 'SPEED 1'") and "2.0–4.0" in x for x in out)
    assert not any("etiqueta" in x for x in out)                  # texto de escena de menos de 2 s: no cuenta
    assert not any("lejos" in x for x in out)
    assert any(x.startswith("k1 (card) tapa la tarjeta del propio vídeo") for x in out)
    assert any("subtítulos quemados" in x for x in out)


def test_watermark_pass_joins_the_pieces_the_ocr_loses():
    ev = [{"kind": "editor_text", "text": "MARCA", "bbox": [1700, 40, 1880, 90], "start": 0.0, "end": 30.0, "frames": 30},
          {"kind": "editor_text", "text": "MAR", "bbox": [1702, 41, 1878, 91], "start": 35.0, "end": 60.0, "frames": 25},
          {"kind": "editor_text", "text": "Paso 1", "bbox": [100, 900, 400, 960], "start": 5.0, "end": 8.0, "frames": 3}]
    out = G.watermark_pass(ev, dur=60.0, cw=1920)
    summary = [e for e in out if e.get("summary")]
    assert len(summary) == 1 and summary[0]["text"] == "MARCA" and summary[0]["start"] == 0.0 and summary[0]["end"] == 60.0
    assert [e["kind"] for e in out[:3]] == ["watermark", "watermark", "editor_text"]


def test_merge_split_rejoins_a_watermark_cut_in_pieces():
    ev = [{"text": "MARCA", "bbox": [1700, 40, 1880, 90], "start": 0.0, "end": 4.0, "frames": 4, "boxes": [1], "angles": [0]},
          {"text": "MARCA:", "bbox": [1701, 40, 1881, 90], "start": 6.0, "end": 9.0, "frames": 3, "boxes": [2], "angles": [0]},
          {"text": "MARCA", "bbox": [1700, 40, 1880, 90], "start": 20.0, "end": 22.0, "frames": 2, "boxes": [3], "angles": [0]}]
    out = G._merge_split(ev)
    assert [(e["start"], e["end"], e["text"]) for e in out] == [(0.0, 9.0, "MARCA:"), (20.0, 22.0, "MARCA")]


def test_zone_report_counts_busy_time_and_free_windows():
    res = {"canvas": [1920, 1080], "duration": 10.0, "sample_fps": 1.0, "cards": [],
           "events": [{"bbox": [50, 50, 300, 120], "start": 0.0, "end": 5.0}]}
    rep = G.zone_report(res)
    assert rep["top-left"] == {"busy_pct": 50, "free_windows": [[5.0, 10.0]]}
    assert rep["center"] == {"busy_pct": 0, "free_windows": [[0.0, 10.0]]}


# ---------- subtítulos que tapan texto del vídeo (F28-485) ----------
# El caso del E2E de NemesIIS: «ASP.NET Core y .NET 5 o posterior: no afectados» (y 945–977 en el lienzo de 1920×1080)
# quedó debajo de un subtítulo por frase con el estilo por defecto (bottom 56, 40 px) y no lo vio nadie hasta la hoja de
# contacto del render.
ASP = {"kind": "text", "text": "ASP.NET Core y .NET 5 o posterior: no afectados", "bbox": [652, 945, 1268, 977],
       "start": 20.5, "end": 24.0}


def _cue(text: str, start: float, end: float, W: int = 1920, H: int = 1080, bottom: int = 56, size: int = 40) -> dict:
    return {"start": start, "end": end, "text": text, "bbox": build.phrase_caption_box(text, W, H, bottom, size)}


def _video(path, W: int = 192, H: int = 108, frames: int = 4, fps: int = 2):
    """Vídeo de verdad pero mínimo, escrito con OpenCV (no hace falta ffmpeg): solo para que cv2 lea su tamaño."""
    import cv2
    import numpy as np
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (W, H))
    for _ in range(frames):
        vw.write(np.full((H, W, 3), 200, np.uint8))
    vw.release()
    return path


def test_caption_hits_finds_the_label_under_the_subtitle():
    cue = _cue("Sin usuario, sin contraseña y sin que nadie haga clic.", 20.0, 22.6)
    assert cue["bbox"][3] == 1080 - 56 and 945 < cue["bbox"][1] < 977  # tapa la mitad de abajo del rótulo
    far = dict(ASP, bbox=[652, 300, 1268, 340], text="arriba del todo")
    later = dict(ASP, start=30.0, end=33.0, text="más tarde")
    hits = G.caption_hits([cue], [ASP, far, later])
    assert [(h["caption"], h["text"], h["start"], h["end"]) for h in hits] == [(0, ASP["text"], 20.5, 22.6)]
    w = G.caption_hit_warnings(hits, 1080, 1)
    assert len(w) == 1 and w[0].startswith("subtítulo 1 (20.5–22.6 s, «Sin usuario, sin contraseña y sin que n…»)")
    assert "«ASP.NET Core y .NET 5 o posterior: no a…» (y 945–977)" in w[0]
    assert "caption_style.bottom >= 147" in w[0]                       # 1080 − 945 + 12: el subtítulo queda por encima
    up = _cue(cue["text"], 20.0, 22.6, bottom=147)
    assert G.caption_hits([up], [ASP]) == []                           # y así ya no lo tapa


def test_caption_hits_ignores_a_label_the_subtitle_barely_touches():
    cue = _cue("Corta.", 20.0, 22.0)                                   # caja estrecha en el centro
    side = dict(ASP, bbox=[40, 960, 600, 1000])                        # el rótulo a la izquierda, fuera de la caja
    assert G.caption_hits([cue], [side]) == []


def test_caption_hit_warnings_caps_the_list_and_suspects_burned_subtitles():
    cues = [_cue(f"frase número {k} bastante larga para el ancho", k * 3.0, k * 3.0 + 2.5) for k in range(8)]
    evs = [dict(ASP, text=f"subtítulo quemado {k}", start=k * 3.0, end=k * 3.0 + 2.5) for k in range(8)]
    w = G.caption_hit_warnings(G.caption_hits(cues, evs), 1080, len(cues))
    assert sum(x.startswith("subtítulo ") for x in w) == 5
    assert any(x.startswith("… y 3 choques más") for x in w)
    assert any("subtítulos quemados" in x for x in w)


def test_caption_band_covers_three_lines_above_the_subtitles():
    cue = _cue("Una frase.", 0.0, 2.0)
    room = round(3 * 40 * 1.25 + 16)
    x0, y0, x1, y1 = G.caption_band([cue], 1920, 1080, 56, room)
    assert (x0, x1) == (0, 1920) and y1 == 1080 - 56 + 8 and y0 % 8 == 0
    assert y0 <= 1080 - 56 - room - 40 < y0 + 8                        # tres líneas y 40 px de margen, redondeado a 8
    tall = dict(cue, bbox=[100, 600, 1820, 1024])                      # un subtítulo más alto amplía la franja
    assert G.caption_band([tall], 1920, 1080, 56, room)[1] <= 560


def test_collisions_add_subtitles_over_video_text_when_given_their_boxes():
    sb = {"canvas": {"width": 1920, "height": 1080}, "overlays": [], "captions": [{"start": 20.0, "end": 22.6, "text": "x"}]}
    cue = _cue("Sin usuario, sin contraseña y sin que nadie haga clic.", 20.0, 22.6)
    gfx = {"events": [dict(ASP, kind="editor_text"), dict(ASP, kind="scene_text", start=21.0, end=22.0, text="un instante")]}
    out = G.collisions(sb, gfx, [cue])
    assert len(out) == 1 and "tapa el texto del vídeo «ASP.NET Core" in out[0]   # el de menos de 2 s no cuenta
    assert G.collisions(sb, gfx) == []                                            # sin las cajas, como antes
    assert G.collisions(sb, dict(gfx, burned_subtitles=True), [cue]) == [
        "el vídeo ya trae subtítulos quemados: quita `captions` o súbelos con `caption_style.bottom`"]


def test_caption_text_check_skips_what_it_cannot_read(tmp_path):
    cue = _cue("Hola.", 0.0, 1.0)
    sb = {"source": {"video": "clip.mp4"}}
    assert G.caption_text_check({}, tmp_path, [cue], (1920, 1080), 56, 166)["reason"] == "sin vídeo de origen"
    assert G.caption_text_check(sb, tmp_path, [cue], (1920, 1080), 56, 166)["status"] == "skipped"
    (tmp_path / "clip.mp4").write_bytes(b"no es un video")
    r = G.caption_text_check(sb, tmp_path, [cue], (1920, 1080), 56, 166)
    assert r["status"] == "skipped" and "no se puede leer" in r["reason"]
    _video(tmp_path / "clip.mp4", 108, 192)                            # vertical en un lienzo apaisado
    r = G.caption_text_check(sb, tmp_path, [cue], (1920, 1080), 56, 166)
    assert r["status"] == "skipped" and "proporción" in r["reason"]
    _video(tmp_path / "clip.mp4")                                      # sin ffmpeg (el fixture de conftest): skipped, sin caché
    r = G.caption_text_check(sb, tmp_path, [cue], (1920, 1080), 56, 166)
    assert r["status"] == "skipped" and r["hits"] == [] and not (tmp_path / ".frame28").exists()


def test_caption_text_check_keeps_the_scan_in_a_cache_next_to_the_storyboard(tmp_path, monkeypatch):
    _video(tmp_path / "clip.mp4")
    sb = {"source": {"video": "clip.mp4"}}
    cue = _cue("Sin usuario, sin contraseña y sin que nadie haga clic.", 20.0, 22.6)
    calls = []

    def fake_scan(video, band, canvas, fps=G.BAND_FPS, gpu=None, max_ocr=G.BAND_MAX_OCR):
        calls.append((band, canvas, gpu))
        return {"events": [ASP], "samples": 60, "ocr_calls": 3, "partial": False, "seconds": 1.5}

    monkeypatch.setattr(G, "band_scan", fake_scan)
    r = G.caption_text_check(sb, tmp_path, [cue], (1920, 1080), 56, 166)
    assert r["status"] == "ok" and not r["cached"] and r["ocr_calls"] == 3 and len(r["hits"]) == 1
    assert "caption_style.bottom >= 147" in r["warnings"][0]
    assert calls[0][0] == G.caption_band([cue], 1920, 1080, 56, 166) and calls[0][2] is None   # OCR en CPU (F28-116)
    assert len(list((tmp_path / ".frame28" / "text").glob("*.json"))) == 1
    other = _cue("Otra frase en otro idioma, más corta.", 20.0, 22.6)       # misma franja: sirve a todos los idiomas
    r2 = G.caption_text_check(sb, tmp_path, [other], (1920, 1080), 56, 166)
    assert r2["cached"] and r2["ocr_calls"] == 0 and len(calls) == 1 and len(r2["hits"]) == 1
    (tmp_path / "clip.mp4").unlink(); _video(tmp_path / "clip.mp4", frames=6)  # otro vídeo: se vuelve a leer
    G.caption_text_check(sb, tmp_path, [cue], (1920, 1080), 56, 166)
    assert len(calls) == 2


def test_caption_text_check_does_not_cache_a_partial_scan(tmp_path, monkeypatch):
    _video(tmp_path / "clip.mp4")
    monkeypatch.setattr(G, "band_scan", lambda *a, **k: {"events": [], "samples": 9, "ocr_calls": G.BAND_MAX_OCR,
                                                         "partial": True, "seconds": 30.0})
    r = G.caption_text_check({"source": {"video": "clip.mp4"}}, tmp_path, [_cue("Hola.", 0, 1)], (1920, 1080), 56, 166)
    assert r["status"] == "partial" and any("comprobación parcial" in w for w in r["warnings"])
    assert not (tmp_path / ".frame28").exists()


def test_band_scan_reads_a_still_label_and_skips_what_moves(tmp_path, monkeypatch):
    # De punta a punta con ffmpeg y el OCR de verdad: un rótulo quieto en la franja (como el de NemesIIS) se lee; un texto
    # que se mueve en otras columnas (el cuerpo de quien habla, en un vídeo de persona hablando) no llega al OCR.
    import cv2
    import numpy as np
    from frame28 import env
    from conftest import REAL_BAND_SCAN
    if not env.find_tool("ffmpeg", "FRAME28_FFMPEG"):
        pytest.skip("sin ffmpeg")
    W, H, fps = 960, 540, 10
    vw = cv2.VideoWriter(str(tmp_path / "clip.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), fps, (W, H))
    for k in range(6 * fps):                                           # 6 s
        fr = np.full((H, W, 3), 238, np.uint8)
        if k >= 2 * fps:                                               # el rótulo entra a los 2 s y se queda
            cv2.putText(fr, "ASP.NET Core no afectado", (250, 480), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (60, 60, 60), 2, cv2.LINE_AA)
        cv2.putText(fr, "MOVIMIENTO", (730 + 3 * (k % 16), 420), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (40, 40, 40), 2, cv2.LINE_AA)
        vw.write(fr)
    vw.release()
    monkeypatch.setattr(G, "band_scan", REAL_BAND_SCAN)
    r = G.band_scan(tmp_path / "clip.mp4", [0, 392, W, 512], (W, H))
    assert r["samples"] == 12 and not r["partial"] and r["ocr_calls"] <= 2      # el rótulo se lee una vez: luego no cambia
    texts = [e["text"] for e in r["events"]]
    assert any("afectado" in t for t in texts) and not any("MOVIM" in t.upper() for t in texts)
    ev = next(e for e in r["events"] if "afectado" in e["text"])
    assert 440 <= ev["bbox"][1] < 470 and ev["bbox"][3] <= 500 and ev["start"] == 2.0 and ev["end"] == 6.0
