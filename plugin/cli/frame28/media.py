"""probe, prep, sheet: operaciones ffmpeg sobre el clip de entrada."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from .env import encoder_args, ffmpeg, ffprobe, run, run_ok


def probe(video: str | Path, loudness: bool = True) -> dict:
    """Duración, vídeo (códec, tamaño, fps, pix_fmt) y audio. Con `loudness`, además el volumen medio y máximo
    (volumedetect solo sobre el audio: con el vídeo decodificado tardaba 8,8 s en un AV1 de 197 s y con -vn 0,6 s,
    F28-90). Quien solo quiere dimensiones o duración pasa loudness=False y se queda en ffprobe (0,4 s)."""
    r = run([ffprobe(), "-v", "error", "-show_entries",
            "format=duration,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt,sample_rate,channels",
            "-of", "json", str(video)])
    if r.returncode != 0:
        raise SystemExit(r.stderr)
    info = json.loads(r.stdout)
    out: dict = {"path": str(video), "duration": float(info["format"].get("duration", 0)),
                 "bit_rate": int(info["format"].get("bit_rate", 0) or 0), "video": None, "audio": None}
    for s in info.get("streams", []):
        if s["codec_type"] == "video" and out["video"] is None:
            num, den = s["r_frame_rate"].split("/")
            out["video"] = {"codec": s["codec_name"], "width": s["width"], "height": s["height"],
                            "fps": round(int(num) / int(den), 3), "pix_fmt": s.get("pix_fmt")}
        elif s["codec_type"] == "audio" and out["audio"] is None:
            out["audio"] = {"codec": s["codec_name"], "sample_rate": int(s["sample_rate"]), "channels": s["channels"]}
    if out["audio"] and loudness:
        v = run([ffmpeg(), "-vn", "-i", str(video), "-vn", "-af", "volumedetect", "-f", "null", "-"])
        m = re.search(r"mean_volume: ([-\d.]+) dB", v.stderr)
        x = re.search(r"max_volume: ([-\d.]+) dB", v.stderr)
        out["audio"]["mean_db"] = float(m.group(1)) if m else None
        out["audio"]["max_db"] = float(x.group(1)) if x else None
    return out


def scale_filter(info: dict, size: int | None) -> str:
    """`--width` es el lado largo: un apaisado queda a ese ancho y un vertical a esa altura (antes un vertical de
    1080×1920 con --width 1920 subía a 1920×3413). Sin dimensiones conocidas, se escala por ancho como antes."""
    if not size:
        return ""
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    return f",scale=-2:{size}" if h > w > 0 else f",scale={size}:-2"


# Decodificar en la GPU (NVDEC) solo compensa con estos códecs. Medido el 2026-10-03 en una RTX 4060 + 16 núcleos, prep
# completo (fps=30 + NVENC): H.264 de 83 s 14,8 → 11,0 s con la CPU libre y 28,6 → 18,8 s con la CPU ocupada; AV1 de 160 s
# 21,5 → 20,5 s libre y 27,1 → 66,4 s ocupada (dav1d en CPU gana). Solo con el camino entero en GPU (sin bajar fotogramas a
# la memoria: -hwaccel_output_format cuda); bajándolos, H.264 no ganaba y AV1 pasaba de 21,5 a 37 s.
NVDEC_CODECS = ("h264", "hevc")


def scaled_size(info: dict, size: int | None) -> tuple[int, int] | None:
    """Ancho y alto pares tras escalar el lado largo a `size` (lo mismo que scale_filter, en números para scale_cuda)."""
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    if not size or not w or not h:
        return None
    if h > w:
        nw, nh = w * size / h, size
    else:
        nw, nh = size, h * size / w
    return int(round(nw / 2)) * 2, int(round(nh / 2)) * 2


def gpu_decode_args(info: dict, fps: int, size: int | None) -> tuple[list[str], str] | None:
    """(argumentos antes de -i, filtro de vídeo) para decodificar, cambiar fps, escalar y pasar a NVENC sin salir de la
    GPU; None si no toca (otro códec, sin NVENC o sin NVDEC) y se hace como siempre."""
    from .env import nvdec_ready, use_gpu_encoder
    v = info.get("video") or {}
    if v.get("codec") not in NVDEC_CODECS or not use_gpu_encoder() or not nvdec_ready():
        return None
    sz = scaled_size(v, size)
    scale = f"scale_cuda=w={sz[0]}:h={sz[1]}:format=yuv420p" if sz else "scale_cuda=format=yuv420p"
    return ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"], f"fps={fps},{scale}"


# Diferencia entre la duración de la imagen y la de la voz que se da por buena (F28-480): unos fotogramas de más o de
# menos al exportar una animación no son un desfase.
SYNC_TOLERANCE = 0.5
# El final que se corta de una toma tiene sonido (voz, un golpe, música) si su pico pasa de la media de la voz que sí entra
# menos este margen (F28-480). Era un umbral fijo de -35 dB y una toma grabada bajo se cortaba sin aviso: voz con picos de
# -38 dB y media de -41. En las dos tomas reales del caso que lo trajo, la voz que entra tiene una media de -25 y -26 dB y la
# cola en silencio de sala, picos de -46 y -47: el umbral queda en -31/-32, con 14 dB de margen.
TAIL_MARGIN_DB = 6.0
# Por debajo de esto nunca es sonido, por baja que sea la voz (silencio digital, ruido de sala de una toma casi muda).
TAIL_FLOOR_DB = -60.0
# Si la voz no se pudo medir, el umbral fijo de antes.
TAIL_SOUND_DB = -35.0


def duration(path: str | Path) -> float:
    """Solo la duración, con ffprobe y sin decodificar nada (0 si no se puede leer)."""
    r = run([ffprobe(), "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)])
    try:
        return float((r.stdout or "").strip() or 0)
    except ValueError:
        return 0.0


def decoded_duration(path: str | Path) -> float:
    """Duración decodificando el audio (menos de un segundo para una toma de minutos): las tomas .webm de MediaRecorder
    (el apuntador, cualquier grabación del navegador) no la guardan en la cabecera y ffprobe no la da."""
    r = run([ffmpeg(), "-i", str(path), "-vn", "-f", "null", "-"])
    t = re.findall(r"time=(\d+):(\d+):([\d.]+)", r.stderr or "")
    if not t:
        return 0.0
    h, m, s = t[-1]
    return int(h) * 3600 + int(m) * 60 + float(s)


def offset_filter(offset: float, pad: bool = True) -> str:
    """Filtro que pone una toma grabada aparte en el tiempo del vídeo: con `offset` > 0 descarta sus primeros segundos
    (la cuenta regresiva del apuntador); con `offset` < 0 la voz entra ese tiempo después que la imagen. Con `pad`, `apad`
    rellena con silencio y quien llama corta con `-t` a la duración del vídeo (sin `-t`, apad no termina nunca)."""
    if offset > 0:
        f = f"atrim=start={offset:.3f},asetpts=PTS-STARTPTS"
    elif offset < 0:
        f = f"adelay=delays={round(-offset * 1000)}:all=1"
    else:
        f = ""
    return ",".join(x for x in (f, "apad" if pad else "") if x) or "anull"


def volume_db(audio: str | Path, start: float = 0.0, end: float | None = None) -> tuple[float | None, float | None]:
    """(media, pico) en dB de la toma entre `start` y `end` (en segundos desde su principio; sin `end`, hasta el final).

    El tramo se corta con `atrim` sobre lo decodificado y no con `-ss` (F28-480): en un .webm de MediaRecorder (el
    apuntador, cualquier grabación del navegador), sin índice, `-ss` no cae donde se pide y la medida arrastraba voz de antes
    del corte (pico de -25 dB en una cola de ruido de -56). `atrim` cuenta desde el principio de la toma aunque sus marcas
    de tiempo no empiecen en 0 (ffmpeg las desplaza sin `-copyts`), igual que el `atrim` que saca la voz."""
    trim = f"atrim=start={max(start, 0):.3f}" + (f":end={end:.3f}" if end is not None else "")
    r = run([ffmpeg(), "-i", str(audio), "-vn", "-af", f"{trim},volumedetect", "-f", "null", "-"])
    err = r.stderr or ""
    mean, peak = re.search(r"mean_volume: ([-\d.]+) dB", err), re.search(r"max_volume: ([-\d.]+) dB", err)
    return (float(mean.group(1)) if mean else None), (float(peak.group(1)) if peak else None)


def tail_threshold_db(voice_mean: float | None) -> float:
    """Pico a partir del cual el final cortado de una toma tiene sonido: relativo a la voz que entra, no fijo."""
    if voice_mean is None:
        return TAIL_SOUND_DB
    return max(voice_mean - TAIL_MARGIN_DB, TAIL_FLOOR_DB)


def _separate_voice(audio: str | Path, out: Path, video_dur: float, offset: float, video_has_audio: bool) -> tuple[dict, list[str]]:
    """voice.wav y audio16k.wav desde una toma grabada aparte, en el tiempo del vídeo y con su misma duración."""
    name = Path(audio).name
    ainfo = probe(audio, loudness=False)  # el volumen de la toma entera no sirve: se mide la voz que entra y la cola
    if not ainfo.get("audio"):
        raise SystemExit(f"prep: {name} no tiene pista de audio; --audio es la toma con la voz")
    adur = float(ainfo.get("duration") or 0) or decoded_duration(audio)
    if offset > 0 and adur and offset >= adur:
        raise SystemExit(f"prep: --offset {offset:g} s deja vacía la toma de {name}, que dura {adur:.1f} s")
    voice, a16 = out / "voice.wav", out / "audio16k.wav"
    cmd = [ffmpeg(), "-v", "error", "-y", "-i", str(audio), "-vn", "-af", offset_filter(offset, pad=video_dur > 0)]
    if video_dur > 0:
        cmd += ["-t", f"{video_dur:.3f}"]
    run_ok([*cmd, "-ac", "2", "-ar", "48000", str(voice)], f"prep: extraer la voz de {name}")
    run_ok([ffmpeg(), "-v", "error", "-y", "-i", str(voice), "-ac", "1", "-ar", "16000", str(a16)],
           f"prep: audio de 16 kHz de {name}")
    source = {"path": str(audio), "offset": offset, "duration": adur}
    warnings = [f"el vídeo trae audio propio y no se usa: la voz sale de {name}"] if video_has_audio else []
    usable = adur - offset  # segundos de toma que caen desde el principio del vídeo en adelante
    if video_dur and adur and usable > video_dur + SYNC_TOLERANCE:
        source["trimmed_end_s"] = round(usable - video_dur, 2)
        cut_at = video_dur + offset  # segundo de la toma en que termina el vídeo
        voice_mean, _ = volume_db(audio, offset, cut_at)
        _, peak = volume_db(audio, cut_at)
        source.update({"voice_mean_db": voice_mean, "tail_peak_db": peak})
        if peak is not None and peak > tail_threshold_db(voice_mean):
            level = f", con la voz en una media de {voice_mean:.0f} dB" if voice_mean is not None else ""
            warnings.append(f"la toma sigue {usable - video_dur:.1f} s después del final del vídeo y ahí hay sonido "
                            f"(pico {peak:.0f} dB{level}): se cortó. Si es voz, alarga el vídeo o revisa --offset.")
    elif video_dur and adur and usable < video_dur - SYNC_TOLERANCE:
        source["silent_end_s"] = round(video_dur - usable, 2)  # la voz termina antes: el final queda en silencio
    return {"voice": str(voice), "audio16k": str(a16), "audio_source": source}, warnings


def prep(video: str | Path, out_dir: str | Path, fps: int = 30, width: int | None = None,
         audio: str | Path | None = None, offset: float = 0.0, keep_voice: bool = False) -> dict:
    """Copia de trabajo: vídeo a `fps` sin audio, voz tal cual (48k estéreo) y mono 16k para ASR. La limpieza y la
    sonoridad las pone `audio.clean` (dos pasadas, al `--lufs` pedido): aquí antes se normalizaba a -16 LUFS en una
    pasada e `--denoise none` ignoraba `--lufs` (F28-93).

    Vídeo mudo + voz grabada aparte (F28-480: una animación de HyperFrames, After Effects o Canva y la toma del
    apuntador): con `audio` la voz sale de esa toma; `offset` descarta sus primeros segundos (o, negativo, retrasa la voz)
    y la toma se rellena con silencio o se corta a la duración del vídeo. Con `keep_voice` solo se rehace clip.mp4: la voz
    ya preparada en `out_dir` no se toca, para cambiar la imagen sin repetir la limpieza ni la transcripción."""
    out = Path(out_dir)
    if keep_voice and (audio or offset):
        raise SystemExit("prep: --keep-voice deja la voz como está; no se combina con --audio ni con --offset")
    if offset and not audio:
        raise SystemExit("prep: --offset es el desfase de la toma de --audio; sin --audio no hay nada que desplazar")
    previous: dict = {}
    if keep_voice:
        if not (out / "voice.wav").is_file():
            raise SystemExit(f"prep --keep-voice: no hay voice.wav en {out}. La primera vez, prep sin --keep-voice "
                             "(con --audio si la voz se grabó aparte).")
        try:
            previous = json.loads((out / "probe.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}
    out.mkdir(parents=True, exist_ok=True)
    info = probe(video)
    vf = f"fps={fps}" + scale_filter(info.get("video") or {}, width)
    clip = out / "clip.mp4"
    gop = ["-g", str(fps), "-keyint_min", str(fps)]  # un fotograma clave por segundo: HyperFrames avisa de saltos si van espaciados
    decoder, r = "cpu", None
    gpu = gpu_decode_args(info, fps, width)
    if gpu:
        pre, gvf = gpu
        r = run([ffmpeg(), "-v", "error", "-y", *pre, "-i", str(video), "-vf", gvf, "-an", *encoder_args(16), *gop, str(clip)])
        decoder = "nvdec" if r.returncode == 0 else "cpu (nvdec falló)"
    if r is None or r.returncode != 0:  # el camino de siempre (y la caída si la GPU no pudo con este vídeo)
        r = run([ffmpeg(), "-v", "error", "-y", "-i", str(video), "-vf", vf, "-an", *encoder_args(16), *gop, "-pix_fmt", "yuv420p", str(clip)])
    if r.returncode != 0:
        raise SystemExit(r.stderr)
    result = {"clip": str(clip), "probe": info, "fps": fps, "decoder": decoder}
    warnings: list[str] = []
    video_dur = float(info.get("duration") or 0)
    if keep_voice:
        voice = out / "voice.wav"
        result.update({k: previous[k] for k in ("voice", "audio16k", "audio", "audio_source") if k in previous})
        result.setdefault("voice", str(voice))
        if (out / "audio16k.wav").is_file():
            result.setdefault("audio16k", str(out / "audio16k.wav"))
        result["voice_kept"] = True
        vdur = duration(voice)
        if vdur and video_dur and abs(vdur - video_dur) > SYNC_TOLERANCE:
            warnings.append(f"la voz dura {vdur:.1f} s y el vídeo nuevo {video_dur:.1f} s: revisa que la animación "
                            "siga el mismo guion antes de montar")
    elif audio:
        extra, warnings = _separate_voice(audio, out, video_dur, offset, bool(info.get("audio")))
        result.update(extra)
    elif not info["audio"]:
        warnings.append("el vídeo no tiene audio: si la voz se grabó aparte, `frame28 prep <vídeo> --audio <toma> "
                        "--offset <s>`; sin voz no hay transcripción ni subtítulos")
    if warnings:
        result["warnings"] = warnings
    if info["audio"] and not keep_voice and not audio:
        voice = out / "voice.wav"; a16 = out / "audio16k.wav"
        run_ok([ffmpeg(), "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "2", "-ar", "48000", str(voice)],
               f"prep: extraer la voz de {Path(video).name}")
        run_ok([ffmpeg(), "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(a16)],
               f"prep: extraer el audio de 16 kHz de {Path(video).name}")
        result.update({"voice": str(voice), "audio16k": str(a16)})
    (out / "probe.json").write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    return result


def sheet_plan(duration: float, max_frames: int = 48) -> tuple[float, int, int]:
    """(every, cols, rows) para que la hoja de contacto cubra el vídeo entero: un fotograma por segundo en clips de
    hasta 20 s (4×5) y, en los largos, entre 20 y `max_frames` repartidos por toda la duración (uno cada ~3 s).
    Con el paso fijo de 1 s, la hoja de un vídeo de 160 s enseñaba solo los primeros 20."""
    if duration <= 20.0:
        return 1.0, 4, 5
    cols = 6
    rows = math.ceil(min(max_frames, max(20, math.ceil(duration / 3.0))) / cols)
    return round(duration / (cols * rows), 3), cols, rows


def sheet_vf(every: float, cols: int, rows: int, width: int = 480, marks: list[dict] | None = None, src_width: int = 1920) -> str:
    """Filtro de la hoja de contacto. `marks`: cajas que se dibujan sobre cada fotograma antes de reducirlo, en píxeles del
    vídeo: {bbox, color} y, si solo valen en un tramo, {start, end} (la franja de los subtítulos y lo que tapan, F28-485)."""
    thick = max(4, round(2 * src_width / width))
    boxes = []
    for m in marks or []:
        x0, y0, x1, y1 = (int(v) for v in m["bbox"])
        when = f":enable='between(t,{float(m['start']):.2f},{float(m['end']):.2f})'" if "start" in m and "end" in m else ""
        boxes.append(f"drawbox=x={x0}:y={y0}:w={max(1, x1 - x0)}:h={max(1, y1 - y0)}:color={m.get('color', 'yellow@0.8')}:t={thick}{when}")
    return ",".join([*boxes, f"fps=1/{every}", f"scale={width}:-1", f"tile={cols}x{rows}"])


def sheet(video: str | Path, out_png: str | Path, every: float = 1.0, cols: int = 4, rows: int = 5, width: int = 480,
          marks: list[dict] | None = None) -> Path:
    """Hoja de contacto: un fotograma cada `every` segundos, en rejilla cols×rows; con `marks`, cajas dibujadas encima."""
    src_width = 1920
    if marks:
        import cv2
        cap = cv2.VideoCapture(str(video)); src_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1920; cap.release()
    r = run([ffmpeg(), "-v", "error", "-y", "-i", str(video), "-vf", sheet_vf(every, cols, rows, width, marks, src_width),
             "-frames:v", "1", str(out_png)])
    if r.returncode != 0:
        raise SystemExit(r.stderr)
    return Path(out_png)


def frame_at(video: str | Path, t: float, out_png: str | Path, width: int | None = None) -> Path:
    vf = ["-vf", f"scale={width}:-1"] if width else []
    r = run([ffmpeg(), "-v", "error", "-y", "-ss", str(t), "-i", str(video), "-frames:v", "1", *vf, str(out_png)])
    if r.returncode != 0:
        raise SystemExit(r.stderr)
    return Path(out_png)


def cut(video: str | Path, start: float, end: float, out_mp4: str | Path) -> Path:
    r = run([ffmpeg(), "-v", "error", "-y", "-ss", str(start), "-t", str(end - start), "-i", str(video), "-an",
             *encoder_args(16), "-pix_fmt", "yuv420p", str(out_mp4)])
    if r.returncode != 0:
        raise SystemExit(r.stderr)
    return Path(out_mp4)

