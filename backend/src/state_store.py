"""Almacenamiento persistente y seguro frente a concurrencia (SQLite WAL + respaldo opcional R2)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from src.cloud_cache import load_json_state_from_r2, sync_json_state_to_r2

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DB_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()


def get_state_db_path() -> Path:
    raw = (os.getenv("SONORA_STATE_DB") or "").strip()
    if raw:
        return Path(raw)
    return PROJECT_ROOT / "work" / "sonora_state.db"


def _connect() -> sqlite3.Connection:
    db_path = get_state_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    key = str(db_path.resolve())
    if key not in _INITIALIZED_DBS:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS gemini_quota (
                day TEXT NOT NULL,
                scope TEXT NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                models_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (day, scope)
            );

            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'youtube',
                status TEXT NOT NULL,
                cached INTEGER NOT NULL DEFAULT 0,
                progress_percent INTEGER NOT NULL DEFAULT 0,
                progress_message TEXT NOT NULL DEFAULT '',
                live_summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS package_owners (
                video_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'local',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS client_credentials (
                client_id TEXT PRIMARY KEY,
                secret_hash TEXT NOT NULL,
                ip_hash TEXT NOT NULL DEFAULT '',
                revoked INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                last_seen_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS catalog_entries (
                video_id TEXT PRIMARY KEY,
                namespace TEXT NOT NULL DEFAULT 'youtube',
                source_type TEXT NOT NULL DEFAULT 'youtube',
                title TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                duration_sec REAL NOT NULL DEFAULT 0.0,
                mode TEXT NOT NULL DEFAULT 'both',
                tracks_json TEXT NOT NULL DEFAULT '[]',
                total_size_bytes INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                updated_at REAL NOT NULL DEFAULT 0
            );
            """
        )
        _INITIALIZED_DBS.add(key)
    return conn


# ---------- Cuotas Gemini (transaccional + respaldo R2) ----------

def hydrate_quota_from_r2_if_empty(day: str, scope: str = "server") -> None:
    """Si la BD local no tiene registro para hoy (ej. tras reinicio efímero en Render), restaura desde R2."""
    if scope != "server":
        return
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT total_tokens FROM gemini_quota WHERE day = ? AND scope = ?",
                (day, scope),
            ).fetchone()
            if row is not None:
                return
            r2_data = load_json_state_from_r2(f"gemini_quota_{day}")
            if not r2_data:
                return
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO gemini_quota
                (day, scope, requests, prompt_tokens, output_tokens, total_tokens, models_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    day,
                    scope,
                    int(r2_data.get("requests", 0)),
                    int(r2_data.get("prompt_tokens", 0)),
                    int(r2_data.get("output_tokens", 0)),
                    int(r2_data.get("total_tokens", 0)),
                    json.dumps(r2_data.get("models") or {}, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            conn.close()


def read_quota_entry(day: str, scope: str = "server") -> dict[str, Any]:
    hydrate_quota_from_r2_if_empty(day, scope)
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT requests, prompt_tokens, output_tokens, total_tokens, models_json "
                "FROM gemini_quota WHERE day = ? AND scope = ?",
                (day, scope),
            ).fetchone()
            if row is None:
                return {
                    "requests": 0,
                    "prompt_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "models": {},
                }
            return {
                "requests": int(row["requests"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "output_tokens": int(row["output_tokens"]),
                "total_tokens": int(row["total_tokens"]),
                "models": json.loads(row["models_json"] or "{}"),
            }
        finally:
            conn.close()


def atomic_increment_quota(
    day: str,
    scope: str,
    prompt_tokens: int,
    output_tokens: int,
    total_tokens: int,
    model: str = "",
) -> dict[str, Any]:
    real_total = total_tokens if total_tokens > 0 else (max(0, prompt_tokens) + max(0, output_tokens))
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT requests, prompt_tokens, output_tokens, total_tokens, models_json "
                "FROM gemini_quota WHERE day = ? AND scope = ?",
                (day, scope),
            ).fetchone()
            if row is None:
                reqs = 1
                p_tok = max(0, prompt_tokens)
                o_tok = max(0, output_tokens)
                t_tok = max(0, real_total)
                models_map: dict[str, int] = {model: 1} if model else {}
                conn.execute(
                    """
                    INSERT INTO gemini_quota
                    (day, scope, requests, prompt_tokens, output_tokens, total_tokens, models_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (day, scope, reqs, p_tok, o_tok, t_tok, json.dumps(models_map, ensure_ascii=False), time.time()),
                )
            else:
                reqs = int(row["requests"]) + 1
                p_tok = int(row["prompt_tokens"]) + max(0, prompt_tokens)
                o_tok = int(row["output_tokens"]) + max(0, output_tokens)
                t_tok = int(row["total_tokens"]) + max(0, real_total)
                models_map = json.loads(row["models_json"] or "{}")
                if model:
                    models_map[model] = int(models_map.get(model, 0)) + 1
                conn.execute(
                    """
                    UPDATE gemini_quota
                    SET requests=?, prompt_tokens=?, output_tokens=?, total_tokens=?, models_json=?, updated_at=?
                    WHERE day=? AND scope=?
                    """,
                    (reqs, p_tok, o_tok, t_tok, json.dumps(models_map, ensure_ascii=False), time.time(), day, scope),
                )
            conn.execute("COMMIT")
            snapshot = {
                "requests": reqs,
                "prompt_tokens": p_tok,
                "output_tokens": o_tok,
                "total_tokens": t_tok,
                "models": models_map,
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    if scope == "server":
        sync_json_state_to_r2(f"gemini_quota_{day}", snapshot)
    return snapshot


# ---------- Trabajos persistentes ----------

def upsert_job_record(job: dict[str, Any]) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            now = time.time()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO jobs
                (job_id, owner_id, video_id, mode, source_type, status, cached,
                 progress_percent, progress_message, live_summary, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status=excluded.status,
                    cached=excluded.cached,
                    progress_percent=excluded.progress_percent,
                    progress_message=excluded.progress_message,
                    live_summary=excluded.live_summary,
                    updated_at=excluded.updated_at
                """,
                (
                    str(job["job_id"]),
                    str(job.get("owner_id", "")),
                    str(job["video_id"]),
                    str(job.get("mode", "both")),
                    str(job.get("source_type", "youtube")),
                    str(job["status"]),
                    1 if job.get("cached") else 0,
                    int(job.get("progress_percent", 0)),
                    str(job.get("progress_message", "")),
                    str(job.get("live_summary", "")),
                    float(job.get("created_at", now)),
                    now,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            conn.close()


def get_job_record(job_id: str) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            return {
                "job_id": row["job_id"],
                "owner_id": row["owner_id"],
                "video_id": row["video_id"],
                "mode": row["mode"],
                "source_type": row["source_type"],
                "status": row["status"],
                "cached": bool(row["cached"]),
                "progress_percent": int(row["progress_percent"]),
                "progress_message": row["progress_message"],
                "live_summary": row["live_summary"],
                "created_at": float(row["created_at"]),
            }
        finally:
            conn.close()


def mark_interrupted_jobs_on_startup() -> int:
    """Si el servidor se reinició mientras había trabajos activos, los marca como fallidos recuperables."""
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE jobs
                SET status='failed',
                    progress_message='El servidor se reinició durante el proceso. Puedes reintentar.',
                    updated_at=?
                WHERE status IN ('queued', 'processing')
                """,
                (time.time(),),
            )
            conn.execute("COMMIT")
            return cur.rowcount
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return 0
        finally:
            conn.close()


# ---------- Propiedad de paquetes privados (videos locales) ----------

def register_package_owner(video_id: str, owner_id: str, source_type: str = "local") -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR REPLACE INTO package_owners (video_id, owner_id, source_type, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (video_id, owner_id, source_type, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            conn.close()


def get_package_owner(video_id: str) -> str | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT owner_id FROM package_owners WHERE video_id = ?",
                (video_id,),
            ).fetchone()
            return str(row["owner_id"]) if row else None
        finally:
            conn.close()


# ---------- Credenciales verificables y revocables por instalación ----------

def create_client_credential(client_id: str, secret_hash: str, ip_hash: str = "") -> None:
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO client_credentials (client_id, secret_hash, ip_hash, revoked, created_at, last_seen_at)
                VALUES (?, ?, ?, 0, ?, ?)
                """,
                (client_id, secret_hash, ip_hash, now, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()


def get_client_credential(client_id: str) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT client_id, secret_hash, ip_hash, revoked, created_at, last_seen_at "
                "FROM client_credentials WHERE client_id = ?",
                (client_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "client_id": str(row["client_id"]),
                "secret_hash": str(row["secret_hash"]),
                "ip_hash": str(row["ip_hash"]),
                "revoked": bool(row["revoked"]),
                "created_at": float(row["created_at"]),
                "last_seen_at": float(row["last_seen_at"]),
            }
        finally:
            conn.close()


def touch_client_last_seen(client_id: str) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE client_credentials SET last_seen_at = ? WHERE client_id = ?",
                (time.time(), client_id),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            conn.close()


def revoke_client_credential(client_id: str) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE client_credentials SET revoked = 1 WHERE client_id = ?",
                (client_id,),
            )
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return False
        finally:
            conn.close()


# ---------- Catálogo comunitario persistente (SQLite + respaldo R2) ----------

def upsert_catalog_entry(entry: dict[str, Any]) -> None:
    video_id = str(entry.get("video_id") or "").strip()
    source_type = str(entry.get("source_type") or "youtube").strip()
    if not video_id or video_id.startswith("local_") or source_type == "local":
        return
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO catalog_entries
                (video_id, namespace, source_type, title, summary, duration_sec, mode, tracks_json, total_size_bytes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    namespace=excluded.namespace,
                    source_type=excluded.source_type,
                    title=excluded.title,
                    summary=excluded.summary,
                    duration_sec=excluded.duration_sec,
                    mode=excluded.mode,
                    tracks_json=excluded.tracks_json,
                    total_size_bytes=excluded.total_size_bytes,
                    created_at=COALESCE(excluded.created_at, catalog_entries.created_at),
                    updated_at=excluded.updated_at
                """,
                (
                    video_id,
                    str(entry.get("namespace") or "youtube"),
                    source_type,
                    str(entry.get("title") or video_id),
                    str(entry.get("summary") or ""),
                    float(entry.get("duration_sec") or 0.0),
                    str(entry.get("mode") or "both"),
                    json.dumps(list(entry.get("tracks") or []), ensure_ascii=False),
                    int(entry.get("total_size_bytes") or 0),
                    entry.get("created_at"),
                    float(entry.get("updated_at") or now),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            conn.close()


def list_catalog_entries() -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT video_id, namespace, source_type, title, summary, duration_sec, mode,
                       tracks_json, total_size_bytes, created_at, updated_at
                FROM catalog_entries
                WHERE source_type != 'local' AND video_id NOT LIKE 'local_%'
                ORDER BY updated_at DESC
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "video_id": str(r["video_id"]),
                        "namespace": str(r["namespace"] or "youtube"),
                        "source_type": str(r["source_type"] or "youtube"),
                        "title": str(r["title"] or r["video_id"]),
                        "summary": str(r["summary"] or ""),
                        "duration_sec": float(r["duration_sec"] or 0.0),
                        "mode": str(r["mode"] or "both"),
                        "tracks": json.loads(r["tracks_json"] or "[]"),
                        "total_size_bytes": int(r["total_size_bytes"] or 0),
                        "created_at": r["created_at"],
                        "updated_at": float(r["updated_at"] or 0.0),
                    }
                )
            return out
        finally:
            conn.close()
