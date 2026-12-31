"""
Almacén persistente del catálogo comunitario de Sonora AD (Fase 15A + 15A.1).

Arquitectura de persistencia, concurrencia y recuperación:
- Fuente de verdad canónica por paquete en R2 (sin contención entre distintos video_id):
    community/catalog/items/youtube/{video_id}.json
- Instantánea de lectura rápida en R2:
    community/catalog/index.json
  Permite atender GET /catalog tras reinicios de Render con 1 sola lectura R2
  (y 0 lecturas R2 mientras la caché TTL en memoria esté vigente).
- Protección ante reinicio antes de GET /catalog: antes de reescribir index.json se hidrata
  SQLite desde R2; si la hidratación previa falla, se conserva el registro individual y NO
  se sobrescribe index.json.
- Recuperación completa y streaming: si falta index.json o contiene JSON corrupto, recorre
  todas las páginas de list_objects_v2 (sin límite artificial de 1,000 objetos) e inserta
  incrementalmente en SQLite sin borrar objetos originales.
- Limitación multiinstancia documentada: _CATALOG_LOCK (threading.RLock) serializa accesos
  únicamente dentro de un proceso Uvicorn (WEB_CONCURRENCY=1 en Render Free); NO ofrece
  bloqueo distribuido entre múltiples instancias. Para escalado futuro multiinstancia, los
  registros individuales son la fuente de verdad y la escritura de index.json deberá adoptar
  control optimista mediante ETag / If-Match en R2.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from src.cloud_cache import (
    R2CorruptJsonError,
    get_r2_json,
    is_r2_configured,
    iter_r2_keys,
    put_r2_json,
    sync_manifest_to_r2,
)
from src.state_store import list_catalog_entries, upsert_catalog_entry

# Espacios lógicos preparados para extensibilidad (Fase 15A solo activa NAMESPACE_YOUTUBE)
NAMESPACE_YOUTUBE = "youtube"
NAMESPACE_LOCAL_PRIVATE = "local"
RESERVED_FUTURE_NAMESPACES = (
    "community_works",
    "community_editions",
    "community_revisions",
)

R2_CATALOG_INDEX_KEY = "community/catalog/index.json"
R2_CATALOG_ITEMS_PREFIX = "community/catalog/items/youtube/"
R2_LEGACY_YOUTUBE_PREFIX = "youtube/"

CATALOG_INDEX_SCHEMA_VERSION = 1
DEFAULT_CACHE_TTL_SEC = 30.0
DEFAULT_MAX_CATALOG_ITEMS = 200

_CATALOG_LOCK = threading.RLock()
_LAST_R2_SYNC_TS: float = 0.0
_R2_RECOVERED_ONCE: bool = False
_HYDRATED_FROM_R2: bool = False


def reset_catalog_memory_state() -> None:
    """Reinicia solo el estado en memoria (útil para pruebas de reinicio simulado)."""
    global _LAST_R2_SYNC_TS, _R2_RECOVERED_ONCE, _HYDRATED_FROM_R2
    with _CATALOG_LOCK:
        _LAST_R2_SYNC_TS = 0.0
        _R2_RECOVERED_ONCE = False
        _HYDRATED_FROM_R2 = False


def is_valid_public_manifest(manifest: dict[str, Any] | None) -> bool:
    """Valida que un manifest esté completo y sea apto para el catálogo público."""
    if not isinstance(manifest, dict):
        return False
    video_id = str(manifest.get("video_id") or "").strip()
    source_type = str(manifest.get("source_type") or "youtube").strip()
    if not video_id or video_id.startswith("local_") or source_type == "local":
        return False
    segments = manifest.get("segments")
    tracks = manifest.get("tracks")
    has_segments = isinstance(segments, list) and len(segments) > 0
    has_tracks = isinstance(tracks, dict) and len(tracks) > 0
    return has_segments or has_tracks


def build_catalog_entry_from_manifest(
    manifest: dict[str, Any],
    total_size_bytes: int = 0,
    updated_at: float | None = None,
) -> dict[str, Any]:
    """Construye una entrada normalizada compatible 100% con CatalogItem de Android."""
    video_id = str(manifest.get("video_id") or "").strip()
    return {
        "video_id": video_id,
        "namespace": NAMESPACE_YOUTUBE,
        "title": str(manifest.get("title") or video_id),
        "summary": str(manifest.get("summary") or ""),
        "source_type": str(manifest.get("source_type") or "youtube"),
        "duration_sec": float(manifest.get("duration_sec") or 0.0),
        "mode": str(manifest.get("mode") or "both"),
        "tracks": list((manifest.get("tracks") or {}).keys()),
        "total_size_bytes": max(0, int(total_size_bytes)),
        "created_at": manifest.get("created_at"),
        "updated_at": float(updated_at or time.time()),
    }


def _public_item_projection(entry: dict[str, Any]) -> dict[str, Any]:
    """Proyección exacta del contrato JSON consumido por GET /catalog en Android."""
    return {
        "video_id": str(entry["video_id"]),
        "title": str(entry.get("title") or entry["video_id"]),
        "summary": str(entry.get("summary") or ""),
        "source_type": str(entry.get("source_type") or "youtube"),
        "duration_sec": float(entry.get("duration_sec") or 0.0),
        "mode": str(entry.get("mode") or "both"),
        "tracks": list(entry.get("tracks") or []),
        "total_size_bytes": int(entry.get("total_size_bytes") or 0),
        "created_at": entry.get("created_at"),
    }


def _choose_preferred_entry(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Resolución determinista de duplicados: prefiere el registro más reciente y completo."""
    a_ts = float(a.get("updated_at") or 0.0)
    b_ts = float(b.get("updated_at") or 0.0)
    if b_ts > a_ts:
        winner, other = dict(b), a
    elif a_ts > b_ts:
        winner, other = dict(a), b
    else:
        a_score = (len(str(a.get("summary") or "")), len(a.get("tracks") or []), int(a.get("total_size_bytes") or 0))
        b_score = (len(str(b.get("summary") or "")), len(b.get("tracks") or []), int(b.get("total_size_bytes") or 0))
        winner, other = (dict(b), a) if b_score > a_score else (dict(a), b)
    if not winner.get("created_at") and other.get("created_at"):
        winner["created_at"] = other["created_at"]
    if int(winner.get("total_size_bytes") or 0) <= 0 and int(other.get("total_size_bytes") or 0) > 0:
        winner["total_size_bytes"] = int(other["total_size_bytes"])
    return winner


def _write_r2_index_snapshot_locked() -> bool:
    """Reescribe la instantánea community/catalog/index.json bajo _CATALOG_LOCK."""
    entries = list_catalog_entries()
    snapshot = {
        "schema_version": CATALOG_INDEX_SCHEMA_VERSION,
        "updated_at": time.time(),
        "count": len(entries),
        "items": entries,
    }
    return put_r2_json(R2_CATALOG_INDEX_KEY, snapshot)


def publish_youtube_catalog_entry(
    video_id: str,
    manifest_path: Path,
    pkg_dir: Path | None = None,
) -> bool:
    """
    Publica un paquete YouTube en R2 y en el catálogo persistente con orden seguro:
    1) Valida manifest.json local (no publica paquetes incompletos ni local_*).
    2) Si R2 está configurado, sube primero youtube/{video_id}/manifest.json.
       Si esa escritura falla, NO actualiza el catálogo ni destruye la versión previa.
    3) Persiste registro canónico independiente community/catalog/items/youtube/{video_id}.json.
    4) Actualiza SQLite local y la instantánea community/catalog/index.json bajo lock.
    """
    if not manifest_path.exists():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return False

    if not is_valid_public_manifest(manifest):
        return False

    if pkg_dir is not None and pkg_dir.exists():
        total_bytes = sum(f.stat().st_size for f in pkg_dir.iterdir() if f.is_file())
    else:
        total_bytes = manifest_path.stat().st_size

    entry = build_catalog_entry_from_manifest(manifest, total_size_bytes=total_bytes, updated_at=time.time())
    r2_enabled = is_r2_configured()

    if r2_enabled:
        manifest_ok = sync_manifest_to_r2(video_id, manifest_path)
        if not manifest_ok:
            print(f"[Catalog] Publicación abortada para {video_id}: falló la subida de manifest.json a R2.")
            return False
        item_key = f"{R2_CATALOG_ITEMS_PREFIX}{video_id}.json"
        item_ok = put_r2_json(item_key, entry)
        if not item_ok:
            print(f"[Catalog] Publicación incompleta para {video_id}: falló escritura de {item_key}.")
            return False

    with _CATALOG_LOCK:
        if r2_enabled and not _HYDRATED_FROM_R2:
            # Hidratar SQLite desde R2 ANTES de escribir index.json para nunca sobrescribir entradas previas tras un reinicio
            _hydrate_catalog_from_r2_if_needed(ttl_sec=0.0, force=True)

        upsert_catalog_entry(entry)
        if r2_enabled:
            if _HYDRATED_FROM_R2:
                _write_r2_index_snapshot_locked()
                global _LAST_R2_SYNC_TS
                _LAST_R2_SYNC_TS = time.time()
            else:
                print(
                    f"[Catalog] Registro individual guardado para {video_id}; "
                    "se omitió sobrescribir index.json porque la hidratación previa desde R2 no se completó."
                )
    return True


def _recover_catalog_from_r2_objects_locked() -> tuple[int, bool]:
    """
    Recuperación streaming y no destructiva cuando falta community/catalog/index.json o está corrupto:
    1) Recorre TODAS las páginas de community/catalog/items/youtube/*.json (sin tope de 1,000).
    2) Recorre TODAS las páginas de youtube/{video_id}/manifest.json heredados no vistos aún.
    3) Inserta incrementalmente en SQLite para mantener bajo consumo de RAM.
    Devuelve (cantidad_recuperada, recuperacion_completa_sin_errores).
    """
    seen_ids: set[str] = set()
    recovered_count = 0
    had_errors = False

    try:
        for k in iter_r2_keys(R2_CATALOG_ITEMS_PREFIX):
            if not k.endswith(".json"):
                continue
            try:
                data = get_r2_json(k)
            except (RuntimeError, R2CorruptJsonError):
                had_errors = True
                continue
            if isinstance(data, dict) and data.get("video_id") and not str(data["video_id"]).startswith("local_"):
                vid = str(data["video_id"])
                seen_ids.add(vid)
                upsert_catalog_entry(data)
                recovered_count += 1
    except RuntimeError:
        had_errors = True
        return recovered_count, False

    try:
        for k in iter_r2_keys(R2_LEGACY_YOUTUBE_PREFIX):
            if not k.endswith("/manifest.json"):
                continue
            parts = k.split("/")
            if len(parts) != 3:
                continue
            vid = parts[1]
            if vid in seen_ids or vid.startswith("local_"):
                continue
            try:
                manifest = get_r2_json(k)
            except (RuntimeError, R2CorruptJsonError):
                had_errors = True
                continue
            if is_valid_public_manifest(manifest):
                approx_size = len(json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
                upsert_catalog_entry(build_catalog_entry_from_manifest(manifest, total_size_bytes=approx_size))
                seen_ids.add(vid)
                recovered_count += 1
    except RuntimeError:
        had_errors = True
        return recovered_count, False

    if recovered_count > 0 and not had_errors:
        _write_r2_index_snapshot_locked()
    return recovered_count, (not had_errors)


def _hydrate_catalog_from_r2_if_needed(
    ttl_sec: float = DEFAULT_CACHE_TTL_SEC,
    force: bool = False,
) -> bool:
    """
    Hidrata SQLite local desde community/catalog/index.json (1 GET R2) o reconstruye si falta o está corrupto.
    Devuelve True si la hidratación/recuperación quedó consistente; False ante fallo temporal de R2.
    """
    global _LAST_R2_SYNC_TS, _R2_RECOVERED_ONCE, _HYDRATED_FROM_R2
    if not is_r2_configured():
        return True
    now = time.time()
    with _CATALOG_LOCK:
        if not force and _HYDRATED_FROM_R2 and _LAST_R2_SYNC_TS > 0.0 and (now - _LAST_R2_SYNC_TS) < ttl_sec:
            return True

        need_recovery = False
        try:
            snapshot = get_r2_json(R2_CATALOG_INDEX_KEY)
            if snapshot is None:
                need_recovery = True
            elif isinstance(snapshot, dict) and isinstance(snapshot.get("items"), list):
                for item in snapshot["items"]:
                    if isinstance(item, dict) and item.get("video_id"):
                        upsert_catalog_entry(item)
                _HYDRATED_FROM_R2 = True
                _LAST_R2_SYNC_TS = now
                return True
            else:
                print("[Catalog] Aviso: community/catalog/index.json tiene formato inválido; reconstruyendo...")
                need_recovery = True
        except R2CorruptJsonError:
            print("[Catalog] Aviso: community/catalog/index.json corrupto; reconstruyendo desde registros individuales...")
            need_recovery = True
        except RuntimeError:
            # Fallo temporal de conectividad con R2: NO tratar como índice ausente ni borrar entradas locales
            print("[Catalog] Aviso: R2 no disponible temporalmente; conservando entradas locales del catálogo.")
            return False

        if need_recovery:
            if not _R2_RECOVERED_ONCE or force:
                _, complete = _recover_catalog_from_r2_objects_locked()
                if complete:
                    _R2_RECOVERED_ONCE = True
                    _HYDRATED_FROM_R2 = True
                    _LAST_R2_SYNC_TS = now
                    return True
                # Recuperación incompleta por error de R2: NO marcar _R2_RECOVERED_ONCE para permitir reintentos
                print("[Catalog] Aviso: recuperación desde R2 incompleta; se reintentará en próximas consultas.")
                return False
            _HYDRATED_FROM_R2 = True
            _LAST_R2_SYNC_TS = now
            return True
        return _HYDRATED_FROM_R2


def _scan_disk_youtube_entries(cache_root: Path) -> list[dict[str, Any]]:
    """Escanea paquetes públicos existentes en CACHE_ROOT (excluyendo local_*)."""
    if not cache_root.exists():
        return []
    disk_entries: list[dict[str, Any]] = []
    for pkg_dir in cache_root.iterdir():
        if not pkg_dir.is_dir() or pkg_dir.name.startswith("local_"):
            continue
        manifest_path = pkg_dir / "manifest.json"
        if not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not is_valid_public_manifest(manifest):
            continue
        total_bytes = sum(f.stat().st_size for f in pkg_dir.iterdir() if f.is_file())
        mtime = pkg_dir.stat().st_mtime
        disk_entries.append(build_catalog_entry_from_manifest(manifest, total_size_bytes=total_bytes, updated_at=mtime))
    return disk_entries


def get_public_catalog(
    cache_root: Path,
    *,
    limit: int | None = None,
    offset: int = 0,
    ttl_sec: float = DEFAULT_CACHE_TTL_SEC,
) -> dict[str, Any]:
    """
    Devuelve el catálogo comunitario combinando sin duplicados:
    1) Persistencia R2 / SQLite (community/catalog/index.json + items).
    2) Paquetes públicos existentes en CACHE_ROOT.
    Conserva el contrato exacto {"count": int, "items": [...]} compatible con Android.
    """
    _hydrate_catalog_from_r2_if_needed(ttl_sec=ttl_sec)

    merged: dict[str, dict[str, Any]] = {}
    for entry in list_catalog_entries():
        vid = str(entry["video_id"])
        if vid.startswith("local_") or entry.get("source_type") == "local":
            continue
        merged[vid] = _choose_preferred_entry(merged[vid], entry) if vid in merged else entry

    for entry in _scan_disk_youtube_entries(cache_root):
        vid = str(entry["video_id"])
        merged[vid] = _choose_preferred_entry(merged[vid], entry) if vid in merged else entry
        upsert_catalog_entry(merged[vid])

    ordered = sorted(
        merged.values(),
        key=lambda e: (float(e.get("updated_at") or 0.0), str(e.get("created_at") or "")),
        reverse=True,
    )
    safe_offset = max(0, int(offset))
    effective_limit = (
        max(1, min(DEFAULT_MAX_CATALOG_ITEMS, int(limit)))
        if limit is not None
        else DEFAULT_MAX_CATALOG_ITEMS
    )
    sliced = ordered[safe_offset : safe_offset + effective_limit]
    projected = [_public_item_projection(e) for e in sliced]
    return {"count": len(projected), "items": projected}
