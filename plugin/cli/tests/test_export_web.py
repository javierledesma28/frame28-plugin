"""export web (F28-483): MP4 liviano con faststart, póster WebP sin subtítulos y VTT, listos para un blog."""
from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np
import pytest

from frame28 import cover as C
from frame28 import render as R


@pytest.fixture(autouse=True)
def _ffmpeg_name(monkeypatch):
    """La orden se arma con el nombre a secas: la CI no tiene ffmpeg (FRAME28_SIN_FFMPEG) y aquí no se ejecuta."""
    from frame28 import env
    monkeypatch.setattr(env, "ffmpeg", lambda: "ffmpeg")


def _atom(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _mp4(path: Path, moov_first: bool = True) -> Path:
    parts = [_atom(b"ftyp", b"isom" + bytes(8)), _atom(b"moov", bytes(16)), _atom(b"mdat", bytes(64))]
    if not moov_first:
        parts[1], parts[2] = parts[2], parts[1]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(parts))
    return path


def test_web_size_takes_the_short_side_to_720_and_never_upscales():
    assert R.web_size(1920, 1080) == (1280, 720)
    assert R.web_size(1080, 1920) == (720, 1280)          # vertical: el lado corto es el ancho
    assert R.web_size(1080, 1080) == (720, 720)
    assert R.web_size(640, 360) == (640, 360)             # más chico que el destino: queda igual
    assert R.web_size(1366, 768, short=480) == (854, 480)  # siempre par


def test_web_args_faststart_libx264_and_aac():
    args = R.web_args(Path("in.mp4"), Path("out.mp4"), (1280, 720), (1920, 1080), True)
    assert args[args.index("-movflags") + 1] == "+faststart"
    assert args[args.index("-c:v") + 1] == "libx264" and args[args.index("-crf") + 1] == "27"
    assert args[args.index("-vf") + 1].startswith("scale=1280:720") and args[args.index("-b:a") + 1] == "96k"
    quiet = R.web_args(Path("in.mp4"), Path("out.mp4"), (640, 360), (640, 360), False, crf=30)
    assert "-vf" not in quiet and "-an" in quiet and quiet[quiet.index("-crf") + 1] == "30"


def test_moov_first_reads_the_atom_order(tmp_path):
    assert R.moov_first(_mp4(tmp_path / "a.mp4"))
    assert not R.moov_first(_mp4(tmp_path / "b.mp4", moov_first=False))


def test_pick_poster_time_is_the_middle_of_the_first_still_and_complete_stretch():
    # caso NemesIIS cada 0,5 s: título a 1,5 s, tarjetas quietas de 4 a 5 s, la frase debajo desde 5,5 s, fundido a 9 s
    scores = [(1.0, 0.0178), (1.5, 0.0276), (2.0, 0.0276), (2.5, 0.0276), (3.5, 0.0309), (4.0, 0.039), (4.5, 0.0389),
              (5.0, 0.0389), (5.5, 0.0426), (6.0, 0.0426), (6.5, 0.0426), (9.0, 0.0027), (9.5, 0.0197)]
    assert C.pick_poster_time(scores) == 4.5          # el póster hecho a mano para el blog es de 4,25 a 5 s
    assert C.pick_poster_time([(0.5, 0.01), (1.0, 0.03), (1.5, 0.02)]) == 1.0   # nada quieto: el primero con casi todo
    assert C.pick_poster_time([]) == 0.0


def test_poster_resizes_to_the_web_size_and_writes_webp(tmp_path, monkeypatch):
    import cv2
    from frame28 import media
    from frame28.imgio import imwrite

    seen = {}

    def fake_frame_at(video, t, out_png, width=None):
        seen["t"] = t
        return imwrite(out_png, np.full((1080, 1920, 3), 200, np.uint8))

    monkeypatch.setattr(media, "frame_at", fake_frame_at)
    monkeypatch.setattr(media, "probe", lambda v, loudness=True: {"duration": 30.0})
    monkeypatch.setattr(C, "edge_scores", lambda video, start, end, **k: [(0.5, 0.01), (2.0, 0.03), (3.0, 0.02)])
    r = C.poster(tmp_path / "clip.mp4", tmp_path / "web" / "x.webp", None, (1280, 720))
    assert r["picked"] and r["at"] == 2.0 and seen["t"] == 2.0 and r["size"] == [1280, 720]
    img = cv2.imdecode(np.fromfile(str(tmp_path / "web" / "x.webp"), np.uint8), cv2.IMREAD_COLOR)
    assert img.shape == (720, 1280, 3) and not list((tmp_path / "web").glob("*.png"))   # el PNG intermedio no queda
    r = C.poster(tmp_path / "clip.mp4", tmp_path / "web" / "y.webp", 7.25)
    assert not r["picked"] and seen["t"] == 7.25 and r["size"] == [1920, 1080]


@pytest.fixture
def case(tmp_path):
    """Montaje en dos idiomas: storyboard.json (es) y storyboard.en.json, su clip limpio y los vídeos de render --langs."""
    w = tmp_path / "work"; w.mkdir()
    (w / "clip.mp4").write_bytes(b"clean")
    for lang, text in (("es", "Hola a todos."), ("en", "Hello everyone.")):
        sb = {"version": 1, "meta": {"lang": lang}, "canvas": {"width": 1920, "height": 1080, "fps": 30}, "duration": 4.0,
              "source": {"video": "clip.mp4", "duration": 4.0}, "captions": [{"start": 0.5, "end": 2.0, "text": text}], "overlays": []}
        (w / ("storyboard.json" if lang == "es" else f"storyboard.{lang}.json")).write_text(json.dumps(sb), encoding="utf-8")
    out = tmp_path / "out"
    for name in ("x-es.mp4", "x-en.mp4", "x-pt.mp4"):
        _mp4(out / name)
    return tmp_path


def _fake_tools(monkeypatch, posters):
    from frame28 import env
    monkeypatch.setattr(R, "probe", lambda v, loudness=True: {"duration": 4.0, "video": {"width": 1920, "height": 1080}, "audio": {"codec": "aac"}})

    def fake_run_ok(cmd, what, **k):
        _mp4(Path(cmd[-1]))
        return None

    monkeypatch.setattr(env, "run_ok", fake_run_ok)

    def fake_poster(video, out_webp, at=None, size=None, **k):
        posters.append((Path(video).name, Path(out_webp).name, size))
        Path(out_webp).write_bytes(b"webp")
        return {"poster": str(out_webp), "at": at or 1.0, "source": str(video)}

    monkeypatch.setattr(C, "poster", fake_poster)


def test_export_web_writes_mp4_poster_from_the_clean_clip_and_vtt_of_each_language(case, monkeypatch):
    posters = []
    _fake_tools(monkeypatch, posters)
    out = case / "out"
    r = R.export_web([out / "x-es.mp4", out / "x-en.mp4", out / "x-pt.mp4"], storyboard=case / "work" / "storyboard.json")
    es, en, pt = r["outputs"]
    assert Path(es["mp4"]) == out / "web" / "x-es.mp4" and es["faststart"] and es["size"] == [1280, 720]
    assert posters[0] == ("clip.mp4", "x-es.webp", (1280, 720))        # del clip limpio, sin subtítulos
    assert "Hola a todos." in Path(es["vtt"]).read_text(encoding="utf-8")
    assert "Hello everyone." in Path(en["vtt"]).read_text(encoding="utf-8")   # x-en usa storyboard.en.json
    assert "vtt" not in pt and any("x-pt.mp4" in w and "«pt»" in w for w in r["warnings"])


def test_export_web_without_storyboard_warns_that_the_poster_may_carry_subtitles(case, monkeypatch):
    posters = []
    _fake_tools(monkeypatch, posters)
    r = R.export_web([case / "out" / "x-es.mp4"], out_dir=case / "pub")
    assert posters[0][0] == "x-es.mp4" and Path(r["outputs"][0]["mp4"]).parent == case / "pub"
    assert any("puede llevar subtítulos" in w for w in r["warnings"]) and any("sin --storyboard no hay VTT" in w for w in r["warnings"])
    with pytest.raises(SystemExit, match="pisaría"):
        R.export_web([case / "out" / "x-es.mp4"], out_dir=case / "out")


def test_export_web_suffix_that_is_not_a_language_uses_the_given_storyboard(tmp_path, monkeypatch):
    posters = []
    _fake_tools(monkeypatch, posters)
    sb = {"version": 1, "meta": {"lang": "es"}, "duration": 2.0, "source": {"video": "clip.mp4"},
          "captions": [{"start": 0.2, "end": 1.5, "text": "Una sola versión."}], "overlays": []}
    (tmp_path / "storyboard.json").write_text(json.dumps(sb), encoding="utf-8")
    (tmp_path / "clip.mp4").write_bytes(b"clean")
    r = R.export_web([_mp4(tmp_path / "out" / "demo-cut.mp4")], storyboard=tmp_path / "storyboard.json")
    assert "Una sola versión." in Path(r["outputs"][0]["vtt"]).read_text(encoding="utf-8")


def test_cli_export_web_passes_its_options(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from frame28.cli import main
    got = {}
    monkeypatch.setattr(R, "export_web", lambda *a: got.setdefault("args", a) and {"ok": True, "outputs": [], "warnings": []})
    v = _mp4(tmp_path / "x.mp4")
    res = CliRunner().invoke(main, ["export", "web", str(v), "--poster-at", "3.5", "--height", "480", "--crf", "30", "--json"])
    assert res.exit_code == 0, res.output
    videos, out_dir, sb, clean, at, short, crf, kbps = got["args"]
    assert videos == [str(v)] and out_dir is None and at == 3.5 and short == 480 and crf == 30 and kbps == 96
