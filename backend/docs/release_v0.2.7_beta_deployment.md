# SonorAD v0.2.7-beta — Guía de Despliegue Controlado en Render y Reversión

> **Estado:** Preparado en la rama `integration/v0.2.7-beta`. **NO** fusionar a `main` hasta completar la revisión de Render, variables de entorno y respaldo previo (Punto de Control Sección 17).

---

## 1. Inventario de variables para Render (`sonora-ad`)

> Ningún secreto debe guardarse en Git, en este documento ni en la APK.

| Variable | Clasificación | Secreta | Valor recomendado / Formato | Notas |
| :--- | :--- | :---: | :--- | :--- |
| `PORT` | Obligatoria · Existente | No | `10000` | Puerto HTTP expuesto por Render |
| `SONORA_LOW_MEMORY` | Obligatoria · Existente | No | `1` | Activa `-threads 1 -filter_threads 1 -threads:v 1` (`0acb7f2`) |
| `SONORA_MAX_QUEUE_SIZE` | Obligatoria · Existente | No | `5` | Cola acotada para plan Free 512 MiB |
| `SONORA_MAX_UPLOAD_MB` | Obligatoria · Existente | No | `150` | Aplicado al archivo recibido (proxy 480p ≈ 35.8 MB para 24 min) |
| `SONORA_JOB_TIMEOUT_SEC` | Obligatoria · Existente | No | `900` | Timeout máximo por trabajo |
| `SONORA_MAX_WHISPER_DURATION_SEC` | Opcional · Existente | No | `300` | Límite Whisper local |
| `SONORA_TRUST_PROXY_HOPS` | Obligatoria · Existente | No | `1` | Proxy de Render para IP real |
| `SONORA_ALLOW_LEGACY_PUBLIC_JOBS` | Obligatoria · Existente | No | `0` | Deshabilita trabajos anónimos heredados |
| `BGUTIL_MAX_OLD_SPACE_MB` | Obligatoria · Existente | No | `128` | Tope heap Node.js/BGUtil |
| `POT_PROVIDER_ENABLED` | Obligatoria · Existente | No | `1` | Habilita proveedor PO token local |
| `POT_PROVIDER_URL` | Obligatoria · Existente | No | `http://127.0.0.1:4416` | Interno del contenedor |
| `GEMINI_API_KEY` | Obligatoria · Existente | **Sí** | *(gestionada en Render)* | Clave Gemini del servidor |
| `GEMINI_DAILY_MAX_TOKENS` | Obligatoria · Existente | No | `800000` | Tope diario de tokens |
| `GEMINI_DAILY_MAX_REQUESTS` | Obligatoria · Existente | No | `200` | Tope diario de solicitudes |
| `YOUTUBE_API_KEY` | Opcional · Existente | **Sí** | *(gestionada en Render)* | Metadatos YouTube Data API v3 |
| `SONORA_ADMIN_TOKEN` | Opcional · Existente | **Sí** | *(gestionada en Render)* | Revocación `/admin/clients/{id}/revoke` |
| `SONORA_STATE_BACKEND` | Obligatoria · Nueva | No | `local` *(inicial)* / `postgres` *(durable)* | Sin fallback silencioso |
| `SONORA_POSTGRES_DSN` | Exclusiva PostgreSQL · Nueva | **Sí** | `postgresql://...` | Obligatoria solo si `SONORA_STATE_BACKEND=postgres` |
| `SONORA_CREDENTIAL_PEPPER` | Exclusiva PostgreSQL · Nueva | **Sí** | `>= 32 chars aleatorios` | Obligatoria solo si `SONORA_STATE_BACKEND=postgres` |
| `SONORA_POSTGRES_POOL_MAX` | Opcional PostgreSQL · Nueva | No | `5` | Máximo por instancia (`PostgresConnectionManager`) |
| `SONORA_OBJECT_STORAGE_BACKEND` | Obligatoria · Nueva | No | `local` *(inicial)* / `r2` *(durable)* | Sin fallback silencioso |
| `SONORA_R2_ACCOUNT_ID` | Exclusiva R2 durable · Nueva | No | `<32 hex chars>` | Opcional si se usa `SONORA_R2_ENDPOINT_URL` |
| `SONORA_R2_ENDPOINT_URL` | Exclusiva R2 durable · Nueva | No | `https://<acct>.r2.cloudflarestorage.com` | Obligatoria si falta `SONORA_R2_ACCOUNT_ID` |
| `SONORA_R2_ACCESS_KEY_ID` | Exclusiva R2 durable · Nueva | **Sí** | *(gestionada en Render)* | Credencial dedicada para almacenamiento durable |
| `SONORA_R2_SECRET_ACCESS_KEY` | Exclusiva R2 durable · Nueva | **Sí** | *(gestionada en Render)* | Credencial dedicada para almacenamiento durable |
| `SONORA_R2_BUCKET` | Exclusiva R2 durable · Nueva | No | *(bucket durable)* | NO confundir con `R2_BUCKET` del catálogo heredado |
| `SONORA_R2_REGION` | Opcional R2 durable · Nueva | No | `auto` | Región S3-compatible de Cloudflare R2 |
| `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | Existentes (catálogo heredado) | **Sí** *(keys)* | *(preservar sin tocar)* | Usadas por `cloud_cache.py` (`sonora-ad-cache`) |

**Health check:** `/health` (HTTP 200; no expone secretos ni telemetría sensible).

---

## 2. Compatibilidad Android y transición SQLite → PostgreSQL

- **Datos locales en Android (intactos):** la APK mantiene `applicationId = "com.animedubad.player"`, firma compatible (`5e5e3a0d...`) y `versionCode = 10` (`0.2.7-beta`). Conserva biblioteca descargada, voces, preferencias, vinculaciones SAF e índices `.sraf`.
- **Credenciales de instalación (`X-Client-Id` / `Authorization: Bearer`):**
  - Mientras `SONORA_STATE_BACKEND=local`, el comportamiento coincide con la versión anterior.
  - Al activar `SONORA_STATE_BACKEND=postgres` sobre una BD nueva, los `client_id` registrados previamente en SQLite efímero no existirán hasta migración o re-registro. El cliente Android re-registra su instalación de forma automática y segura cuando el backend responde `401` sin poder apropiarse de trabajos de otros usuarios.

---

## 3. Procedimiento de reversión (rollback)

1. **Rollback inmediato de backend en Render:**
   - Si falla con `SONORA_STATE_BACKEND=postgres` o `r2`, volver a `SONORA_STATE_BACKEND=local` y `SONORA_OBJECT_STORAGE_BACKEND=local`, o hacer **Rollback** en el panel de Render al despliegue anterior (`2e492645fe0ae2652f1d681fdc1ffb7fa652e31e`).
2. **Rollback en Git:**
   - La rama `main` permanece respaldada en `backup/pre-v0.2.7-beta` y el tag `pre-v0.2.7-beta` (`020d9bd62467cf24dddb123c5b92bff325a0946e`), además de `backup/pre-bgutil` / `pre-bgutil` (`52d02b9095ec6239037b99d3b0f2366bd0518ba0`).
3. **Rollback de APK:**
   - Mantener publicada la release anterior `v0.2.6-beta` (`versionCode = 9`).
