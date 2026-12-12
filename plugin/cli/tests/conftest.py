"""Fixtures compartidas: rutas del repo (casos reales de `poc/`) y datos sintéticos pequeños.

La suite cubre solo los módulos puros y rápidos (sin ffmpeg, sin modelos, sin render). Se ejecuta desde `plugin/cli`:

    uv run --group dev pytest

y, antes de integrar, también como la CI, sin ffmpeg en ningún sitio:

    FRAME28_SIN_FFMPEG=1 uv run --group dev pytest

`scripts/release-check.py` la lanza antes de etiquetar.
"""
from __future__ import annotations

import json
import os
import struct
import tempfile
import wave
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
REPO = CLI_DIR.parents[1]
POC = REPO / "poc"


def _storyboards() -> list[Path]:
    # partes relativas a poc/: en GitHub Actions el checkout vive en /home/runner/work/<repo>/, y "work" en la ruta
    # absoluta vaciaba la lista (la CI encontraba 0 storyboards)
    return sorted(p for p in POC.glob("*/storyboard*.json") if not {"work", "out"} & set(p.relative_to(POC).parts))


STORYBOARDS = _storyboards()

_HERRAMIENTAS = ("ffmpeg", "ffmpeg.exe", "ffprobe", "ffprobe.exe")


def sin_ffmpeg(environ: dict) -> dict:
    """El entorno de la CI, donde no hay ffmpeg: sin FRAME28_FFMPEG ni FRAME28_FFPROBE, sin las carpetas del PATH que lo
    traen y sin paquetes de WinGet. `FRAME28_FFMPEG=/no/existe` no basta: con la variable puesta, `env.ffmpeg()` devuelve
    esa ruta sin buscar, y una prueba que solo arma la orden pasaba en este PC y fallaba en la CI (F28-304 y F28-340)."""
    out = {k: v for k, v in environ.items() if k not in ("FRAME28_FFMPEG", "FRAME28_FFPROBE")}
    out["PATH"] = os.pathsep.join(d for d in environ.get("PATH", "").split(os.pathsep)
                                  if d and not any((Path(d) / n).exists() for n in _HERRAMIENTAS))
    out["LOCALAPPDATA"] = str(Path(tempfile.gettempdir()) / "frame28-sin-ffmpeg")    # no existe: sin WinGet
    return out


def pytest_configure(config):
    if not os.environ.get("FRAME28_SIN_FFMPEG"):
        return
    nuevo = sin_ffmpeg(dict(os.environ))
    for k in ("FRAME28_FFMPEG", "FRAME28_FFPROBE"):
        os.environ.pop(k, None)
    os.environ.update(nuevo)
    from frame28 import env
    if env.find_tool("ffmpeg", "FRAME28_FFMPEG") or env.find_tool("ffprobe", "FRAME28_FFPROBE"):
        raise pytest.UsageError("FRAME28_SIN_FFMPEG=1 pero ffmpeg sigue a la vista: revisa conftest.sin_ffmpeg")


@pytest.fixture(autouse=True)
def _encoder_cpu(monkeypatch):
    """Ninguna prueba sondea NVENC con el ffmpeg real (F28-304): `env.encoder_args()` lo probaba aunque la prueba hubiera
    sustituido ffmpeg y run, y en la CI, sin ffmpeg, la de reframe fallaba desde el 2026-10-04 (en este PC pasaba porque
    hay ffmpeg, y además escribía ~/.cache/frame28/nvenc.json). Las pruebas del modo de codificación lo cambian con
    monkeypatch."""
    from frame28 import env
    monkeypatch.setenv(env.ENCODER_ENV, "cpu")


def _real_band_scan():
    from frame28 import graphics
    return graphics.band_scan


REAL_BAND_SCAN = _real_band_scan()   # antes de que el fixture de abajo lo sustituya


def _band_scan_off(*a, **k):
    raise SystemExit("pruebas: sin OCR de la franja de subtítulos")


@pytest.fixture(autouse=True)
def _sin_ocr_de_franja(monkeypatch):
    """Ningún `build` de las pruebas lee con el OCR el vídeo de origen (F28-485): en la carpeta principal los storyboards de
    poc/ tienen su vídeo al lado y cada build costaría segundos y dejaría una caché en poc/*/.frame28/text/. Con
    SystemExit, `caption_text_check` queda `skipped` sin escribir caché (como sin ffmpeg). Las pruebas de la franja
    ponen su propio `band_scan` (o el real, guardado en `REAL_BAND_SCAN`)."""
    from frame28 import graphics
    monkeypatch.setattr(graphics, "band_scan", _band_scan_off)


@pytest.fixture(scope="session")
def repo() -> Path:
    return REPO


@pytest.fixture(scope="session")
def javier_words() -> Path:
    """words.json real (10 s, en segundos) del clip de regresión."""
    p = POC / "clip-javier" / "words.json"
    assert p.exists(), p
    return p


@pytest.fixture(scope="session")
def javier_storyboard() -> dict:
    return json.loads((POC / "clip-javier" / "storyboard-gsap.json").read_text(encoding="utf-8"))


# poc/clip-tutorial es un caso inventado (marca, producto, precios y transcripción): el público no lleva datos de clientes
@pytest.fixture(scope="session")
def tutorial_short() -> dict:
    return json.loads((POC / "clip-tutorial" / "storyboard-short-s5.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def tutorial_strings() -> dict:
    return json.loads((POC / "clip-tutorial" / "strings-short-s5.es.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def tutorial_clips() -> dict:
    return json.loads((POC / "clip-tutorial" / "clips.json").read_text(encoding="utf-8"))


def words_from(spec: str, start: float = 0.0, dur: float = 0.3, gap: float = 0.05) -> list[dict]:
    """'hola mundo|2.0 otra' → palabras consecutivas; un token 'texto|t' fija el inicio de esa palabra en t."""
    out, t = [], start
    for tok in spec.split():
        text, _, at = tok.partition("|")
        if at:
            t = float(at)
        out.append({"text": text, "start": round(t, 3), "end": round(t + dur, 3)})
        t = round(t + dur + gap, 3)
    return out


def write_json(path: Path, data) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def write_wav(path: Path, segments: list[tuple[float, float, bool]], rate: int = 16000) -> Path:
    """WAV mono 16 bit: lista de (inicio, fin, con_voz). La voz es una onda de amplitud alta; el silencio, ceros."""
    total = max(e for _, e, _ in segments)
    n = int(total * rate)
    samples = [0] * n
    for s, e, voiced in segments:
        if not voiced:
            continue
        for i in range(int(s * rate), min(n, int(e * rate))):
            samples[i] = 12000 if (i // 40) % 2 == 0 else -12000  # onda cuadrada de 200 Hz
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(struct.pack(f"<{n}h", *samples))
    return path
