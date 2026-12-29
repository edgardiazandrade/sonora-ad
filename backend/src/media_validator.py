"""Validación estricta de archivos multimedia subidos (extensión, MIME y magic bytes)."""

from __future__ import annotations

from pathlib import Path

ALLOWED_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".m4v",
        ".mov",
        ".mkv",
        ".webm",
        ".avi",
        ".ts",
        ".mp3",
        ".m4a",
        ".wav",
        ".ogg",
        ".opus",
    }
)

FORBIDDEN_MIME_PREFIXES: tuple[str, ...] = (
    "text/",
    "application/x-sh",
    "application/x-executable",
    "application/x-dosexec",
    "application/x-msdownload",
    "application/javascript",
    "application/x-python",
    "application/pdf",
    "application/zip",
    "application/x-rar",
    "application/vnd.android.package-archive",
    "application/msword",
    "application/vnd.openxmlformats-officedocument",
)

DANGEROUS_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"#!",           # Scripts shell / python
    b"MZ",           # Ejecutables PE / Windows EXE / DLL
    b"\x7fELF",      # Binarios ELF Linux
    b"%PDF-",        # Documentos PDF
    b"PK\x03\x04",   # ZIP / APK / DOCX / JAR
    b"<!DOCTYPE",    # HTML
    b"<!doctype",
    b"<html",
    b"<HTML",
    b"<script",
    b"<SCRIPT",
    b"<?xml",
    b"<?php",
)


def validate_upload_metadata(filename: str, content_type: str | None) -> tuple[bool, str]:
    """Valida extensión y Content-Type antes de recibir el cuerpo del archivo."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_MEDIA_EXTENSIONS:
        return (
            False,
            f"Extensión no permitida ('{ext or 'sin extensión'}'). Solo se aceptan archivos de video o audio.",
        )

    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime:
        if any(mime.startswith(bad) for bad in FORBIDDEN_MIME_PREFIXES):
            return False, f"Tipo MIME no permitido ('{mime}')."
        if not (mime.startswith("video/") or mime.startswith("audio/") or mime == "application/octet-stream"):
            return False, f"Tipo MIME inválido para multimedia ('{mime}')."

    return True, ""


def has_valid_media_magic_bytes(header: bytes) -> tuple[bool, str]:
    """Verifica que los primeros bytes correspondan a un contenedor multimedia válido y no a ejecutables/documentos."""
    if len(header) < 12:
        return False, "El archivo es demasiado pequeño para ser un archivo multimedia válido."

    stripped = header.lstrip()
    for bad in DANGEROUS_MAGIC_PREFIXES:
        if header.startswith(bad) or stripped.startswith(bad):
            return False, "Archivo rechazado: firma de ejecutable, script o documento no permitido."

    # ISO BMFF: MP4 / M4V / MOV / M4A ('ftyp' en offset 4..8)
    if header[4:8] == b"ftyp":
        return True, "isobmff"

    # Matroska / WebM (EBML header)
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return True, "matroska_webm"

    # RIFF (AVI / WAV)
    if header[:4] == b"RIFF" and header[8:12] in (b"AVI ", b"WAVE"):
        return True, "riff_media"

    # Ogg / Opus
    if header[:4] == b"OggS":
        return True, "ogg_opus"

    # MP3 (ID3 tag o frame sync MPEG)
    if header[:3] == b"ID3" or (header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
        return True, "mpeg_audio"

    # MPEG-TS (paquetes de 188 bytes iniciando con 0x47)
    if header[0] == 0x47 and (len(header) < 189 or header[188] == 0x47):
        return True, "mpeg_ts"

    return False, "Firma binaria no reconocida como archivo de video o audio válido."


def validate_uploaded_file_signature(file_path: Path) -> tuple[bool, str]:
    """Lee los primeros 256 bytes del archivo guardado y valida su firma multimedia."""
    try:
        with file_path.open("rb") as f:
            head = f.read(256)
    except Exception:
        return False, "No se pudo leer la cabecera del archivo subido."
    return has_valid_media_magic_bytes(head)
