"""Transcripción con tiempos por palabra (faster-whisper) y exportación en los tres formatos que usamos.

El vocabulario del vídeo (glosario del brief.md, marca y productos, Memoria en JSON, términos sueltos y los nombres propios
y siglas del guion) va a Whisper como hotwords y, al terminar, fija la grafía de cada término en las palabras
(`captions.apply_glossary`) antes de escribir nada (F28-481)."""
from __future__ import annotations

import json
import re
from pathlib import Path

HOTWORDS_MAX = 300      # caracteres (~100 tokens): van en el prompt de cada ventana, junto al texto anterior (≤ 223 tokens)
_LANG = re.compile(r"[a-z]{2,3}(?:[-_][A-Za-z]{2,4})?")
_SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")


def _ts(sec: float) -> str:
    h = int(sec // 3600); m = int(sec % 3600 // 60); s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def _same_lang(a: str, b: str) -> bool:
    return re.split(r"[-_]", a.strip().lower())[0] == re.split(r"[-_]", b.strip().lower())[0]


def brief_terms(text: str, lang: str) -> list[str]:
    """Términos del brief.md del montaje (Memoria + campaña, como lo guarda el método): el nombre de la marca, los productos
    del catálogo y el glosario. Del glosario, las formas del idioma del audio («es: Brand Memory → Memoria de marca»
    da «Memoria de marca») y las listas sin idioma («NemesIIS, IIS, ASP.NET», iguales en todos)."""
    from .brandcheck import norm
    terms: list[str] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# "):
            parts = [p.strip() for p in line[2:].split("·")]
            head = norm(parts[0])
            if head.startswith("memoria de marca") and len(parts) > 1:
                terms.append(parts[1])
            elif head.startswith("campana") and len(parts) > 2:
                terms.append(parts[2])
            continue
        if line.startswith("## "):
            section = norm(line[3:])
            continue
        if not line.startswith("- "):
            continue
        item = line[2:].strip()
        if section.startswith(("catalogo", "producto protagonista")):
            m = re.match(r"\*\*(.+?)\*\*", item)
            if m:
                terms.append(m.group(1))
        elif section.startswith("glosario"):
            head, sep, rest = item.partition(":")
            if sep and _LANG.fullmatch(head.strip()):
                if not _same_lang(head, lang):
                    continue
                item = rest
            pieces = item.split(";") if "→" in item else re.split(r"[;,]", item)
            for piece in pieces:
                piece = piece.split("→", 1)[1] if "→" in piece else piece
                piece = piece.strip().strip("«»\"'`*").rstrip(".").strip()
                if piece:
                    terms.append(piece)
    return terms


def memoria_terms(m: dict, lang: str) -> list[str]:
    """Lo mismo desde la Memoria en JSON (Context Pack v1): marca, catálogo y glosario del idioma."""
    terms = [str((m.get("brand") or {}).get("name") or "")]
    terms += [str(p.get("name") or "") for p in m.get("catalog") or [] if isinstance(p, dict)]
    for code, pairs in (m.get("glossary") or {}).items():
        if _same_lang(code, lang) and isinstance(pairs, dict):
            terms += [str(v) for v in pairs.values()]
    return [t.strip() for t in terms if t and t.strip()]


def script_terms(text: str) -> list[str]:
    """Del guion, lo que Whisper no adivina: siglas y palabras con mayúscula por dentro o con cifras (NemesIIS, IIS,
    machineKey, .NET, Frame28) y los nombres propios a mitad de frase, con el número que los sigue (Windows Server 2012).
    El guion entero ya no va como initial_prompt: con medium se comió 20 s de voz y con large-v3 duplicó frases."""
    from .captions import _split_punct, distinctive
    terms: list[str] = []
    for sent in _SENTENCE.split(text or ""):
        toks = [_split_punct(t) for t in sent.split()]
        j = 0
        while j < len(toks):
            lead, core, trail = toks[j]
            if distinctive(core) or (core.isupper() and len(core) >= 2 and core.isalpha()):
                terms.append(core)
                j += 1
                continue
            if j > 0 and core[:1].isupper() and not toks[j - 1][2].endswith(":"):
                run, k = [core], j
                while not toks[k][2] and k + 1 < len(toks):
                    nxt = toks[k + 1][1]
                    if not (nxt[:1].isupper() or nxt.isdigit()) or toks[k + 1][0] or distinctive(nxt):
                        break
                    run.append(nxt)
                    k += 1
                terms.append(" ".join(run))
                j = k + 1
                continue
            j += 1
    return terms


def vocabulary(*groups: list[str]) -> list[str]:
    """Une los términos en orden (el primero que aparece manda la grafía) sin repetir ninguno."""
    from .captions import term_key
    seen: set[str] = set()
    out: list[str] = []
    for g in groups:
        for t in g or []:
            t = t.strip()
            k = term_key(t)
            if k and k not in seen:
                seen.add(k)
                out.append(t)
    return out


def hotwords(terms: list[str], limit: int = HOTWORDS_MAX) -> str:
    """Los términos para Whisper, en orden de importancia, hasta `limit` caracteres."""
    out = ""
    for t in terms:
        nxt = f"{out}, {t}" if out else t
        if len(nxt) > limit:
            break
        out = nxt
    return out


def pick_device(device: str = "auto", compute: str = "auto", ready: tuple[bool, str] | None = None) -> tuple[str, str, str]:
    """(device, compute, motivo). `auto` usa la GPU si `env.cuda_ready()` dice que se puede (float16) y, si no, CPU
    (int8). Un `device` explícito se respeta; `compute` explícito también."""
    if device == "auto":
        if ready is None:
            from .env import cuda_ready
            ready = cuda_ready()
        device = "cuda" if ready[0] else "cpu"
        why = ready[1]
    else:
        why = "elegido a mano"
        if device == "cuda":
            from .env import enable_cuda_dlls
            enable_cuda_dlls()
    if compute == "auto":
        compute = "float16" if device == "cuda" else "int8"
    return device, compute, why


def _run_whisper(audio: str | Path, model: str, device: str, compute: str, kw: dict) -> tuple[list[dict], list[dict], object]:
    from faster_whisper import WhisperModel

    m = WhisperModel(model, device=device, compute_type=compute)
    segs, info = m.transcribe(str(audio), **kw)
    words, segments = [], []
    for s in segs:   # la transcripción ocurre al recorrer el generador: un fallo de GPU salta aquí
        segments.append({"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip()})
        for w in (s.words or []):
            words.append({"text": w.word.strip(), "start": round(w.start, 3), "end": round(w.end, 3),
                          "prob": round(w.probability, 3)})
    return words, segments, info


def transcribe(audio: str | Path, out_dir: str | Path, lang: str = "es", model: str = "medium",
               device: str = "auto", compute: str = "auto", script: str | None = None,
               terms: list[str] | None = None, sources: list[str] | None = None) -> dict:
    """Devuelve dict con words, phrases y rutas escritas. `terms` (vocabulario del brief, la Memoria o `--term`) y los
    términos del guion (`script`) van como hotwords, que faster-whisper repite en cada ventana, y después fijan la grafía
    de las palabras (`captions.apply_glossary`, más los decimales partidos); cada cambio queda en glossary.json. El
    alineado forzado con el guion queda para stable-ts/WhisperX.
    Con `device="auto"` usa la GPU NVIDIA si está lista; si la GPU falla a mitad, repite en CPU."""
    from .captions import apply_glossary, fix_decimals
    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    auto = device == "auto"
    dev, comp, why = pick_device(device, compute)
    vocab = vocabulary(terms or [], script_terms(script) if script else [])
    srcs = list(sources or []) + (["guion"] if script else [])
    hot = hotwords(vocab)
    kw = {"word_timestamps": True, "language": lang, "vad_filter": True}
    if hot:
        kw["hotwords"] = hot
    note = None
    try:
        words, segments, info = _run_whisper(audio, model, dev, comp, kw)
    except Exception as e:  # noqa: BLE001
        if not (auto and dev == "cuda"):
            raise
        note = f"la GPU falló ({type(e).__name__}: {str(e)[:120]}); transcrito en CPU"
        dev, comp = "cpu", "int8" if compute == "auto" else compute
        words, segments, info = _run_whisper(audio, model, dev, comp, kw)
    words, fixed = fix_decimals(words)
    words, changed = apply_glossary(words, vocab)
    fixed = sorted(fixed + changed, key=lambda c: c["start"])
    if vocab or fixed:
        (out / "glossary.json").write_text(json.dumps({"terms": vocab, "sources": srcs, "hotwords": hot, "changes": fixed},
                                                      indent=1, ensure_ascii=False), encoding="utf-8")
    else:
        (out / "glossary.json").unlink(missing_ok=True)      # el de una pasada anterior ya no describe esta salida
    # captions.json por frase completa (partida por comas y conjunciones si no cabe en dos líneas), no por los
    # segmentos de Whisper: cortan cada ~4,5 s a mitad de frase y rompen subtítulos, tramos de shorts y traducción
    from .captions import phrase_captions
    phrases = phrase_captions(words, lang=lang) if words else segments
    # 1) words.json (Frame28)
    (out / "words.json").write_text(json.dumps(words, indent=1, ensure_ascii=False), encoding="utf-8")
    # 2) captions.json: frases para subtítulos
    (out / "captions.json").write_text(json.dumps(phrases, indent=1, ensure_ascii=False), encoding="utf-8")
    # 3) words.srt: una palabra por cue, finales de línea LF (HyperFrames lo importa con --preserve-cues)
    with open(out / "words.srt", "w", encoding="utf-8", newline="\n") as f:
        for i, w in enumerate(words, 1):
            f.write(f"{i}\n{_ts(w['start'])} --> {_ts(w['end'])}\n{w['text']}\n\n")
    # 4) transcript.json en el formato de HyperFrames
    hf = [{"text": w["text"], "start": w["start"], "end": w["end"], "id": f"w{i}"} for i, w in enumerate(words)]
    (out / "transcript.json").write_text(json.dumps(hf, indent=1, ensure_ascii=False), encoding="utf-8")
    text = " ".join(w["text"] for w in words)
    (out / "transcript.txt").write_text(text, encoding="utf-8")
    r = {"language": info.language, "words": len(words), "phrases": len(phrases), "text": text, "dir": str(out),
         "device": dev, "compute": comp, "device_note": note or why}
    if vocab:
        r["vocabulary"] = {"terms": len(vocab), "sources": srcs, "hotwords": hot}
    if fixed:
        r["fixed"] = [f"{c['from']} → {c['to']} ({c['start']:.1f} s)" for c in fixed]
    return r
