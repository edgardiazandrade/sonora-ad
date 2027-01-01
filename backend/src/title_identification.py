"""Identificación homologada de películas y series con soporte de Gemini + Google Search Grounding (Fase 3.6).

Separa estrictamente:
- Identidad técnica (`content_id`, `work_id`, `reference_id`, `sha256`): NUNCA se altera al cambiar el título.
- Identidad editorial (`MediaIdentificationMetadata`): título oficial, original, localizado, alias, año,
  temporada/episodio, estado de verificación y fuentes.

Incluye caché persistente en `ObjectStorageAdapter` para evitar búsquedas repetidas y degradación limpia
cuando Grounding con Google Search no está disponible.
"""

from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from src.durable_storage import ObjectStorageAdapter, emit_pipeline_event


class IdentificationStatus(str, Enum):
    VERIFIED = "VERIFIED"
    PROBABLE = "PROBABLE"
    AMBIGUOUS = "AMBIGUOUS"
    UNRESOLVED = "UNRESOLVED"
    USER_CONFIRMED = "USER_CONFIRMED"


class VerificationMethod(str, Enum):
    LOCAL_METADATA = "LOCAL_METADATA"
    GOOGLE_SEARCH_GROUNDING = "GOOGLE_SEARCH_GROUNDING"
    USER_MANUAL = "USER_MANUAL"
    NONE = "NONE"


class GroundingSource(BaseModel):
    url: str
    title: str = ""
    domain: str = ""


class MediaIdentificationMetadata(BaseModel):
    original_filename: str
    detected_title: str | None = None
    canonical_title: str | None = None
    original_title: str | None = None
    localized_title: str | None = None
    release_year: int | None = None
    media_type: str = "unknown"  # "movie" | "series" | "unknown"
    season_number: int | None = None
    episode_number: int | None = None
    episode_title: str | None = None
    aliases: list[str] = Field(default_factory=list)
    identification_status: IdentificationStatus = IdentificationStatus.UNRESOLVED
    confidence: float = 0.0
    verification_method: VerificationMethod = VerificationMethod.NONE
    sources: list[GroundingSource] = Field(default_factory=list)
    search_queries: list[str] = Field(default_factory=list)
    identified_at: str | None = None
    schema_version: int = 1


class LocalFilenameHints(BaseModel):
    original_filename: str
    cleaned_title: str
    release_year: int | None = None
    season_number: int | None = None
    episode_number: int | None = None
    media_type_hint: str = "unknown"
    is_generic_or_ambiguous: bool = True


_SEASON_EP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bS(\d{1,2})\s*E(\d{1,3})\b"),
    re.compile(r"(?i)\b(\d{1,2})x(\d{1,3})\b"),
    re.compile(r"(?i)\btemporada\s*(\d{1,2})\s*(?:episodio|ep|cap|cap[ií]tulo)\s*(\d{1,3})\b"),
)
_EP_ONLY_RE = re.compile(r"(?i)\b(?:episodio|episode|ep|cap|cap[ií]tulo)[\s._-]*(\d{1,3})\b")
_YEAR_RE = re.compile(r"(?:^|[\s._(\[-])(19\d{2}|20[0-3]\d)(?:$|[\s._)\]-])")
_NOISE_TOKENS_RE = re.compile(
    r"(?i)\b(?:2160p|1080p|720p|480p|4k|uhd|hdr|webrip|web[\s._-]?dl|bluray|bdrip|dvdrip|hdrip|"
    r"x264|x265|h264|h265|hevc|av1|aac|ac3|eac3|dts|dual[\s._-]?audio|latino|espanol|español|"
    r"sub[\s._-]?esp|vose|final|edit|copy|copia|remux|proper|repack|proxy)\b"
)
_GENERIC_STEMS: frozenset[str] = frozenset(
    {
        "video",
        "pelicula",
        "película",
        "movie",
        "film",
        "anime",
        "serie",
        "series",
        "episodio",
        "capitulo",
        "capítulo",
        "clip",
        "descarga",
        "download",
        "archivo",
        "vid",
        "mov",
        "rec",
        "recording",
    }
)


def extract_local_filename_hints(
    filename: str,
    folder_name: str | None = None,
    duration_sec: float | None = None,
) -> LocalFilenameHints:
    """Extrae pistas locales deterministas sin llamadas externas."""
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", (filename or "").strip())
    season_num: int | None = None
    episode_num: int | None = None
    work_str = re.sub(r"[._\[\]()\-]+", " ", stem)

    for pat in _SEASON_EP_PATTERNS:
        m = pat.search(work_str)
        if m:
            season_num = int(m.group(1))
            episode_num = int(m.group(2))
            work_str = work_str[: m.start()] + " " + work_str[m.end() :]
            break

    if episode_num is None:
        m_ep = _EP_ONLY_RE.search(work_str)
        if m_ep:
            episode_num = int(m_ep.group(1))
            work_str = work_str[: m_ep.start()] + " " + work_str[m_ep.end() :]

    year_val: int | None = None
    m_yr = _YEAR_RE.search(work_str)
    if m_yr:
        year_val = int(m_yr.group(1))
        work_str = work_str[: m_yr.start()] + " " + work_str[m_yr.end() :]

    cleaned = re.sub(r"[._\[\]()\-]+", " ", work_str)
    cleaned = _NOISE_TOKENS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # Si el nombre quedó vacío o solo números, intentar rescatar pista de carpeta
    if (not cleaned or cleaned.isdigit()) and folder_name:
        folder_clean = re.sub(r"[._\[\]()\-]+", " ", folder_name)
        folder_clean = _NOISE_TOKENS_RE.sub(" ", folder_clean)
        folder_clean = re.sub(r"\s+", " ", folder_clean).strip()
        if folder_clean and folder_clean.lower() not in _GENERIC_STEMS:
            cleaned = folder_clean

    tokens = [t.lower() for t in cleaned.split() if t]
    non_num_tokens = [t for t in tokens if not t.isdigit()]
    is_generic = (
        not non_num_tokens
        or all(t in _GENERIC_STEMS for t in non_num_tokens)
        or (len(non_num_tokens) == 1 and len(non_num_tokens[0]) <= 3)
    )

    media_hint = "series" if (season_num is not None or episode_num is not None) else (
        "movie" if (duration_sec is not None and duration_sec >= 4200.0) else "unknown"
    )

    return LocalFilenameHints(
        original_filename=filename,
        cleaned_title=cleaned,
        release_year=year_val,
        season_number=season_num,
        episode_number=episode_num,
        media_type_hint=media_hint,
        is_generic_or_ambiguous=is_generic,
    )


class GroundingQueryResult(BaseModel):
    grounding_available: bool = True
    raw_json: dict[str, Any] | None = None
    sources: list[GroundingSource] = Field(default_factory=list)
    search_queries: list[str] = Field(default_factory=list)
    error: str | None = None


class GroundingProvider(ABC):
    """Interfaz para identificación asistida por Gemini + Google Search Grounding."""

    @abstractmethod
    def supports_grounding(self) -> bool:
        ...

    @abstractmethod
    def identify_with_grounding(
        self,
        *,
        hints: LocalFilenameHints,
        extra_context_text: str = "",
        duration_sec: float | None = None,
    ) -> GroundingQueryResult:
        ...


class GeminiGoogleSearchGroundingProvider(GroundingProvider):
    """Adaptador preparado para `google-genai` con `types.Tool(google_search=types.GoogleSearch())`.

    No modifica el modelo principal de análisis de video y degrada limpiamente si el SDK o la API
    no admiten grounding. Nunca ejecuta llamadas sin invocación explícita.
    """

    def __init__(self, model: str = "gemini-2.5-flash", api_key: str | None = None) -> None:
        self.model = model
        self.api_key = api_key

    def supports_grounding(self) -> bool:
        try:
            from google.genai import types

            return hasattr(types, "GoogleSearch") and "google_search" in getattr(types.Tool, "model_fields", {})
        except Exception:
            return False

    def identify_with_grounding(
        self,
        *,
        hints: LocalFilenameHints,
        extra_context_text: str = "",
        duration_sec: float | None = None,
    ) -> GroundingQueryResult:
        if not self.supports_grounding():
            return GroundingQueryResult(grounding_available=False, error="SDK sin soporte de GoogleSearch grounding.")
        import os
        from google import genai
        from google.genai import types

        key = (self.api_key or os.getenv("GEMINI_API_KEY") or "").strip()
        if not key:
            return GroundingQueryResult(grounding_available=False, error="GEMINI_API_KEY no configurada.")

        prompt = (
            "Identifica la película o serie usando búsqueda web verificable. "
            "Responde ÚNICAMENTE con un objeto JSON con los campos: "
            "canonical_title, original_title, localized_title, release_year, media_type ('movie'|'series'|'unknown'), "
            "season_number, episode_number, episode_title, aliases (lista), confidence (0..1), "
            "ambiguous_candidates (lista de objetos {title, year} si hay varios candidatos plausibles). "
            "Nunca inventes datos. Si no hay certeza, deja los campos en null.\n"
            f"Archivo: {hints.original_filename}\n"
            f"Título candidato: {hints.cleaned_title}\n"
            f"Año pista: {hints.release_year}\n"
            f"Temporada/Episodio pista: S{hints.season_number}E{hints.episode_number}\n"
            f"Duración (s): {duration_sec}\n"
            f"Contexto textual: {extra_context_text[:600]}"
        )
        client = genai.Client(api_key=key)
        resp = client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1,
            ),
        )

        sources: list[GroundingSource] = []
        queries: list[str] = []
        candidates = getattr(resp, "candidates", None) or []
        if candidates:
            gm = getattr(candidates[0], "grounding_metadata", None)
            if gm is not None:
                for q in getattr(gm, "web_search_queries", None) or []:
                    queries.append(str(q))
                for chunk in getattr(gm, "grounding_chunks", None) or []:
                    web = getattr(chunk, "web", None)
                    if web is not None and getattr(web, "uri", None):
                        uri = str(web.uri)
                        dom = urlparse(uri).netloc.lower()
                        sources.append(GroundingSource(url=uri, title=str(getattr(web, "title", "") or ""), domain=dom))

        text = (getattr(resp, "text", None) or "").strip()
        raw_json = _extract_json_object(text)
        return GroundingQueryResult(
            grounding_available=True,
            raw_json=raw_json,
            sources=sources,
            search_queries=queries,
        )


def _extract_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


class HomologousTitleIdentifier:
    """Orquestador de identificación homologada con caché durable y control estricto de evidencia."""

    def __init__(
        self,
        storage: ObjectStorageAdapter,
        grounding_provider: GroundingProvider | None = None,
    ) -> None:
        self.storage = storage
        self.grounding_provider = grounding_provider

    @staticmethod
    def cache_key(identity_key: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", identity_key.strip()).strip("_") or "default"
        return f"identifications/{safe}.json"

    @staticmethod
    def series_cache_key(series_title: str) -> str:
        norm = re.sub(r"[^a-z0-9]+", "_", series_title.strip().lower()).strip("_") or "series"
        return f"identifications/series_{norm}.json"

    def get_cached(self, identity_key: str) -> MediaIdentificationMetadata | None:
        try:
            raw = self.storage.get_json(self.cache_key(identity_key))
            return MediaIdentificationMetadata.model_validate(raw) if raw is not None else None
        except Exception:
            return None

    def _save_cache(self, identity_key: str, meta: MediaIdentificationMetadata) -> None:
        self.storage.put_json(self.cache_key(identity_key), meta.model_dump(mode="json"))

    def confirm_by_user(
        self,
        *,
        identity_key: str,
        canonical_title: str,
        original_filename: str = "",
        release_year: int | None = None,
        media_type: str | None = None,
        season_number: int | None = None,
        episode_number: int | None = None,
    ) -> MediaIdentificationMetadata:
        """Permite confirmación explícita del usuario sin alterar identificadores técnicos."""
        existing = self.get_cached(identity_key)
        now_iso = datetime.now(timezone.utc).isoformat()
        base = existing or MediaIdentificationMetadata(
            original_filename=original_filename or canonical_title,
        )
        updated = base.model_copy(
            update={
                "canonical_title": canonical_title.strip(),
                "detected_title": base.detected_title or canonical_title.strip(),
                "release_year": release_year if release_year is not None else base.release_year,
                "media_type": media_type or base.media_type,
                "season_number": season_number if season_number is not None else base.season_number,
                "episode_number": episode_number if episode_number is not None else base.episode_number,
                "identification_status": IdentificationStatus.USER_CONFIRMED,
                "confidence": 1.0,
                "verification_method": VerificationMethod.USER_MANUAL,
                "identified_at": now_iso,
            }
        )
        self._save_cache(identity_key, updated)
        return updated

    def identify(
        self,
        *,
        identity_key: str,
        original_filename: str,
        folder_name: str | None = None,
        duration_sec: float | None = None,
        extra_context_text: str = "",
        force_refresh: bool = False,
        job_id: str | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> MediaIdentificationMetadata:
        emit_pipeline_event("IDENTIFICATION_STARTED", job_id=job_id, events_sink=events_sink, identity_key=identity_key)
        # 1. Reutilizar caché existente (cero llamadas repetidas)
        if not force_refresh:
            cached = self.get_cached(identity_key)
            if cached is not None:
                emit_pipeline_event(
                    "IDENTIFICATION_RESOLVED",
                    job_id=job_id,
                    events_sink=events_sink,
                    status=cached.identification_status.value,
                    cached=True,
                )
                return cached

        # 2. Extraer pistas locales sin llamadas externas
        hints = extract_local_filename_hints(
            filename=original_filename,
            folder_name=folder_name,
            duration_sec=duration_sec,
        )
        now_iso = datetime.now(timezone.utc).isoformat()

        # 2b. Si es un episodio de una serie ya identificada en caché de serie, reutilizar identidad de serie sin búsqueda web
        if hints.media_type_hint == "series" and hints.cleaned_title and not hints.is_generic_or_ambiguous:
            try:
                series_raw = self.storage.get_json(self.series_cache_key(hints.cleaned_title))
                if series_raw is not None:
                    series_meta = MediaIdentificationMetadata.model_validate(series_raw)
                    if series_meta.identification_status in (
                        IdentificationStatus.VERIFIED,
                        IdentificationStatus.USER_CONFIRMED,
                    ):
                        ep_meta = series_meta.model_copy(
                            update={
                                "original_filename": original_filename,
                                "season_number": hints.season_number,
                                "episode_number": hints.episode_number,
                                "episode_title": None,  # No inventar título de episodio
                                "identified_at": now_iso,
                            }
                        )
                        self._save_cache(identity_key, ep_meta)
                        return ep_meta
            except Exception:
                pass

        # 3. Si no hay grounding disponible o proveedor no configurado -> fallback local honesto (nunca simular búsqueda)
        if self.grounding_provider is None or not self.grounding_provider.supports_grounding():
            meta = self._build_local_fallback(hints, now_iso)
            self._save_cache(identity_key, meta)
            return meta

        # 4. Consultar proveedor de grounding
        res = self.grounding_provider.identify_with_grounding(
            hints=hints,
            extra_context_text=extra_context_text,
            duration_sec=duration_sec,
        )
        if not res.grounding_available:
            meta = self._build_local_fallback(hints, now_iso)
            self._save_cache(identity_key, meta)
            return meta

        meta = self._evaluate_grounding_response(hints, res, now_iso)
        self._save_cache(identity_key, meta)

        # Guardar también en caché de serie si se verificó una serie
        if (
            meta.media_type == "series"
            and meta.canonical_title
            and meta.identification_status == IdentificationStatus.VERIFIED
        ):
            self.storage.put_json(self.series_cache_key(hints.cleaned_title or meta.canonical_title), meta.model_dump(mode="json"))

        return meta

    def _build_local_fallback(self, hints: LocalFilenameHints, now_iso: str) -> MediaIdentificationMetadata:
        if hints.is_generic_or_ambiguous:
            return MediaIdentificationMetadata(
                original_filename=hints.original_filename,
                detected_title=None,
                canonical_title=None,
                release_year=hints.release_year,
                media_type=hints.media_type_hint,
                season_number=hints.season_number,
                episode_number=hints.episode_number,
                identification_status=IdentificationStatus.UNRESOLVED,
                confidence=0.0,
                verification_method=VerificationMethod.NONE,
                identified_at=now_iso,
            )
        return MediaIdentificationMetadata(
            original_filename=hints.original_filename,
            detected_title=hints.cleaned_title,
            canonical_title=None,  # Sin fuente externa verificable nunca asignar VERIFIED
            release_year=hints.release_year,
            media_type=hints.media_type_hint,
            season_number=hints.season_number,
            episode_number=hints.episode_number,
            identification_status=IdentificationStatus.PROBABLE,
            confidence=0.65 if hints.release_year else 0.50,
            verification_method=VerificationMethod.LOCAL_METADATA,
            identified_at=now_iso,
        )

    def _evaluate_grounding_response(
        self,
        hints: LocalFilenameHints,
        res: GroundingQueryResult,
        now_iso: str,
    ) -> MediaIdentificationMetadata:
        data = res.raw_json
        if not data or not isinstance(data, dict):
            return MediaIdentificationMetadata(
                original_filename=hints.original_filename,
                detected_title=hints.cleaned_title or None,
                release_year=hints.release_year,
                media_type=hints.media_type_hint,
                season_number=hints.season_number,
                episode_number=hints.episode_number,
                identification_status=IdentificationStatus.UNRESOLVED,
                confidence=0.0,
                verification_method=VerificationMethod.NONE,
                sources=res.sources,
                search_queries=res.search_queries,
                identified_at=now_iso,
            )

        ambiguous_cands = data.get("ambiguous_candidates")
        if isinstance(ambiguous_cands, list) and len(ambiguous_cands) > 1:
            return MediaIdentificationMetadata(
                original_filename=hints.original_filename,
                detected_title=hints.cleaned_title or None,
                canonical_title=None,
                release_year=hints.release_year,
                media_type=str(data.get("media_type") or hints.media_type_hint),
                season_number=hints.season_number,
                episode_number=hints.episode_number,
                aliases=[str(c.get("title")) for c in ambiguous_cands if isinstance(c, dict) and c.get("title")],
                identification_status=IdentificationStatus.AMBIGUOUS,
                confidence=min(0.55, float(data.get("confidence") or 0.4)),
                verification_method=VerificationMethod.GOOGLE_SEARCH_GROUNDING,
                sources=res.sources,
                search_queries=res.search_queries,
                identified_at=now_iso,
            )

        # Detectar contradicción explícita en fuentes o año inconsistente
        conflicting = bool(data.get("conflicting_sources"))
        canonical = (str(data.get("canonical_title") or "").strip()) or None
        original = (str(data.get("original_title") or "").strip()) or None
        localized = (str(data.get("localized_title") or "").strip()) or None
        raw_year = data.get("release_year")
        year = int(raw_year) if isinstance(raw_year, int) and 1900 <= raw_year <= 2035 else hints.release_year
        media_type = str(data.get("media_type") or hints.media_type_hint or "unknown")
        if media_type not in ("movie", "series", "unknown"):
            media_type = "unknown"
        conf = max(0.0, min(1.0, float(data.get("confidence") or 0.0)))
        aliases = [str(a).strip() for a in (data.get("aliases") or []) if str(a).strip()]

        if not canonical:
            return MediaIdentificationMetadata(
                original_filename=hints.original_filename,
                detected_title=hints.cleaned_title or None,
                release_year=year,
                media_type=media_type,
                season_number=hints.season_number,
                episode_number=hints.episode_number,
                identification_status=IdentificationStatus.UNRESOLVED,
                confidence=0.0,
                verification_method=VerificationMethod.GOOGLE_SEARCH_GROUNDING if res.sources else VerificationMethod.NONE,
                sources=res.sources,
                search_queries=res.search_queries,
                identified_at=now_iso,
            )

        if conflicting:
            return MediaIdentificationMetadata(
                original_filename=hints.original_filename,
                detected_title=canonical,
                canonical_title=None,
                original_title=original,
                localized_title=localized,
                release_year=year,
                media_type=media_type,
                season_number=hints.season_number,
                episode_number=hints.episode_number,
                aliases=aliases,
                identification_status=IdentificationStatus.AMBIGUOUS,
                confidence=min(conf, 0.50),
                verification_method=VerificationMethod.GOOGLE_SEARCH_GROUNDING,
                sources=res.sources,
                search_queries=res.search_queries,
                identified_at=now_iso,
            )

        # Solo asignar VERIFIED si hay fuentes verificables y confianza >= 0.80
        has_sources = len(res.sources) > 0
        if has_sources and conf >= 0.80:
            status = IdentificationStatus.VERIFIED
        elif conf >= 0.55:
            status = IdentificationStatus.PROBABLE
        else:
            status = IdentificationStatus.UNRESOLVED

        return MediaIdentificationMetadata(
            original_filename=hints.original_filename,
            detected_title=hints.cleaned_title or canonical,
            canonical_title=canonical if status != IdentificationStatus.UNRESOLVED else None,
            original_title=original,
            localized_title=localized,
            release_year=year,
            media_type=media_type,
            season_number=data.get("season_number") if isinstance(data.get("season_number"), int) else hints.season_number,
            episode_number=data.get("episode_number") if isinstance(data.get("episode_number"), int) else hints.episode_number,
            episode_title=(str(data.get("episode_title") or "").strip()) or None,
            aliases=aliases,
            identification_status=status,
            confidence=conf,
            verification_method=VerificationMethod.GOOGLE_SEARCH_GROUNDING if has_sources else VerificationMethod.LOCAL_METADATA,
            sources=res.sources,
            search_queries=res.search_queries,
            identified_at=now_iso,
        )

    @staticmethod
    def matches_search_query(meta: MediaIdentificationMetadata, query: str) -> bool:
        q = (query or "").strip().lower()
        if not q:
            return True
        haystacks = [
            meta.original_filename,
            meta.detected_title or "",
            meta.canonical_title or "",
            meta.original_title or "",
            meta.localized_title or "",
            meta.episode_title or "",
            *meta.aliases,
        ]
        return any(q in h.lower() for h in haystacks if h)
