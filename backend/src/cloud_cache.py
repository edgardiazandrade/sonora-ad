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
    import json

    cfg = _get_r2_client()
    if cfg is None:
        return None
    client, bucket = cfg
    try:
        obj = client.get_object(Bucket=bucket, Key=f"state/{state_key}.json")
        raw = obj["Body"].read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None
