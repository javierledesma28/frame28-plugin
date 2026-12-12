"""transcribe: vocabulario del vídeo (brief, Memoria, guion, --term) como hotwords y grafía fijada en la salida (F28-481).
Sin faster-whisper: `_run_whisper` simulado devuelve lo que escribió el modelo y se mira qué recibió y qué se escribe."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from frame28 import transcribe as T
from frame28.cli import main
from conftest import words_from

# así sirve el MCP el brief de la Memoria y el de la campaña (frame28-app: memoria.brief y campana.brief)
BRIEF_MEMORIA = """# Memoria de marca · Velas Lumbre · v3
Velas de soja · https://lumbre.example
Colores: acento `#c2410c`, tinta `#1c1917`, papel `#fafaf9` · tipografía Inter

## Catálogo
- **Vela Bosque** (`bosque`) — 24 € · https://lumbre.example/bosque
  - soja; 40 h
- **Kit Iniciación** (`kit`)

## Glosario (términos fijos por idioma)
- es: Brand Memory → Memoria de marca; wax melt → wax melt
- en: Memoria de marca → Brand Memory
"""
BRIEF_CAMPANA = """# Campaña · Navidad · Velas Lumbre · toma 2
Estado: activa

## Producto protagonista
- **Vela Bosque** (`bosque`) — 24 €
"""
# el del caso del informe (escrito a mano): una lista sin idioma, igual en todos
BRIEF_NEMESIIS = """# Brief · NemesIIS paso a paso

## Glosario (igual en todos los idiomas)
- NemesIIS, IIS, ASP.NET, .NET Framework, ASP.NET Core, machineKey, CISA, WAF, ransomware, Windows Server 2012.
"""
GUION = """Lo tenía anotado como un diez de diez.
NemesIIS es una falla de ASP.NET sobre .NET Framework. Lo reportaron el 2 de diciembre y Microsoft lo parchó.
Al día siguiente, CISA lo marcó como explotado. La IA acelera al que ya sabe.
Paso tres: rotá la machineKey de cada aplicación.
Paso seis: si tenés Windows Server 2012, no hay parche."""


def test_brief_terms_from_the_memoria_and_the_campaign():
    assert T.brief_terms(BRIEF_MEMORIA, "es") == ["Velas Lumbre", "Vela Bosque", "Kit Iniciación", "Memoria de marca", "wax melt"]
    assert T.brief_terms(BRIEF_MEMORIA, "en")[-1] == "Brand Memory"              # cada idioma, sus formas
    assert "Memoria de marca" not in T.brief_terms(BRIEF_MEMORIA, "en")
    assert T.brief_terms(BRIEF_MEMORIA, "es-AR")[-2:] == ["Memoria de marca", "wax melt"]
    assert T.brief_terms(BRIEF_CAMPANA, "es") == ["Velas Lumbre", "Vela Bosque"]


def test_brief_terms_from_a_list_without_language():
    assert T.brief_terms(BRIEF_NEMESIIS, "es") == ["NemesIIS", "IIS", "ASP.NET", ".NET Framework", "ASP.NET Core", "machineKey",
                                                   "CISA", "WAF", "ransomware", "Windows Server 2012"]
    assert T.brief_terms(BRIEF_NEMESIIS, "fr")[0] == "NemesIIS"


def test_memoria_terms():
    m = {"brand": {"name": "Velas Lumbre"}, "catalog": [{"id": "bosque", "name": "Vela Bosque"}, {"id": "x"}],
         "glossary": {"es": {"Brand Memory": "Memoria de marca"}, "en": {"Memoria de marca": "Brand Memory"}}}
    assert T.memoria_terms(m, "es") == ["Velas Lumbre", "Vela Bosque", "Memoria de marca"]
    assert T.memoria_terms({}, "es") == []


def test_script_terms_takes_acronyms_brands_and_proper_names_but_not_sentence_starts():
    terms = T.script_terms(GUION)
    for t in ("NemesIIS", "ASP.NET", ".NET", "Microsoft", "CISA", "IA", "machineKey", "Windows Server 2012"):
        assert t in terms, t
    assert not {"Lo", "Al", "La", "Paso", "Framework.", "2"} & set(terms)


def test_vocabulary_keeps_the_first_spelling_and_hotwords_are_capped():
    v = T.vocabulary(["machineKey", "IIS"], ["MachineKey", "iis", "CISA", "..."])
    assert v == ["machineKey", "IIS", "CISA"]
    hot = T.hotwords([f"Termino{i:02d}" for i in range(60)])
    assert len(hot) <= T.HOTWORDS_MAX and hot.startswith("Termino00, Termino01") and not hot.endswith(",")


def _fake_whisper(monkeypatch, said: str):
    seen = {}

    def run(audio, model, device, compute, kw):
        seen.update(kw)
        return words_from(said), [], SimpleNamespace(language="es")

    monkeypatch.setattr(T, "_run_whisper", run)
    monkeypatch.setattr(T, "pick_device", lambda d, c: ("cpu", "int8", "prueba"))
    return seen


def test_transcribe_sends_hotwords_and_writes_the_glossary_spelling(tmp_path, monkeypatch):
    seen = _fake_whisper(monkeypatch, "Nemesis es una falla de ASP .NET. Es un 9 ,8 y se llevan la machine key.")
    r = T.transcribe(tmp_path / "a.wav", tmp_path / "work", script=GUION,
                     terms=T.brief_terms(BRIEF_NEMESIIS, "es"), sources=["brief.md"])
    # el glosario va primero y el guion entero ya no va como initial_prompt (se comía y duplicaba frases)
    assert seen["hotwords"].startswith("NemesIIS, IIS, ASP.NET, .NET Framework") and "Microsoft" in seen["hotwords"]
    assert "initial_prompt" not in seen
    text = "NemesIIS es una falla de ASP.NET. Es un 9,8 y se llevan la machineKey."
    assert r["text"] == text
    work = tmp_path / "work"
    assert " ".join(w["text"] for w in json.loads((work / "words.json").read_text(encoding="utf-8"))) == text
    assert " ".join(c["text"] for c in json.loads((work / "captions.json").read_text(encoding="utf-8"))) == text
    assert "machineKey." in (work / "words.srt").read_text(encoding="utf-8")
    assert (work / "transcript.txt").read_text(encoding="utf-8") == text
    g = json.loads((work / "glossary.json").read_text(encoding="utf-8"))
    assert g["sources"] == ["brief.md", "guion"] and g["hotwords"] == seen["hotwords"]
    assert [c["to"] for c in g["changes"]] == ["NemesIIS", "ASP.NET.", "9,8", "machineKey."]      # en orden de tiempo
    assert r["fixed"][0].startswith("Nemesis → NemesIIS") and r["vocabulary"]["sources"] == ["brief.md", "guion"]


def test_transcribe_without_vocabulary_behaves_as_before(tmp_path, monkeypatch):
    seen = _fake_whisper(monkeypatch, "hola mundo.")
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "glossary.json").write_text("{}", encoding="utf-8")       # de una pasada anterior con vocabulario
    r = T.transcribe(tmp_path / "a.wav", tmp_path / "w")
    assert "hotwords" not in seen and "initial_prompt" not in seen
    assert "vocabulary" not in r and "fixed" not in r and not (tmp_path / "w" / "glossary.json").exists()


def _cli(*args):
    return CliRunner().invoke(main, ["transcribe", *[str(a) for a in args], "--json"], catch_exceptions=False)


def test_cli_finds_the_brief_of_the_montage_and_takes_terms(tmp_path, monkeypatch):
    seen = _fake_whisper(monkeypatch, "rotá la machine key de cisa en el WAF.")
    work = tmp_path / "work"
    work.mkdir()
    (work / "audio16k.wav").write_bytes(b"RIFF")
    (work / "brief.md").write_text(BRIEF_NEMESIIS, encoding="utf-8")
    r = _cli(work / "audio16k.wav", "-o", work, "--term", "Think28")
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["text"] == "rotá la machineKey de CISA en el WAF."
    assert seen["hotwords"].startswith("Think28, NemesIIS") and out["vocabulary"]["sources"][0] == "--term"
    assert out["vocabulary"]["sources"][1].endswith("brief.md")
    r = _cli(work / "audio16k.wav", "-o", tmp_path / "otra", "--no-brief")      # sin brief ni términos: como antes
    assert r.exit_code == 0 and json.loads(r.output)["text"] == "rotá la machine key de cisa en el WAF."


def test_cli_reads_the_memoria_json(tmp_path, monkeypatch):
    seen = _fake_whisper(monkeypatch, "la memoria de marca de velas lumbre.")
    (tmp_path / "a.wav").write_bytes(b"RIFF")
    mem = tmp_path / "memoria.json"
    mem.write_text(json.dumps({"brand": {"name": "Velas Lumbre"}, "glossary": {"es": {"Brand Memory": "Memoria de marca"}}}),
                   encoding="utf-8")
    r = _cli(tmp_path / "a.wav", "-o", tmp_path / "w", "--memoria", mem, "--no-brief")
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["text"] == "la Memoria de marca de Velas Lumbre."
    assert seen["hotwords"] == "Velas Lumbre, Memoria de marca"


@pytest.mark.parametrize("a,b,same", [("es", "es-AR", True), ("pt_BR", "pt", True), ("en", "es", False)])
def test_same_lang(a, b, same):
    assert T._same_lang(a, b) is same
