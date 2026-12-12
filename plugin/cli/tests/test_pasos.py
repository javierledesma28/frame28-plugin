"""F28-93: prep, cut apply y audio paran con un mensaje claro si falla un paso de ffmpeg, prep no pierde voice.wav y
`--denoise none` normaliza al `--lufs` pedido (antes, -16 en una pasada)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from frame28 import audio as A
from frame28 import cut as K
from frame28 import env as E
from frame28 import media as M

LOUDNORM = '{\n "input_i" : "-30.0", "input_tp" : "-9.0", "input_lra" : "4.0", "input_thresh" : "-40.0", "target_offset" : "0.1"\n}'


def _fake_run(monkeypatch, fails=lambda cmd: False, stderr="", *modules):
    """`run` simulado en env (lo usa run_ok) y en los módulos dados; `fails(cmd)` decide qué orden sale con código 1."""
    seen: list[list[str]] = []

    def run(cmd, **kw):
        seen.append([str(c) for c in cmd])
        if fails(seen[-1]):
            return subprocess.CompletedProcess(cmd, 1, "", "Error opening input: Invalid data found when processing input")
        return subprocess.CompletedProcess(cmd, 0, "", stderr)

    for mod in (E, *modules):
        monkeypatch.setattr(mod, "run", run)
    for mod in (M, K, A):
        monkeypatch.setattr(mod, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(E, "ffmpeg", lambda: "ffmpeg")
    return seen


def test_run_ok_says_which_step_failed_and_how(monkeypatch):
    _fake_run(monkeypatch, fails=lambda cmd: True)
    with pytest.raises(SystemExit) as e:
        E.run_ok(["ffmpeg", "-i", "x.mp4"], "prep: extraer la voz de x.mp4")
    msg = str(e.value)
    assert msg.startswith("prep: extraer la voz de x.mp4: ffmpeg salió con el código 1")
    assert "Invalid data found" in msg


def test_prep_stops_when_the_voice_cannot_be_extracted(monkeypatch, tmp_path):
    monkeypatch.setattr(M, "probe", lambda v: {"video": {"width": 1920, "height": 1080}, "audio": {"codec": "aac"}})
    monkeypatch.setattr(M, "gpu_decode_args", lambda info, fps, width: None)
    _fake_run(monkeypatch, lambda cmd: "48000" in cmd, "", M)
    with pytest.raises(SystemExit) as e:
        M.prep(tmp_path / "in.mp4", tmp_path / "work")
    assert "prep: extraer la voz de in.mp4" in str(e.value)             # antes seguía y transcribe fallaba sin audio


def test_prep_extracts_the_voice_as_is(monkeypatch, tmp_path):
    monkeypatch.setattr(M, "probe", lambda v: {"video": {"width": 1920, "height": 1080}, "audio": {"codec": "aac"}})
    monkeypatch.setattr(M, "gpu_decode_args", lambda info, fps, width: None)
    seen = _fake_run(monkeypatch, lambda cmd: False, "", M)
    M.prep(tmp_path / "in.mp4", tmp_path / "work")
    assert not any("loudnorm" in " ".join(c) for c in seen)             # la sonoridad la pone audio.clean, al --lufs pedido


def _cli_prep(monkeypatch, tmp_path, args, clean_fails=False):
    work = tmp_path / "work"
    calls = {}

    def prep(video, out_dir, fps, width, **kw):
        calls["prep_kw"] = kw
        work.mkdir(parents=True, exist_ok=True)
        (work / "voice.wav").write_bytes(b"voz original"); (work / "audio16k.wav").write_bytes(b"16k")
        return {"clip": str(work / "clip.mp4"), "voice": str(work / "voice.wav"), "audio16k": str(work / "audio16k.wav")}


    def clean(src, dst, denoise, strength, lufs, highpass=80):
        calls.update(src=str(src), denoise=denoise, lufs=lufs, highpass=highpass)
        Path(dst).write_bytes(b"voz a medias")
        if clean_fails:
            raise SystemExit("audio: limpiar y normalizar voice.wav: ffmpeg salió con el código 1")
        return {"before": {"integrated_lufs": -31.0}, "after": {"integrated_lufs": lufs}}

    monkeypatch.setattr(M, "prep", prep)
    monkeypatch.setattr(A, "clean", clean)
    seen = _fake_run(monkeypatch)
    video = tmp_path / "in.mp4"; video.write_bytes(b"x")
    from frame28.cli import main
    r = CliRunner().invoke(main, ["prep", str(video), "-o", str(work), *args])
    return r, work, calls, seen


def test_cli_prep_keeps_voice_wav_when_cleaning_fails(monkeypatch, tmp_path):
    r, work, _, _ = _cli_prep(monkeypatch, tmp_path, [], clean_fails=True)
    assert r.exit_code != 0 and "audio: limpiar y normalizar" in str(r.exception or r.output)
    assert (work / "voice.wav").read_bytes() == b"voz original"           # antes se renombraba a voice_raw.wav y desaparecía
    assert not (work / "voice_raw.wav").exists() and not (work / "voice.clean.wav").exists()


def test_cli_prep_denoise_none_normalizes_to_the_requested_lufs(monkeypatch, tmp_path):
    r, work, calls, seen = _cli_prep(monkeypatch, tmp_path, ["--denoise", "none", "--lufs", "-14"])
    assert r.exit_code == 0, r.output
    calls.pop("prep_kw")
    assert calls == {"src": str(work / "voice.wav"), "denoise": "none", "lufs": -14.0, "highpass": 0}
    assert json.loads(r.output)["audio"]["lufs"] == -14.0
    assert (work / "voice_raw.wav").read_bytes() == b"voz original" and (work / "voice.wav").read_bytes() == b"voz a medias"
    assert any("16000" in c and str(work / "voice.wav") in c for c in seen)  # el audio de 16 kHz sale de la voz ya limpia


def test_cli_prep_default_cleans_with_highpass(monkeypatch, tmp_path):
    r, _, calls, _ = _cli_prep(monkeypatch, tmp_path, [])
    assert r.exit_code == 0, r.output
    assert calls["denoise"] == "afftdn" and calls["lufs"] == -14.0 and calls["highpass"] == 80


# --- F28-480: vídeo mudo + voz grabada aparte ------------------------------------------------------------------------

def _volumedetect(mean, peak):
    """Lo que escribe volumedetect (ffmpeg 9 monta el grafo dos veces y el primero sale con n_samples: 0)."""
    return ("[Parsed_volumedetect_1 @ 0] n_samples: 0\n[Parsed_volumedetect_1 @ 1] n_samples: 96000\n"
            f"[Parsed_volumedetect_1 @ 1] mean_volume: {mean} dB\n[Parsed_volumedetect_1 @ 1] max_volume: {peak} dB\n")


def _prep_separate(monkeypatch, tmp_path, take_dur=150.5, video_audio=None, tail_db=-60.0, voice_db=-25.4):
    """prep con `run` simulado: el vídeo dura 148 s y la toma `take_dur`. volumedetect da, en el tramo que entra (atrim
    con `end`), una media de `voice_db`; en la cola cortada (atrim sin `end`), un pico de `tail_db`."""
    video, take = tmp_path / "anim.mp4", tmp_path / "toma.webm"
    infos = {str(video): {"duration": 148.0, "video": {"width": 1920, "height": 1080}, "audio": video_audio},
             str(take): {"duration": take_dur, "video": None, "audio": {"codec": "opus"}}}
    monkeypatch.setattr(M, "probe", lambda v, **kw: infos[str(v)])
    monkeypatch.setattr(M, "gpu_decode_args", lambda info, fps, width: None)
    seen: list[list[str]] = []

    def run(cmd, **kw):
        seen.append([str(c) for c in cmd])
        af = seen[-1][seen[-1].index("-af") + 1] if "-af" in seen[-1] else ""
        err = ""
        if "volumedetect" in af:
            err = _volumedetect(voice_db, -3.3) if ":end=" in af else _volumedetect(-65.1, tail_db)
        return subprocess.CompletedProcess(cmd, 0, "", err)

    for mod in (E, M):
        monkeypatch.setattr(mod, "run", run)
        monkeypatch.setattr(mod, "ffmpeg", lambda: "ffmpeg")
    return video, take, seen


def test_prep_audio_takes_the_voice_from_the_take_minus_the_countdown(monkeypatch, tmp_path):
    video, take, seen = _prep_separate(monkeypatch, tmp_path)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    voice_cmd = next(c for c in seen if c[-1].endswith("voice.wav"))
    assert voice_cmd[voice_cmd.index("-i") + 1] == str(take)                       # la voz sale de la toma, no del vídeo
    assert voice_cmd[voice_cmd.index("-af") + 1] == "atrim=start=2.000,asetpts=PTS-STARTPTS,apad"
    assert voice_cmd[voice_cmd.index("-t") + 1] == "148.000"                        # misma duración que la imagen
    a16 = next(c for c in seen if c[-1].endswith("audio16k.wav"))
    assert a16[a16.index("-i") + 1].endswith("voice.wav")                           # el de 16 kHz, de la voz ya alineada
    assert not any(str(video) in c and "-vn" in c for c in seen)                    # el audio del vídeo no se toca
    assert r["audio_source"] == {"path": str(take), "offset": 2.0, "duration": 150.5}
    assert "warnings" not in r and r["voice"].endswith("voice.wav")
    saved = json.loads((tmp_path / "work" / "probe.json").read_text(encoding="utf-8"))
    assert saved["audio_source"]["offset"] == 2.0                                   # --keep-voice lo encuentra después


def test_prep_audio_negative_offset_delays_the_voice(monkeypatch, tmp_path):
    video, take, seen = _prep_separate(monkeypatch, tmp_path)
    M.prep(video, tmp_path / "work", audio=take, offset=-1.5)
    voice_cmd = next(c for c in seen if c[-1].endswith("voice.wav"))
    assert voice_cmd[voice_cmd.index("-af") + 1] == "adelay=delays=1500:all=1,apad"


def test_prep_audio_warns_when_the_cut_end_of_the_take_has_sound(monkeypatch, tmp_path):
    video, take, seen = _prep_separate(monkeypatch, tmp_path, take_dur=160.0, tail_db=-12.0)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    measures = [c for c in seen if any("volumedetect" in x for x in c)]
    assert all("-ss" not in c for c in measures)                                    # en un .webm sin índice -ss no cae bien
    assert [c[c.index("-af") + 1] for c in measures] == [
        "atrim=start=2.000:end=150.000,volumedetect",                               # la voz que entra, sin la cuenta atrás
        "atrim=start=150.000,volumedetect"]                                         # 148 s de vídeo + 2 s de cuenta atrás
    assert r["audio_source"]["trimmed_end_s"] == 10.0
    assert r["audio_source"]["voice_mean_db"] == -25.4 and r["audio_source"]["tail_peak_db"] == -12.0
    assert any("10.0 s después del final del vídeo" in w and "pico -12 dB" in w and "media de -25 dB" in w
               for w in r["warnings"])


def test_prep_audio_does_not_warn_for_a_silent_end(monkeypatch, tmp_path):
    # la toma real del caso (F28-480): voz con media de -25,4 dB, cola en silencio de sala con pico de -47
    video, take, _ = _prep_separate(monkeypatch, tmp_path, take_dur=152.2, tail_db=-47.0)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert r["audio_source"]["trimmed_end_s"] == 2.2 and "warnings" not in r     # silencio de sala: se corta sin ruido


def test_prep_audio_warns_for_a_quiet_voice_cut_at_the_end(monkeypatch, tmp_path):
    """Una toma grabada bajo (voz con media de -41 dB y picos de -38): con el umbral fijo de -35 dB se cortaba sin aviso."""
    video, take, _ = _prep_separate(monkeypatch, tmp_path, take_dur=153.0, tail_db=-38.0, voice_db=-41.1)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert any("3.0 s después del final del vídeo" in w and "pico -38 dB" in w for w in r["warnings"])


def test_prep_audio_quiet_take_with_a_silent_end_does_not_warn(monkeypatch, tmp_path):
    video, take, _ = _prep_separate(monkeypatch, tmp_path, take_dur=153.0, tail_db=-71.2, voice_db=-41.1)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert "warnings" not in r


def test_prep_audio_negative_offset_measures_from_the_start_of_the_take(monkeypatch, tmp_path):
    """La voz entra 1,5 s después de la imagen: entra la toma de 0 a 146,5 s y la cola empieza ahí."""
    video, take, seen = _prep_separate(monkeypatch, tmp_path, take_dur=150.0)
    M.prep(video, tmp_path / "work", audio=take, offset=-1.5)
    assert [c[c.index("-af") + 1] for c in seen if any("volumedetect" in x for x in c)] == [
        "atrim=start=0.000:end=146.500,volumedetect", "atrim=start=146.500,volumedetect"]


@pytest.mark.parametrize("voice_mean, threshold", [
    (-25.4, -31.4),           # la toma real: la cola en silencio (-47) queda 15 dB por debajo
    (-41.1, -47.1),           # toma grabada bajo
    (-80.0, M.TAIL_FLOOR_DB),  # toma casi muda: el ruido de sala no cuenta como sonido
    (None, M.TAIL_SOUND_DB),   # sin medida de la voz, el umbral fijo de antes
])
def test_tail_threshold_follows_the_voice(voice_mean, threshold):
    assert M.tail_threshold_db(voice_mean) == pytest.approx(threshold)


def test_volume_db_reads_the_measured_graph_and_not_the_empty_one(monkeypatch):
    monkeypatch.setattr(M, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(M, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", _volumedetect(-41.1, -37.7)))
    assert M.volume_db("toma.webm", 2.0, 10.0) == (-41.1, -37.7)
    monkeypatch.setattr(M, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "n_samples: 0\n"))
    assert M.volume_db("toma.webm", 200.0) == (None, None)                          # tramo vacío: sin aviso


def test_prep_audio_records_a_voice_shorter_than_the_video(monkeypatch, tmp_path):
    video, take, _ = _prep_separate(monkeypatch, tmp_path, take_dur=140.0)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert r["audio_source"]["silent_end_s"] == 10.0 and "warnings" not in r


def test_prep_audio_says_the_video_track_is_ignored(monkeypatch, tmp_path):
    video, take, _ = _prep_separate(monkeypatch, tmp_path, video_audio={"codec": "aac"})
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert any("audio propio y no se usa" in w for w in r["warnings"])


def test_prep_audio_measures_a_take_without_duration_in_its_header(monkeypatch, tmp_path):
    """Las tomas .webm de MediaRecorder no guardan la duración: se mide decodificando."""
    video, take, seen = _prep_separate(monkeypatch, tmp_path, take_dur=0)

    def run(cmd, **kw):
        seen.append([str(c) for c in cmd])
        vd = "volumedetect" in " ".join(seen[-1])
        err = "size=N/A time=00:02:40.00 bitrate=N/A" if seen[-1][-3:] == ["-f", "null", "-"] and not vd else ""
        if vd:
            err = _volumedetect(-25.0, -60.0)
        return subprocess.CompletedProcess(cmd, 0, "", err)

    for mod in (E, M):
        monkeypatch.setattr(mod, "run", run)
    r = M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert r["audio_source"]["duration"] == 160.0 and r["audio_source"]["trimmed_end_s"] == 10.0


@pytest.mark.parametrize("kw, msg", [
    ({"offset": 2.0}, "sin --audio no hay nada que desplazar"),
    ({"keep_voice": True, "audio": "toma.webm"}, "no se combina con --audio"),
])
def test_prep_refuses_inconsistent_options(tmp_path, kw, msg):
    with pytest.raises(SystemExit) as e:
        M.prep(tmp_path / "anim.mp4", tmp_path / "work", **kw)
    assert msg in str(e.value)


def test_prep_audio_refuses_an_offset_longer_than_the_take(monkeypatch, tmp_path):
    video, take, _ = _prep_separate(monkeypatch, tmp_path, take_dur=1.5)
    with pytest.raises(SystemExit) as e:
        M.prep(video, tmp_path / "work", audio=take, offset=2.0)
    assert "deja vacía la toma de toma.webm" in str(e.value)


def test_prep_without_audio_points_to_the_separate_take(monkeypatch, tmp_path):
    video, _, _ = _prep_separate(monkeypatch, tmp_path)
    r = M.prep(video, tmp_path / "work")
    assert "voice" not in r and any("--audio <toma> --offset <s>" in w for w in r["warnings"])


def test_prep_keep_voice_only_redoes_the_clip(monkeypatch, tmp_path):
    video, _, seen = _prep_separate(monkeypatch, tmp_path)
    work = tmp_path / "work"; work.mkdir()
    (work / "voice.wav").write_bytes(b"voz limpia"); (work / "audio16k.wav").write_bytes(b"16k")
    before = {"voice": str(work / "voice.wav"), "audio16k": str(work / "audio16k.wav"),
              "audio": {"denoise": "afftdn", "lufs": -14.0}, "audio_source": {"path": "toma.webm", "offset": 2.0}}
    (work / "probe.json").write_text(json.dumps(before), encoding="utf-8")
    monkeypatch.setattr(M, "duration", lambda p: 150.0)
    r = M.prep(video, work, keep_voice=True)
    assert not any(c[-1].endswith(("voice.wav", "audio16k.wav")) for c in seen)  # la voz no se rehace
    assert (work / "voice.wav").read_bytes() == b"voz limpia"
    assert r["voice_kept"] and r["audio"] == before["audio"] and r["audio_source"] == before["audio_source"]
    assert any("la voz dura 150.0 s y el vídeo nuevo 148.0 s" in w for w in r["warnings"])


def test_prep_keep_voice_without_a_prepared_voice_says_what_to_do(tmp_path):
    with pytest.raises(SystemExit) as e:
        M.prep(tmp_path / "anim.mp4", tmp_path / "work", keep_voice=True)
    assert "no hay voice.wav" in str(e.value) and "La primera vez, prep sin --keep-voice" in str(e.value)


@pytest.mark.parametrize("flag", ["--keep-voice", "--solo-video"])
def test_cli_prep_keep_voice_does_not_clean_the_voice_again(monkeypatch, tmp_path, flag):
    r, work, calls, _ = _cli_prep(monkeypatch, tmp_path, [flag])
    assert r.exit_code == 0, r.output
    assert calls["prep_kw"]["keep_voice"] is True and "src" not in calls          # clean no se llamó
    assert (work / "voice.wav").read_bytes() == b"voz original"


def test_cli_prep_passes_audio_and_offset_and_saves_the_cleaning(monkeypatch, tmp_path):
    take = tmp_path / "toma.webm"; take.write_bytes(b"x")
    r, work, calls, _ = _cli_prep(monkeypatch, tmp_path, ["--audio", str(take), "--offset", "2"])
    assert r.exit_code == 0, r.output
    assert calls["prep_kw"] == {"audio": str(take), "offset": 2.0, "keep_voice": False}
    assert json.loads((work / "probe.json").read_text(encoding="utf-8"))["audio"]["lufs"] == -14.0


def test_cut_apply_refuses_an_empty_plan(tmp_path):
    plan = tmp_path / "cuts.json"
    plan.write_text(json.dumps({"keep": [], "removed": [], "result_duration": 0}), encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        K.apply(tmp_path / "clip.mp4", None, plan, tmp_path / "cut")
    assert "no conserva ningún tramo" in str(e.value)                    # antes, concat=n=0 y un error de filtros


def test_cut_apply_stops_when_the_16k_audio_fails(monkeypatch, tmp_path):
    plan = tmp_path / "cuts.json"
    plan.write_text(json.dumps({"keep": [{"start": 0.0, "end": 1.0}], "removed": [], "result_duration": 1.0}), encoding="utf-8")
    _fake_run(monkeypatch, lambda cmd: "16000" in cmd, "")
    with pytest.raises(SystemExit) as e:
        K.apply(tmp_path / "clip.mp4", tmp_path / "voice.wav", plan, tmp_path / "cut")
    assert "cut apply: audio de 16 kHz" in str(e.value)


def test_cut_apply_accepts_a_hand_written_plan_without_result_duration(monkeypatch, tmp_path):
    # un tramo escrito a mano (showcase de F28-339): antes, «Error inesperado (KeyError): 'result_duration'»
    plan = tmp_path / "cuts.json"
    plan.write_text(json.dumps({"keep": [{"start": 28.4, "end": 66.48}], "removed": []}), encoding="utf-8")
    _fake_run(monkeypatch, lambda cmd: False, "")
    r = K.apply(tmp_path / "clip.mp4", None, plan, tmp_path / "cut")
    assert r["result_duration"] == 38.08 and r["segments"] == 1


def test_measure_stops_and_cleans_up_when_the_wav_fails(monkeypatch, tmp_path):
    tmp = tmp_path / "frame28_audio_x"
    monkeypatch.setattr(A.tempfile, "mkdtemp", lambda prefix="": (tmp.mkdir(), str(tmp))[1])
    _fake_run(monkeypatch, lambda cmd: "s16" in cmd, "I: -20.0 LUFS\nLRA: 5.0 LU\nPeak: -1.0 dBFS", A)
    with pytest.raises(SystemExit) as e:
        A.measure(tmp_path / "voz.wav")
    assert "audio: pasar voz.wav a WAV mono" in str(e.value)            # antes, un wave.Error sin contexto
    assert not tmp.exists()


def test_clean_removes_its_temp_folder_when_it_fails(monkeypatch, tmp_path):
    tmp = tmp_path / "frame28_clean_x"
    monkeypatch.setattr(A.tempfile, "mkdtemp", lambda prefix="": (tmp.mkdir(), str(tmp))[1])
    monkeypatch.setattr(A, "measure", lambda p: {"integrated_lufs": -30.0, "snr_db": 20.0})
    _fake_run(monkeypatch, lambda cmd: "linear=true" in " ".join(cmd), LOUDNORM, A)
    with pytest.raises(SystemExit) as e:
        A.clean(tmp_path / "voz.wav", tmp_path / "limpia.wav", "afftdn")
    assert "audio: limpiar y normalizar voz.wav" in str(e.value)
    assert not tmp.exists()
