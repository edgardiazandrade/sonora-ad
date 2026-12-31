"""Sincronización opcional de caché comunitaria (manifest.json) con Cloudflare R2 (10 GB gratis, $0 egresos)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _get_r2_client() -> tuple[Any, str] | None:
    endpoint = (os.getenv("R2_ENDPOINT_URL") or "").strip()
    key_id = (os.getenv("R2_ACCESS_KEY_ID") or "").strip()
    secret = (os.getenv("R2_SECRET_ACCESS_KEY") or "").strip()
    bucket = (os.getenv("R2_BUCKET") or "").strip()
    if not (endpoint and key_id and secret and bucket):
        return None
    try:
        import boto3
    except ImportError:
        return None
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=key_id,
        aws_secret_access_key=secret,
        region_name="auto",
    )
    return client, bucket


def sync_manifest_to_r2(video_id: str, manifest_path: Path) -> bool:
    """Sube manifest.json a Cloudflare R2 para que la caché comunitaria sea permanente."""
    if not manifest_path.exists():
        return False
    cfg = _get_r2_client()
    if cfg is None:
        return False
    client, bucket = cfg
    try:
        key = f"youtube/{video_id}/manifest.json"
        client.upload_file(str(manifest_path), bucket, key, ExtraArgs={"ContentType": "application/json"})
        print(f"[R2] Caché persistente sincronizada: s3://{bucket}/{key}")
        return True
    except Exception as exc:
        print(f"[R2] Aviso: no se pudo subir {video_id} a R2 ({type(exc).__name__}).")
        return False


def restore_manifest_from_r2(video_id: str, target_dir: Path) -> Path | None:
    """Si el contenedor se reinició, recupera manifest.json desde Cloudflare R2 al instante."""
    cfg = _get_r2_client()
    if cfg is None:
        return None
    client, bucket = cfg
    key = f"youtube/{video_id}/manifest.json"
    out_path = target_dir / "manifest.json"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        client.download_file(bucket, key, str(out_path))
        if out_path.exists() and out_path.stat().st_size > 20:
            print(f"[R2] Caché restaurada desde la nube: {key}")
            return out_path
    except Exception:
        out_path.unlink(missing_ok=True)
    return None


def sync_json_state_to_r2(state_key: str, payload: dict[str, Any]) -> bool:
    """Respalda estado JSON (ej. cuotas diarias) en Cloudflare R2 para persistir entre reinicios de Render."""
    import json

    cfg = _get_r2_client()
    if cfg is None:
        return False
    client, bucket = cfg
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        client.put_object(
            Bucket=bucket,
            Key=f"state/{state_key}.json",
            Body=body,
            ContentType="application/json",
        )
        return True
    except Exception:
        return False


def load_json_state_from_r2(state_key: str) -> dict[str, Any] | None:
    """Recupera estado JSON desde Cloudflare R2 si el disco local se reinició."""
    return get_r2_json(f"state/{state_key}.json")


def is_r2_configured() -> bool:
    """Indica si las credenciales R2 están presentes en el entorno (sin exponer valores)."""
    return _get_r2_client() is not None


def put_r2_json(key: str, payload: dict[str, Any]) -> bool:
    """Escribe un objeto JSON en R2 de forma segura y registra errores sin exponer credenciales."""
    import json

    cfg = _get_r2_client()
    if cfg is None:
        return False
    client, bucket = cfg
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
        )
        return True
    except Exception as exc:
        print(f"[R2] Error al escribir {key} ({type(exc).__name__}).")
        return False


class R2CorruptJsonError(ValueError):
    """Indica que el objeto JSON existente en R2 está corrupto o malformado (no es un error de red)."""


def get_r2_json(key: str) -> dict[str, Any] | None:
    """
    Lee un objeto JSON desde R2:
    - Devuelve None si el objeto no existe (NoSuchKey / 404).
    - Lanza R2CorruptJsonError si el contenido existe pero el JSON está corrupto.
    - Lanza RuntimeError ante errores temporales de red o servicio.
    """
    import json

    cfg = _get_r2_client()
    if cfg is None:
        return None
    client, bucket = cfg
    try:
        obj = client.get_object(Bucket=bucket, Key=key)
        raw = obj["Body"].read().decode("utf-8", errors="replace")
    except Exception as exc:
        err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", "")) if hasattr(exc, "response") else ""
        if err_code in ("NoSuchKey", "404", "NotFound") or "NoSuchKey" in str(exc):
            return None
        print(f"[R2] Error temporal al leer {key} ({type(exc).__name__}).")
        raise RuntimeError(f"Error temporal de lectura en R2 ({type(exc).__name__})") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"[R2] JSON corrupto detectado en {key}.")
        raise R2CorruptJsonError(f"JSON corrupto en {key}") from exc

    if not isinstance(data, dict):
        print(f"[R2] Estructura JSON inválida en {key} (se esperaba objeto).")
        raise R2CorruptJsonError(f"Estructura JSON inválida en {key}")
    return data


def iter_r2_keys(prefix: str, page_size: int = 1000):
    """Generador que recorre TODAS las páginas de list_objects_v2 en R2 sin límite artificial de 1,000 objetos."""
    cfg = _get_r2_client()
    if cfg is None:
        return
    client, bucket = cfg
    token: str | None = None
    step = max(1, min(1000, int(page_size)))
    try:
        while True:
            kwargs: dict[str, Any] = {
                "Bucket": bucket,
                "Prefix": prefix,
                "MaxKeys": step,
            }
            if token:
                kwargs["ContinuationToken"] = token
            resp = client.list_objects_v2(**kwargs)
            for item in resp.get("Contents") or []:
                k = item.get("Key")
                if k:
                    yield str(k)
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
            if not token:
                break
    except Exception as exc:
        print(f"[R2] Error temporal al listar prefijo {prefix} ({type(exc).__name__}).")
        raise RuntimeError(f"Error temporal al listar R2 ({type(exc).__name__})") from exc


def list_r2_keys(prefix: str, max_keys: int | None = None) -> list[str]:
    """Lista claves existentes en R2 bajo un prefijo recorriendo todas las páginas (opcionalmente acotado)."""
    keys: list[str] = []
    for k in iter_r2_keys(prefix):
        keys.append(k)
        if max_keys is not None and len(keys) >= max_keys:
            break
    return keys
