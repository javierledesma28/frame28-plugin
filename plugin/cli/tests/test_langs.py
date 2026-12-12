"""Render multilingüe (F28-482): base una vez, capa de cada idioma compuesta encima con ffmpeg."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from frame28 import langs as L

RGBA_PNG_HEAD = b"\x89PNG\r\n\x1a\n" + bytes(17) + b"\x06"   # lo que mira png_has_alpha: tipo de color 6 (RGBA)


def _sb(lang: str, caps: list[tuple[float, float, str]], card: str = "Gracias", **extra) -> dict:
    sb = {"version": 1, "meta": {"title": "prueba", "lang": lang}, "canvas": {"width": 1920, "height": 1080, "fps": 30},
          "duration": 30.0, "source": {"video": "clip.mp4", "audio": "voice.wav", "duration": 29.0}, "brand": "think28",
          "captions": [{"start": a, "end": b, "text": t} for a, b, t in caps],
          "overlays": [{"id": "k0", "type": "kinetic", "start": 0.5, "end": 2.0, "x": 1150, "y": 230, "lines": [[{"text": "Igual", "at": 0.5}]]},
                       {"id": "cierre", "type": "brand_card", "start": 29.0, "end": 30.0, "bg": "black", "title": card}],
          "watermark": "Frame28 Studio"}
    sb.update(extra)
    return sb


def _write(folder: Path, name: str, sb: dict) -> Path:
    p = folder / name
    p.write_text(json.dumps(sb, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.fixture
def case(tmp_path):
    es = _write(tmp_path, "storyboard.json", _sb("es", [(0.2, 1.4, "Hola"), (1.4, 3.0, "Qué tal")]))
    _write(tmp_path, "storyboard.en.json", _sb("en", [(0.2, 1.4, "Hi"), (1.4, 3.0, "How are you")], "Thanks"))
    _write(tmp_path, "storyboard.pt.json", _sb("pt", [(0.2, 1.4, "Olá"), (1.4, 3.0, "Tudo bem")], "Obrigado"))
    return es


def test_find_storyboards_from_the_base_or_from_a_translation(case):
    got = L.find_storyboards(case, ["es", "en", "pt"])
    assert {k: v.name for k, v in got.items()} == {"es": "storyboard.json", "en": "storyboard.en.json", "pt": "storyboard.pt.json"}
    got = L.find_storyboards(case.with_name("storyboard.en.json"), ["en", "es"])
    assert {k: v.name for k, v in got.items()} == {"en": "storyboard.en.json", "es": "storyboard.json"}
    with pytest.raises(SystemExit, match="falta el storyboard de fr.*i18n apply"):
        L.find_storyboards(case, ["es", "fr"])


def test_plan_puts_identical_overlays_in_the_base_and_translated_ones_in_each_layer(case):
    sbs = {k: L._read(p) for k, p in L.find_storyboards(case, ["es", "en", "pt"]).items()}
    p = L.plan(sbs, 30)
    assert p["composite"] == ["es", "en", "pt"] and p["full"] == {}
    assert p["shared"] == ["k0"]
    assert {k: [o["id"] for o in v] for k, v in p["per_lang"].items()} == {"es": ["cierre"], "en": ["cierre"], "pt": ["cierre"]}
    base = L.base_storyboard(sbs["es"], p["shared"])
    assert base["captions"] == [] and "watermark" not in base and [o["id"] for o in base["overlays"]] == ["k0"]
    lay = L.layer_storyboard(sbs["en"], p["per_lang"]["en"])
    assert [o["id"] for o in lay["overlays"]] == ["cierre"] and lay["captions"][0]["text"] == "Hi" and lay["watermark"]


def test_plan_sends_to_full_render_what_cannot_be_isolated_and_says_why(case):
    sbs = {k: L._read(p) for k, p in L.find_storyboards(case, ["es", "en", "pt"]).items()}
    sbs["en"]["caption_style"] = {"preset": "karaoke", "words": "words.json"}
    sbs["pt"]["canvas"] = {"width": 1080, "height": 1920, "fps": 30}
    p = L.plan(sbs, 30)
    assert "karaoke" in p["full"]["en"] and "canvas" in p["full"]["pt"]
    assert p["composite"] == [] and "un solo idioma" in p["full"]["es"]   # uno solo por composición no ahorra nada


def test_plan_full_render_for_a_translated_behind_or_a_long_changing_overlay(case):
    sbs = {k: L._read(p) for k, p in L.find_storyboards(case, ["es", "en", "pt"]).items()}
    for lang, text in (("es", "DETRÁS"), ("en", "BEHIND"), ("pt", "ATRÁS")):
        sbs[lang]["overlays"].append({"id": "bh", "type": "behind", "start": 1.0, "end": 2.0, "text": text})
    p = L.plan(sbs, 30)
    assert all("detrás del hablante" in p["full"][x] for x in ("es", "en", "pt"))
    sbs = {k: L._read(p) for k, p in L.find_storyboards(case, ["es", "en", "pt"]).items()}
    for lang in sbs:
        sbs[lang]["overlays"][0].update(lines=[[{"text": lang, "at": 0.5}]], end=10.0)   # 9,5 s de 30 que cambian: más del 15 % del vídeo
    p = L.plan(sbs, 30)
    assert all("capturarlos uno a uno" in p["full"][x] for x in ("es", "en", "pt"))


def test_layer_segments_one_state_per_phrase_and_one_per_frame_where_it_moves():
    caps = [{"start": 0.25, "end": 0.6, "text": "a"}, {"start": 0.6, "end": 0.8, "text": "b"}]
    segs, reps = L.layer_segments(caps, {8, 9}, 10, 10)
    # 0,25 s cae entre los fotogramas 2 y 3: se ve desde el 3 (t=0,3 >= 0,25), como el tl.set del HTML
    assert [(a, b) for a, b, _ in segs] == [(0, 3), (3, 6), (6, 8), (8, 9), (9, 10)]
    assert reps[("c",)] == 1 and reps[("c", 0)] == 4 and reps[("c", 1)] == 6
    assert reps[("f", 8)] == 8 and reps[("f", 9)] == 9


def test_concat_changes_half_a_frame_early_and_on_a_fine_time_base():
    txt = L.concat_text([(0, 3, "a.png"), (3, 6, "b.png"), (6, 8, "a.png"), (8, 9, "c.png"), (9, 10, "c.png")], 10)
    lines = txt.splitlines()
    assert lines[0] == "ffconcat version 1.0"
    files = [l for l in lines if l.startswith("file")]
    durs = [float(l.split()[1]) for l in lines if l.startswith("duration")]
    # los dos tramos de c se funden; el último no se repite (el overlay lo mantiene): con la repetición sobraba un fotograma
    assert files == ["file 'a.png'", "file 'b.png'", "file 'a.png'", "file 'c.png'"]
    assert durs == pytest.approx([0.25, 0.3, 0.2, 0.25])        # cambios en 0,25 / 0,55 / 0,75 s; el último hasta 1,0 s
    assert all(l == "option framerate 20" for l in lines if l.startswith("option"))


def test_conflicts_when_something_of_the_base_covers_the_layer():
    base = [{"id": "bg", "owner": None, "rank": (1, -1), "start": 0, "end": 5},
            {"id": "cta", "owner": "cta", "rank": (6, 3), "start": 4.5, "end": 6}]
    layer = [{"id": "cierre", "owner": "cierre", "rank": (5, 2), "start": 5, "end": 6},
             {"id": "caps", "owner": None, "rank": L.CAPTIONS_RANK, "start": 0, "end": 6}]
    c = L.conflicts(base, layer, {"cierre": 2, "cta": 3})
    assert len(c) == 1 and "cierre queda debajo de cta" in c[0]
    base[1]["start"] = 6.5; base[1]["end"] = 7
    assert L.conflicts(base, layer, {"cierre": 2, "cta": 3}) == []


def test_stack_of_reads_layers_from_the_generated_html(case):
    sb = L._read(case)
    st = L.stack_for(sb, case, case.parent / "p", layer_only=False)
    by = {e["id"]: e for e in st}
    assert by["bg"]["rank"] == (1, -1) and by["caps"]["rank"] == L.CAPTIONS_RANK and by["wm"]["rank"] == L.WATERMARK_RANK
    assert by["cierre"]["rank"][0] == 5 and (by["cierre"]["start"], by["cierre"]["end"]) == (29.0, 30.0)


def test_layer_only_build_has_no_video_no_voice_and_a_transparent_page(case):
    from frame28.build import build_project
    r = build_project(case, case.parent / "capa", sb=L.layer_storyboard(L._read(case), []), layer_only=True, make_matte=False)
    html = Path(r["index"]).read_text(encoding="utf-8")
    assert '<video id="bg"' not in html and "<audio" not in html and "background: transparent" in html
    assert "#caps, #wm { will-change: transform; }" in html      # texto en grises, como el render
    assert 'id="caps"' in html and 'id="wm"' in html
    html = Path(build_project(case, case.parent / "normal")["index"]).read_text(encoding="utf-8")
    assert '<video id="bg"' in html and "background: #000" in html and "will-change: transform; }" not in html


def test_composite_cmd_reads_the_base_once_and_keeps_bt709():
    cmd = L.composite_cmd("ffmpeg", Path("base.mp4"), [(Path("es.ffconcat"), Path("o-es.mp4")), (Path("en.ffconcat"), Path("o-en.mp4"))], 18, False, 4560)
    assert cmd.count("-i") == 3 and cmd[cmd.index("-i") + 1] == "base.mp4"
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert fc.startswith("[0:v]split=2[b0][b1]") and fc.count("out_color_matrix=bt709") == 2
    assert cmd.count("-c:a") == 2 and cmd.count("copy") == 2 and cmd.count("libx264") == 2
    assert cmd[-1] == "o-en.mp4" and "o-es.mp4" in cmd and cmd.count("-frames:v") == 2 and "4560" in cmd
    gpu = L.composite_cmd("ffmpeg", Path("b.mp4"), [(Path("x"), Path("y.mp4"))], 18, True)
    assert "h264_nvenc" in gpu and gpu[gpu.index("-cq") + 1] == "18" and gpu[gpu.index("-preset") + 1] == "p3"


def test_render_langs_renders_the_base_once_and_composes_every_language(case, monkeypatch):
    from frame28 import env, media
    from frame28 import render as R
    renders, snaps, ffruns = [], [], []

    def fake_render(project, output, *a, **k):
        renders.append(Path(project).name); Path(output).parent.mkdir(parents=True, exist_ok=True); Path(output).write_bytes(b"mp4")
        return {"ok": True, "output": str(output), "time": "1s", "log_tail": ""}

    def fake_snapshot(project, times, out_dir, timeout=0):
        snaps.append((Path(project).name, list(times)))
        out_dir.mkdir(parents=True, exist_ok=True)
        files = []
        for n, _ in enumerate(times):
            f = out_dir / f"frame-{n:02d}.png"; f.write_bytes(RGBA_PNG_HEAD); files.append(f)
        return files

    def fake_run(cmd, **k):
        ffruns.append(cmd)
        for x in cmd:
            if str(x).endswith(".mp4") and "langs-base" not in str(x):
                Path(x).write_bytes(b"mp4")
        class R_: returncode = 0; stdout = ""; stderr = ""
        return R_()

    monkeypatch.setattr(R, "render", fake_render)
    monkeypatch.setattr(L, "snapshot", fake_snapshot)
    monkeypatch.setattr(env, "run", fake_run)
    monkeypatch.setattr(env, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(L, "frame_count", lambda v: 900)
    r = L.render_langs(case, ["es", "en", "pt"], case.parent / "out" / "v.mp4", make_sheet=False, gpu=False)
    assert renders == ["langs-base"]                                   # una sola base
    assert sorted(s[0] for s in snaps) == ["langs-en", "langs-es", "langs-pt"]
    assert len(ffruns) == 1 and sum(1 for x in ffruns[0] if str(x).endswith(".ffconcat")) == 3
    assert ffruns[0].count("-frames:v") == 3 and "900" in ffruns[0]       # cada salida con los fotogramas de la base
    assert {k: v["mode"] for k, v in r["langs"].items()} == {"es": "composite", "en": "composite", "pt": "composite"}
    assert Path(r["langs"]["en"]["output"]).name == "v-en.mp4"
    # estados: sin frase, dos frases y los fotogramas de la tarjeta de cierre (29–30 s con uno de margen)
    times = dict(snaps)["langs-es"]
    assert len(times) == 3 + len(range(869, 900)) and times == sorted(times)
    concat = (case.parent / "langs-en" / "frames" / "layer.ffconcat").read_text(encoding="utf-8")
    assert concat.startswith("ffconcat version 1.0") and "option framerate 60" in concat


def test_render_langs_full_render_for_the_language_that_cannot_be_composed(case, monkeypatch):
    from frame28 import env
    from frame28 import render as R
    sb = L._read(case.with_name("storyboard.pt.json")); sb["caption_style"] = {"preset": "pages", "words": "words.json"}
    _write(case.parent, "storyboard.pt.json", sb)
    renders = []
    monkeypatch.setattr(R, "render", lambda project, output, *a, **k: (renders.append(Path(project).name), Path(output).parent.mkdir(parents=True, exist_ok=True),
                                                                     Path(output).write_bytes(b"x"), {"ok": True, "time": "1s", "log_tail": ""})[-1])
    monkeypatch.setattr(L, "snapshot", lambda project, times, out_dir, timeout=0: [
        (out_dir.mkdir(parents=True, exist_ok=True), (out_dir / f"f{n}.png").write_bytes(RGBA_PNG_HEAD), out_dir / f"f{n}.png")[-1] for n, _ in enumerate(times)])
    monkeypatch.setattr(L, "frame_count", lambda v: 900)
    monkeypatch.setattr(env, "run", lambda cmd, **k: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(env, "ffmpeg", lambda: "ffmpeg")
    r = L.render_langs(case, ["es", "en", "pt"], case.parent / "out" / "v.mp4", make_sheet=False, gpu=False)
    assert sorted(renders) == ["langs-base", "langs-full-pt"]
    assert r["langs"]["pt"]["mode"] == "full" and "pages" in r["langs"]["pt"]["reason"]
    assert r["langs"]["es"]["mode"] == r["langs"]["en"]["mode"] == "composite"


def test_cli_render_langs_checks_its_arguments(case, tmp_path):
    from click.testing import CliRunner
    from frame28.cli import main
    r = CliRunner().invoke(main, ["render", str(case), "--langs", "es,es", "-o", str(tmp_path / "v.mp4")])
    assert r.exit_code != 0 and "sin repetir" in r.output
    r = CliRunner().invoke(main, ["render", str(tmp_path), "--langs", "es,en", "-o", str(tmp_path / "v.mp4")])
    assert r.exit_code != 0 and "storyboard" in r.output


def test_opaque_captures_become_rgba_so_ffmpeg_does_not_drop_frames(tmp_path):
    # Chrome guarda sin alfa la captura sin nada transparente (tarjeta de cierre a pantalla completa); el cambio de formato a
    # mitad del concat hacía que ffmpeg rehiciera el grafo y perdiera 16 fotogramas de la tarjeta (medido, F28-482)
    import cv2
    import numpy as np
    from frame28.imgio import imread, imwrite
    rgb = imwrite(tmp_path / "rgb.png", np.full((4, 6, 3), 30, np.uint8))
    rgba = imwrite(tmp_path / "rgba.png", np.zeros((4, 6, 4), np.uint8))
    assert not L.png_has_alpha(rgb) and L.png_has_alpha(rgba)
    L.ensure_rgba(rgb, tmp_path / "a.png"); L.ensure_rgba(rgba, tmp_path / "b.png")
    a = imread(tmp_path / "a.png", cv2.IMREAD_UNCHANGED)
    assert a.shape == (4, 6, 4) and (a[..., 3] == 255).all() and (a[..., :3] == 30).all()
    assert (tmp_path / "b.png").read_bytes() == rgba.read_bytes()


def test_render_langs_full_render_when_the_composite_loses_frames(case, monkeypatch):
    from frame28 import env
    from frame28 import render as R
    renders = []
    monkeypatch.setattr(R, "render", lambda project, output, *a, **k: (renders.append(Path(project).name), Path(output).parent.mkdir(parents=True, exist_ok=True),
                                                                     Path(output).write_bytes(b"x"), {"ok": True, "time": "1s", "log_tail": ""})[-1])
    monkeypatch.setattr(L, "snapshot", lambda project, times, out_dir, timeout=0: [
        (out_dir.mkdir(parents=True, exist_ok=True), (out_dir / f"f{n}.png").write_bytes(RGBA_PNG_HEAD), out_dir / f"f{n}.png")[-1]
        for n, _ in enumerate(times)])
    monkeypatch.setattr(env, "run", lambda cmd, **k: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(env, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(L, "frame_count", lambda v: 900 if Path(v).name in ("base.mp4", "v-es.mp4") else 884)
    r = L.render_langs(case, ["es", "en", "pt"], case.parent / "out" / "v.mp4", make_sheet=False, gpu=False)
    assert r["langs"]["es"]["mode"] == "composite"
    assert r["langs"]["en"]["mode"] == "full" and "884 fotogramas de 900" in r["langs"]["en"]["reason"]
    assert sorted(renders) == ["langs-base", "langs-full-en", "langs-full-pt"]
