"""Cargador de contexto de serie (guía de texto, fotos de personajes y mapa de voces es-MX)."""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import re
import subprocess
from pathlib import Path
from typing import Any

from src.config import (
    VOICE_MX_AD_AZURE,
    VOICE_MX_AD_EDGE,
    VOICE_MX_FEMALE,
    VOICE_MX_MALE,
)
from src.media import get_ffmpeg_exe

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTEXT_DIR = PROJECT_ROOT / "contexto"
GUIDE_FILE = CONTEXT_DIR / "guia_serie.txt"
VOICES_FILE = CONTEXT_DIR / "voces.json"

PERSONAJES_DIRS: list[Path] = [
    CONTEXT_DIR / "personajes",
    Path(r"C:\Users\DXD_C\OneDrive\Escritorio\personajes"),
]

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_THUMB_CACHE_DIR = PROJECT_ROOT / "work" / "personajes_384"


def _resize_portrait_384(img_path: Path) -> tuple[bytes, str]:
    """Redimensiona una foto de personaje a máx. 384 px (1 mosaico en Gemini, ~75% menos tokens)."""
    try:
        raw = img_path.read_bytes()
    except OSError:
        return b"", "image/jpeg"
    if not raw:
        return b"", "image/jpeg"

    _THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()[:16]
    thumb_path = _THUMB_CACHE_DIR / f"{digest}.jpg"
    if thumb_path.exists() and thumb_path.stat().st_size > 200:
        return thumb_path.read_bytes(), "image/jpeg"

    ffmpeg = get_ffmpeg_exe()
    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-i",
        str(img_path),
        "-vf",
        "scale='min(384,iw)':'min(384,ih)':force_original_aspect_ratio=decrease",
        "-q:v",
        "4",
        "-frames:v",
        "1",
        str(thumb_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 200:
        return thumb_path.read_bytes(), "image/jpeg"

    mime, _ = mimetypes.guess_type(str(img_path))
    return raw, (mime if mime and mime.startswith("image/") else "image/jpeg")
_JSON_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_VALID_VOICE_RE = re.compile(r"^(?:es-MX-[A-Za-z]+Neural|es-(?:US|ES)-Chirp3-HD-[A-Za-z]+)$")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _extract_embedded_voice_json(raw_guide: str) -> dict[str, Any] | None:
    """Extrae un bloque ```json con reparto de voces incrustado dentro de guia_serie.txt."""
    matches = _JSON_BLOCK_RE.findall(raw_guide)
    for block in reversed(matches):
        try:
            data = json.loads(block)
        except Exception:
            continue
        if isinstance(data, dict) and isinstance(data.get("personajes"), list):
            return data
    return None


def _sanitize_voice_config(data: dict[str, Any], default: dict[str, Any]) -> dict[str, Any]:
    """Valida que las voces elegidas sean Azure (es-MX-*Neural) o Google Chirp 3 HD (es-US-Chirp3-HD-*)."""
    cfg = dict(default)
    for key in ("narrator_ad", "extras_male", "extras_female"):
        val = str(data.get(key) or "").strip()
        if _VALID_VOICE_RE.match(val):
            cfg[key] = val

    clean_chars: list[dict[str, Any]] = []
    for entry in data.get("personajes", []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        voice = str(entry.get("voice") or "").strip()
        gender = str(entry.get("gender") or "female").strip().lower()
        if not name:
            continue
        if not _VALID_VOICE_RE.match(voice):
            voice = VOICE_MX_MALE if gender == "male" else VOICE_MX_FEMALE
        aliases = [str(a).strip().lower() for a in entry.get("aliases", []) if str(a).strip()]
        if name.lower() not in aliases:
            aliases.insert(0, name.lower())
        clean_chars.append(
            {
                "name": name,
                "aliases": aliases,
                "gender": "male" if gender == "male" else "female",
                "voice": voice,
            }
        )
    cfg["personajes"] = clean_chars

    raw_pron = data.get("pronunciacion")
    clean_pron: dict[str, str] = {}
    if isinstance(raw_pron, dict):
        for k, v in raw_pron.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs:
                clean_pron[ks] = vs
    cfg["pronunciacion"] = clean_pron
    return cfg


_DEFAULT_PRONUNCIATION_ES: dict[str, str] = {
    "braille": "braile",
    "opening": "óupening",
    "ending": "énding",
    "flashback": "fláshbak",
    "smartphone": "esmártfon",
    "bullying": "búling",
    "staff": "estáf",
}


def apply_pronunciation_map(text: str, custom_map: dict[str, str] | None = None) -> str:
    """Reemplaza términos extranjeros/japoneses por su lectura fonética en español solo para el TTS."""
    merged = dict(_DEFAULT_PRONUNCIATION_ES)
    if custom_map:
        for k, v in custom_map.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs:
                merged[ks] = vs
    if not merged or not text:
        return text

    out = text
    for term in sorted(merged.keys(), key=len, reverse=True):
        repl = merged[term]
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
        out = pattern.sub(repl, out)
    return out


def load_series_guide() -> str:
    """Lee `contexto/guia_serie.txt` sin comentarios `#` ni el bloque JSON de voces."""
    if not GUIDE_FILE.exists():
        return ""
    raw = GUIDE_FILE.read_text(encoding="utf-8")
    raw = _JSON_BLOCK_RE.sub("", raw)
    lines = [
        line
        for line in raw.splitlines()
        if not line.lstrip().startswith("#")
    ]
    return "\n".join(lines).strip()


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def load_character_collage(max_images: int = 16) -> tuple[bytes, str, list[str]] | None:
    """Combina todas las fotos de personajes en 1 solo collage etiquetado local con FFmpeg (~91% menos tokens)."""
    entries: list[tuple[str, Path, bytes]] = []
    seen_names: set[str] = set()

    for folder in PERSONAJES_DIRS:
        if not folder.exists() or not folder.is_dir():
            continue
        for img_path in sorted(folder.iterdir()):
            if not img_path.is_file() or img_path.suffix.lower() not in _IMAGE_EXTS:
                continue
            char_name = img_path.stem.strip()
            key = _norm(char_name)
            if not key or key in seen_names:
                continue
            try:
                raw = img_path.read_bytes()
            except OSError:
                continue
            if not raw:
                continue
            seen_names.add(key)
            entries.append((char_name, img_path, raw))
            if len(entries) >= max_images:
                break

    if not entries:
        return None

    names = [name for name, _, _ in entries]
    if len(entries) == 1:
        data, mime = _resize_portrait_384(entries[0][1])
        return (data, mime, names) if data else None

    _THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    for name, _, raw in entries:
        h.update(name.encode("utf-8"))
        h.update(hashlib.sha256(raw).digest())
    collage_path = _THUMB_CACHE_DIR / f"collage_{len(entries)}_{h.hexdigest()[:16]}.jpg"
    if collage_path.exists() and collage_path.stat().st_size > 1000:
        return collage_path.read_bytes(), "image/jpeg", names

    # Armar cuadrícula etiquetada con FFmpeg: cada celda 256x256 + franja negra 36px abajo con nombre
    cell_w, img_h, label_h = 256, 256, 36
    cell_h = img_h + label_h
    cols = min(4, len(entries))
    rows = math.ceil(len(entries) / cols)
    total_cells = cols * rows

    from src.media import format_drawtext_fontfile, resolve_drawtext_font

    ffmpeg = get_ffmpeg_exe()
    resolved_font = resolve_drawtext_font()
    cmd = [ffmpeg, "-y", "-nostdin"]
    filter_lines: list[str] = []
    for idx, (char_name, img_path, _) in enumerate(entries):
        cmd.extend(["-i", str(img_path)])
        safe_label = _escape_drawtext(char_name[:24])
        base_cell = (
            f"[{idx}:v]scale={cell_w}:{img_h}:force_original_aspect_ratio=decrease,"
            f"pad={cell_w}:{cell_h}:(ow-iw)/2:(256-ih)/2:color=0x181818"
        )
        if resolved_font:
            esc_font = format_drawtext_fontfile(resolved_font)
            filter_lines.append(
                f"{base_cell},drawtext=fontfile='{esc_font}':text='{safe_label}':"
                f"fontcolor=white:fontsize=20:x=(w-text_w)/2:y={img_h + 8}[c{idx}]"
            )
        else:
            filter_lines.append(f"{base_cell}[c{idx}]")

    # Celdas vacías negras para completar la última fila de la cuadrícula
    for pad_idx in range(len(entries), total_cells):
        filter_lines.append(f"color=c=0x181818:s={cell_w}x{cell_h}:d=1[c{pad_idx}]")

    row_labels: list[str] = []
    for r in range(rows):
        row_inputs = "".join(f"[c{r * cols + c}]" for c in range(cols))
        if cols > 1:
            filter_lines.append(f"{row_inputs}hstack=inputs={cols}[r{r}]")
        else:
            filter_lines.append(f"{row_inputs}copy[r{r}]")
        row_labels.append(f"[r{r}]")

    if rows > 1:
        filter_lines.append(f"{''.join(row_labels)}vstack=inputs={rows}[out]")
    else:
        filter_lines.append(f"{row_labels[0]}copy[out]")

    script_path = collage_path.with_suffix(".filter.txt")
    script_path.write_text(";\n".join(filter_lines), encoding="utf-8")
    cmd.extend(
        [
            "-/filter_complex",
            str(script_path),
            "-map",
            "[out]",
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(collage_path),
        ]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode == 0 and collage_path.exists() and collage_path.stat().st_size > 1000:
            return collage_path.read_bytes(), "image/jpeg", names
    finally:
        script_path.unlink(missing_ok=True)

    return None


def load_character_images(max_images: int = 12) -> list[tuple[str, bytes, str]]:
    """Carga imágenes de referencia desde `contexto/personajes` y `Escritorio/personajes`."""
    loaded: list[tuple[str, bytes, str]] = []
    seen_names: set[str] = set()

    for folder in PERSONAJES_DIRS:
        if not folder.exists() or not folder.is_dir():
            continue
        for img_path in sorted(folder.iterdir()):
            if not img_path.is_file() or img_path.suffix.lower() not in _IMAGE_EXTS:
                continue
            char_name = img_path.stem.strip()
            key = _norm(char_name)
            if not key or key in seen_names:
                continue
            data, mime = _resize_portrait_384(img_path)
            if not data:
                continue
            seen_names.add(key)
            loaded.append((char_name, data, mime))
            if len(loaded) >= max_images:
                return loaded

    return loaded


def load_voice_config() -> dict[str, Any]:
    """Carga voces desde el bloque JSON de `guia_serie.txt` (si existe y lo sincroniza con `voces.json`) o desde `voces.json`."""
    default: dict[str, Any] = {
        "narrator_ad": VOICE_MX_AD_AZURE,
        "extras_male": VOICE_MX_MALE,
        "extras_female": VOICE_MX_FEMALE,
        "personajes": [],
        "pronunciacion": {},
    }

    if GUIDE_FILE.exists():
        raw_guide = GUIDE_FILE.read_text(encoding="utf-8")
        embedded = _extract_embedded_voice_json(raw_guide)
        if embedded is not None:
            cfg = _sanitize_voice_config(embedded, default)
            # Sincronizar automáticamente contexto/voces.json para que quede visible y actualizado
            try:
                serialized = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
                if not VOICES_FILE.exists() or VOICES_FILE.read_text(encoding="utf-8") != serialized:
                    VOICES_FILE.write_text(serialized, encoding="utf-8")
            except OSError:
                pass
            return cfg

    if not VOICES_FILE.exists():
        return default
    try:
        data = json.loads(VOICES_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return _sanitize_voice_config(data, default)
    except Exception:
        pass
    return default


def resolve_voice_for_character(
    character_name: str,
    speaker_id: str,
    voice_profile: str,
    seg_type: str,
    use_azure: bool,
    voice_config: dict[str, Any] | None = None,
) -> str:
    """Asigna voz es-MX: única por protagonista en Azure, común por género para extras, exclusiva para AD."""
    cfg = voice_config if voice_config is not None else load_voice_config()

    if seg_type == "ad":
        if use_azure:
            return str(cfg.get("narrator_ad") or VOICE_MX_AD_AZURE)
        return VOICE_MX_AD_EDGE

    if not use_azure:
        # En Edge-TTS gratuito nos mantenemos en las 2 voces es-MX más estables
        return VOICE_MX_MALE if voice_profile.startswith("male_") else VOICE_MX_FEMALE

    cand_name = _norm(character_name)
    cand_id = _norm(speaker_id)

    for entry in cfg.get("personajes", []):
        if not isinstance(entry, dict):
            continue
        voice = str(entry.get("voice") or "").strip()
        if not voice:
            continue
        aliases = {_norm(str(entry.get("name") or ""))}
        for a in entry.get("aliases", []):
            aliases.add(_norm(str(a)))
        aliases.discard("")

        if cand_name in aliases or cand_id in aliases:
            return voice
        # Coincidencia parcial por palabra (ej. "Kakeru" dentro de "Kakeru Sorano")
        if cand_name and any(alias in cand_name or cand_name in alias for alias in aliases if len(alias) >= 4):
            return voice

    if voice_profile.startswith("male_"):
        return str(cfg.get("extras_male") or VOICE_MX_MALE)
    return str(cfg.get("extras_female") or VOICE_MX_FEMALE)
