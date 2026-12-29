"""Extracción prioritaria de subtítulos de YouTube (VTT) y traducción ligera solo-texto con Gemini."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.analyzer import EpisodeScript, Segment
from src.config import DEFAULT_GEMINI_MODEL, get_gemini_model_candidates, resolve_gemini_model
from src.media import get_ytdlp_js_runtime
from src.pot_provider import (
    classify_ytdlp_error,
    get_ytdlp_pot_args,
    log_ytdlp_diagnostic,
)
from src.gemini_quota import (
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    record_gemini_usage,
)

_VTT_TIME_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_SPANISH_PREFIXES = ("es-mx", "es-419", "es-us", "es-es", "es")


def _to_sec(h: str | None, m: str, s: str, ms: str) -> float:
    hours = int(h) if h else 0
    return round(hours * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0, 2)


def _clean_vtt_text(raw: str) -> str:
    txt = _TAG_RE.sub("", raw)
    txt = html.unescape(txt)
    txt = txt.replace("\u200b", "").replace("\ufeff", "")
    txt = _SPACE_RE.sub(" ", txt).strip()
    return txt


def parse_vtt_file(vtt_path: Path) -> list[tuple[float, float, str]]:
    """Parsea un archivo .vtt de YouTube limpiando etiquetas karaoke y líneas duplicadas."""
    text = vtt_path.read_text(encoding="utf-8", errors="replace")
    raw_cues: list[tuple[float, float, str]] = []

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _VTT_TIME_RE.search(lines[i])
        if not m:
            i += 1
            continue
        start_s = _to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        end_s = _to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1
        cue_lines: list[str] = []
        while i < len(lines) and lines[i].strip() != "":
            cleaned = _clean_vtt_text(lines[i])
            if cleaned and (not cue_lines or cleaned != cue_lines[-1]):
                cue_lines.append(cleaned)
            i += 1
        joined = _SPACE_RE.sub(" ", " ".join(cue_lines)).strip()
        if joined and end_s > start_s:
            raw_cues.append((start_s, end_s, joined))

    # Deduplicar subtítulos automáticos deslizantes de YouTube y fusionar fragmentos muy cortos
    cleaned_cues: list[tuple[float, float, str]] = []
    for start_s, end_s, txt in raw_cues:
        if not cleaned_cues:
            cleaned_cues.append((start_s, end_s, txt))
            continue
        prev_s, prev_e, prev_t = cleaned_cues[-1]
        if txt == prev_t:
            cleaned_cues[-1] = (prev_s, max(prev_e, end_s), prev_t)
            continue
        # En auto-subs de YouTube el siguiente cue suele empezar con el texto anterior
        if txt.startswith(prev_t) and (start_s - prev_e) <= 0.4:
            cleaned_cues[-1] = (prev_s, max(prev_e, end_s), txt)
            continue
        # Quitar prefijo solapado palabra por palabra
        if prev_t in txt and len(prev_t) >= 8 and (start_s - prev_e) <= 0.3:
            remainder = txt.split(prev_t, 1)[-1].strip()
            if not remainder:
                cleaned_cues[-1] = (prev_s, max(prev_e, end_s), prev_t)
                continue
            txt = remainder

        # Fusionar micro-fragmentos muy cercanos (<0.25s) si la frase previa no cerró oración
        if (
            (start_s - prev_e) <= 0.25
            and (end_s - prev_s) <= 5.5
            and not prev_t.endswith((".", "!", "?", "…"))
            and len(prev_t.split()) <= 10
        ):
            cleaned_cues[-1] = (prev_s, end_s, f"{prev_t} {txt}".strip())
        else:
            cleaned_cues.append((start_s, end_s, txt))

    return cleaned_cues


def _is_spanish_lang(lang_code: str) -> bool:
    low = lang_code.lower()
    return any(low == p or low.startswith(f"{p}-") for p in _SPANISH_PREFIXES)


def _detect_spanish_original_audio(info: dict[str, Any]) -> bool:
    """Detecta si el audio original/principal del video de YouTube ya está en español."""
    top_lang = str(info.get("language") or "").strip().lower()
    if top_lang and _is_spanish_lang(top_lang):
        return True

    formats = info.get("formats") or []
    audio_langs: list[tuple[str, bool]] = []
    for f in formats:
        if not isinstance(f, dict):
            continue
        acodec = str(f.get("acodec") or "none").lower()
        if acodec == "none":
            continue
        lang = str(f.get("language") or "").strip().lower()
        if not lang:
            continue
        note = str(f.get("format_note") or "").lower()
        is_orig = "original" in note or "default" in note
        is_dubbed = "dubbed" in note
        audio_langs.append((lang, is_orig and not is_dubbed))

    # Si hay una pista marcada como original y es español -> True
    for lang, is_orig in audio_langs:
        if is_orig and _is_spanish_lang(lang):
            return True
    # Si todas las pistas con idioma conocido son español -> True
    if audio_langs and all(_is_spanish_lang(lang) for lang, _ in audio_langs):
        return True
    return False


def fetch_youtube_subtitles(
    url: str,
    work_dir: Path,
) -> tuple[list[tuple[float, float, str]], str, str, float, bool] | None:
    """
    Descarga subtítulos de YouTube sin bajar el video (~2 s).
    Prioridad: 1) Español manual, 2) Otro idioma manual, 3) Español auto, 4) Otro idioma auto.
    Devuelve (cues, lang_code, title, duration_sec, audio_is_spanish) o None si no hay subtítulos.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    _, js_args = get_ytdlp_js_runtime()
    pot_args, pot_health = get_ytdlp_pot_args()

    # 1. Consultar metadatos ligeros (-J --skip-download) para elegir el mejor idioma disponible
    info_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        *js_args,
        *pot_args,
        "--socket-timeout",
        "15",
        "--retries",
        "1",
        "--skip-download",
        "--no-playlist",
        "-J",
        url,
    ]
    try:
        proc = subprocess.run(
            info_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        log_ytdlp_diagnostic("subtitles:info", "network_timeout", "TimeoutExpired (45s) consultando metadatos.", pot_health)
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        combined_err = (proc.stderr or proc.stdout or "").strip()
        cat, _, _ = classify_ytdlp_error(combined_err)
        log_ytdlp_diagnostic("subtitles:info", cat, combined_err[-240:], pot_health)
        return None

    try:
        info = json.loads(proc.stdout)
    except Exception:
        return None

    title = str(info.get("title") or info.get("id") or "video")
    duration_sec = float(info.get("duration") or 0.0)
    audio_is_spanish = _detect_spanish_original_audio(info)
    manual_subs: dict[str, Any] = info.get("subtitles") or {}
    auto_subs: dict[str, Any] = info.get("automatic_captions") or {}

    if audio_is_spanish:
        print(f"[Audio YT] Idioma original detectado en español para '{title}' -> se omitirá doblaje (Solo AD).")
        return [], "es", title, duration_sec, True

    def _pick_lang(sub_dict: dict[str, Any], prefer_es: bool) -> str | None:
        if not sub_dict:
            return None
        keys = list(sub_dict.keys())
        if prefer_es:
            for pref in _SPANISH_PREFIXES:
                for k in keys:
                    if k.lower() == pref or k.lower().startswith(f"{pref}-"):
                        return k
            return None
        # Idioma original o inglés prioritario si no hay español
        for pref in ("en", "en-us", "en-orig", "ja", "ko", "ru", "fr", "pt"):
            for k in keys:
                if k.lower() == pref or k.lower().startswith(f"{pref}-"):
                    return k
        return keys[0]

    chosen_lang: str | None = None
    is_auto = False

    # Prioridad estricta
    chosen_lang = _pick_lang(manual_subs, prefer_es=True)
    if not chosen_lang:
        chosen_lang = _pick_lang(manual_subs, prefer_es=False)
    if not chosen_lang:
        chosen_lang = _pick_lang(auto_subs, prefer_es=True)
        is_auto = chosen_lang is not None
    if not chosen_lang:
        chosen_lang = _pick_lang(auto_subs, prefer_es=False)
        is_auto = chosen_lang is not None

    if not chosen_lang:
        return None

    sub_dir = work_dir / "yt_subs"
    if sub_dir.exists():
        shutil.rmtree(sub_dir, ignore_errors=True)
    sub_dir.mkdir(parents=True, exist_ok=True)

    dl_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        *js_args,
        *pot_args,
        "--socket-timeout",
        "15",
        "--retries",
        "1",
        "--skip-download",
        "--no-playlist",
        "--write-auto-subs" if is_auto else "--write-subs",
        "--sub-langs",
        chosen_lang,
        "--sub-format",
        "vtt",
        "-o",
        str(sub_dir / "sub.%(ext)s"),
        url,
    ]
    proc2 = subprocess.run(
        dl_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    if proc2.returncode != 0:
        return None

    vtt_files = sorted(sub_dir.glob("*.vtt"))
    if not vtt_files:
        return None

    cues = parse_vtt_file(vtt_files[0])
    if not cues:
        return None

    if duration_sec <= 0.0:
        duration_sec = cues[-1][1]

    kind = "automáticos" if is_auto else "oficiales"
    print(f"[Subtítulos YT] Extraídos {len(cues)} bloques ({chosen_lang}, {kind}) sin bajar video.")
    return cues, chosen_lang, title, duration_sec, False


class _TranslatedLine(BaseModel):
    idx: int = Field(description="Índice exacto de la línea original.")
    text: str = Field(description="Traducción natural al español neutro de México (es-MX).")


class _TranslatedBatch(BaseModel):
    summary: str = Field(description="Resumen corto (1–2 frases en español neutro de México) de este fragmento.")
    lines: list[_TranslatedLine]


def build_script_from_youtube_subtitles(
    cues: list[tuple[float, float, str]],
    lang_code: str,
    title: str,
    model: str | None = None,
) -> EpisodeScript:
    """
    Convierte subtítulos de YouTube a EpisodeScript:
    - Si ya están en español: 0 tokens de Gemini.
    - Si están en otro idioma: traducción ligera solo-texto con Gemini (~98% menos tokens).
    """
    if _is_spanish_lang(lang_code):
        print(f"[Subtítulos YT] Idioma '{lang_code}' ya es español: 0 tokens de Gemini consumidos.")
        segments = [
            Segment(
                type="dialogue",
                start_sec=s,
                end_sec=e,
                speaker_id="SUB",
                character_name="Subtítulo",
                voice_profile="male_adult",
                emotion="neutral",
                is_thought=False,
                text=txt,
            )
            for s, e, txt in cues
        ]
        preview = " ".join(txt for _, _, txt in cues[:3])[:220]
        summary = f"Subtítulos en español de '{title}'. {preview}"
        print(f"[SUMMARY_CHUNK] {summary}", flush=True)
        return EpisodeScript(summary=summary, segments=segments)

    # Traducción solo-texto por lotes de 60 líneas con Gemini (baratísimo en tokens)
    load_dotenv()
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key or api_key.startswith("pega_aqui"):
        raise RuntimeError("Falta GEMINI_API_KEY en .env para traducir subtítulos de otro idioma.")

    client = genai.Client(api_key=api_key)
    use_model = resolve_gemini_model(model or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL)
    translated_map: dict[int, str] = {}
    batch_summaries: list[str] = []
    batch_size = 60

    print(
        f"[Subtítulos YT] Traduciendo {len(cues)} líneas ({lang_code} -> es-MX) "
        f"en modo solo-texto con {use_model}..."
    )

    candidate_models = get_gemini_model_candidates(use_model)

    for b_start in range(0, len(cues), batch_size):
        batch = cues[b_start : b_start + batch_size]
        numbered = "\n".join(f"{b_start + j}: {txt}" for j, (_, _, txt) in enumerate(batch))
        prompt = (
            f"Traduce las siguientes líneas de subtítulos del video '{title}' (idioma original: {lang_code}) "
            "al español neutro de México (es-MX), natural y conciso para lectura en voz alta.\n"
            "Mantén el mismo índice `idx` para cada línea y NO agregues explicaciones.\n"
            "Además incluye un `summary` corto (1–2 frases en español) describiendo de qué trata este fragmento.\n\n"
            f"{numbered}"
        )
        response = None
        used_model = use_model
        last_exc: Exception | None = None
        for m_name in candidate_models:
            for wait_s in (0, 4, 10):
                if wait_s:
                    time.sleep(wait_s)
                try:
                    check_gemini_quota_before_call()
                    response = client.models.generate_content(
                        model=m_name,
                        contents=[prompt],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=_TranslatedBatch,
                            temperature=0.15,
                        ),
                    )
                    used_model = m_name
                    break
                except GeminiQuotaLimitError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    print(f"[Subtítulos YT] {m_name} temporalmente ocupado ({type(exc).__name__}); reintentando...")
                    if "503" in str(exc) or "UNAVAILABLE" in str(exc) or "429" in str(exc):
                        continue
                    break
            if response is not None:
                break
        if response is None:
            raise RuntimeError(f"Gemini no respondió al traducir subtítulos: {last_exc}")

        usage = getattr(response, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        o_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        t_tok = int(getattr(usage, "total_token_count", 0) or 0)
        record_gemini_usage(p_tok, o_tok, t_tok, used_model)

        parsed = _TranslatedBatch.model_validate_json(response.text)
        if parsed.summary.strip():
            batch_summaries.append(parsed.summary.strip())
            print(f"[SUMMARY_CHUNK] {parsed.summary.strip()}", flush=True)
        for item in parsed.lines:
            if item.text.strip():
                translated_map[item.idx] = item.text.strip()

    segments = [
        Segment(
            type="dialogue",
            start_sec=s,
            end_sec=e,
            speaker_id="SUB",
            character_name="Voz",
            voice_profile="male_adult",
            emotion="neutral",
            is_thought=False,
            text=translated_map.get(idx, txt),
        )
        for idx, (s, e, txt) in enumerate(cues)
    ]
    full_summary = " ".join(batch_summaries) if batch_summaries else f"Traducción de subtítulos de '{title}'."
    return EpisodeScript(summary=full_summary, segments=segments)
