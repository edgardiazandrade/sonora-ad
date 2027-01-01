# SonorAD — Adaptador Cloudflare R2 (`R2ObjectStorageAdapter`) — Fase 3.5D

## 1. Arquitectura del Adaptador

`R2ObjectStorageAdapter` implementa el contrato existente `ObjectStorageAdapter` (`backend/src/durable_storage.py`) sobre la API S3-compatible de Cloudflare R2 (`signature_version="s3v4"`, `region="auto"`, `addressing_style="path"`).

Separación estricta de responsabilidades (conservada de la Fase 3.5C):
- **Objetos físicos** (proxies, checkpoints por generación, manifests, huellas `.sraf`): `ObjectStorageAdapter` (`LocalSimulatedObjectStorage` o `R2ObjectStorageAdapter`).
- **Referencias autoritativas de checkpoints y estado de trabajos**: `StateRepository`.
- **Leases y `fencing_token` monotónicos**: `LeaseCoordinator`.

Cloudflare R2 **no** es fuente de verdad de leases ni de validez de checkpoints.

## 2. Variables de Entorno

| Variable | Obligatoria en modo `r2` | Descripción |
|---|---|---|
| `SONORA_OBJECT_STORAGE_BACKEND` | Sí (`r2`) | Selector explícito (`local` por defecto, `r2` para R2). Nunca se activa R2 automáticamente solo por detectar claves. |
| `SONORA_R2_ACCOUNT_ID` | Si falta endpoint | Identificador de cuenta Cloudflare R2 (construye `https://<account_id>.r2.cloudflarestorage.com`). |
| `SONORA_R2_ENDPOINT_URL` | Si falta account_id | Endpoint HTTPS explícito de Cloudflare R2 (sin credenciales embebidas). |
| `SONORA_R2_ACCESS_KEY_ID` | Sí | Access Key ID de R2 (nunca registrado en logs ni excepciones). |
| `SONORA_R2_SECRET_ACCESS_KEY` | Sí | Secret Access Key de R2 (nunca registrado en logs ni excepciones). |
| `SONORA_R2_BUCKET` | Sí | Nombre del bucket de pruebas (sin fallback silencioso a otro bucket). |
| `SONORA_R2_REGION` | No | Región S3 (por defecto `auto`). |

### Ejemplo de configuración local de pruebas (sin secretos)

```bash
export SONORA_OBJECT_STORAGE_BACKEND=r2
export SONORA_R2_ACCOUNT_ID=<tu_account_id_de_pruebas>
export SONORA_R2_ACCESS_KEY_ID=<tu_access_key_de_pruebas>
export SONORA_R2_SECRET_ACCESS_KEY=<tu_secret_key_de_pruebas>
export SONORA_R2_BUCKET=<tu_bucket_de_pruebas>
export SONORA_R2_REGION=auto
export SONORA_R2_RUN_REAL_TESTS=1
```

## 3. Límites de Multipart y Comportamiento ante Interrupciones

- **Umbral predeterminado (`multipart_threshold_bytes`):** 16 MiB (configurable).
- **Tamaño de parte (`multipart_part_size_bytes`):** 8 MiB por defecto y mínimo obligatorio en modo real (memoria acotada a una parte en RAM).
- **Comportamiento por etapa ante interrupciones:**
  1. **Inicio de multipart (`CreateMultipartUpload`):** Se reintenta solo ante errores transitorios (`429`/`5xx`/red); no deja cargas abiertas.
  2. **Envío de una parte (`UploadPart`):** Se reintenta la parte fallida con backoff exponencial + jitter hasta `max_retries`; si agota reintentos o se cancela, se invoca `AbortMultipartUpload`.
  3. **Envío de varias partes:** Si falla la parte `k`, se aborta el `UploadId` completo mediante `AbortMultipartUpload` y se propaga el error tipado.
  4. **`CompleteMultipartUpload`:** Si falla por error no transitorio o agota reintentos, se ejecuta `AbortMultipartUpload` (mejor esfuerzo) y el objeto no se considera publicado.
  5. **Verificación posterior:** Tras completar el multipart, se valida `head_object` (tamaño exacto) y `verify_object_sha256_streaming` (SHA-256 real del contenido descargado por bloques). Nunca se asume que `CompleteMultipartUpload` implica integridad.

## 4. Política de Errores y Reintentos

- **Errores reintentables (con backoff exponencial + jitter, máximo `max_retries`):** `StorageTransientError` (`HTTP 429`, `500`, `502`, `503`, `504`, `SlowDown`, `Throttling`, `TimeoutError`, `ConnectionError`).
- **Errores NO reintentables (fallo inmediato):**
  - `StorageConfigurationError` (variables faltantes, endpoint inválido, `NoSuchBucket`, `boto3` ausente).
  - `StorageAuthenticationError` (`401`, `InvalidAccessKeyId`, `SignatureDoesNotMatch`, `ExpiredToken`).
  - `StoragePermissionError` (`403`, `AccessDenied`).
  - `StorageNotFoundError` (`404`, `NoSuchKey` — convertido a `None` en `get_bytes`/`get_json`/`head_object`).
  - `StorageIntegrityError` / `CorruptStoredObjectError` (JSON inválido, mismatch SHA-256, intento de sobrescribir checkpoint inmutable).

## 5. Política de Integridad y Objetos Huérfanos

- `ETag` en R2/S3 (MD5 o hash de partes multipart) **nunca** se copia ni se confunde con `SHA-256`.
- `put_bytes` y `put_file_streaming` calculan el SHA-256 real por streaming y lo almacenan en metadata (`sonora-sha256`).
- `verify_object_sha256_streaming` recalcula SHA-256 leyendo el flujo real de bytes desde R2 y cierra siempre `Body.close()`.
- Los checkpoints siguen la convención inmutable `jobs/{job_id}/blocks/{block_id}_g{fencing_token}.json`. Un objeto físico sin registro autoritativo en `StateRepository` permanece como objeto huérfano y es ignorado por `load_valid_completed_blocks()`.

## 6. Política de Retención

Se respeta `RetentionPolicy` (`backend/src/durable_storage.py`):
- Proxies temporales: elegibles tras TTL solo en estados terminales (`RECOVERABLE` protegido).
- Checkpoints: retenidos durante recuperación y limpieza controlada en estados terminales.
- Manifests definitivos (`manifests/{work_id}/manifest.json`) y huellas `.sraf` (`fingerprints/...`): permanentes, nunca eliminados por limpieza automática.
- No existe limpieza global de bucket.

## 7. Ejecución de Pruebas y Limpieza de Prefijo Temporal

```powershell
# Suite completa (modo local + mocks R2, sin credenciales externas)
.\backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -p "test_*.py" -v

# Pruebas reales aisladas contra bucket de pruebas R2 (solo con credenciales explícitas)
# Usa prefijo exclusivo: sonorad-phase35d-tests/<execution_id>/
# Al finalizar elimina cada clave creada dentro de ese prefijo y verifica list_keys("") == [].
```

## 8. Limitaciones frente a PostgreSQL y Render

- `R2ObjectStorageAdapter` resuelve la persistencia remota de objetos binarios/JSON, pero **no** sustituye la coordinación transaccional de `PostgresStateRepository` ni `PostgresLeaseCoordinator` (Fases 3.5E–3.5F).
- En esta fase no se integran transacciones distribuidas entre R2 y SQLite ni se despliega en Render.
