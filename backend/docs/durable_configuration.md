# SonorAD — Configuración Durable del Backend (Fase 3.5I)

> **Importante:** Este documento describe exclusivamente la configuración soportada por el código local del backend. **NO** modifica Render, PostgreSQL remoto ni Cloudflare R2. Activar PostgreSQL y R2 en Render requiere una operación posterior, independiente y expresamente autorizada.

---

## 1. Selección explícita de backends (sin fallback silencioso)

El backend **nunca** activa PostgreSQL ni Cloudflare R2 de forma implícita por detectar variables sueltas (`DATABASE_URL`, `SONORA_R2_*`, etc.). La selección es siempre explícita:

| Variable | Valores permitidos | Predeterminado | Obligatoria | Comportamiento si valor inválido o falta dependencia |
| :--- | :--- | :--- | :--- | :--- |
| `SONORA_STATE_BACKEND` | `local`, `postgres` | `local` | Opcional | Falla explícitamente con `StateRepositoryConfigurationError` (sin fallback silencioso a SQLite) |
| `SONORA_OBJECT_STORAGE_BACKEND` | `local`, `r2` | `local` | Opcional | Falla explícitamente con `StorageConfigurationError` (sin fallback silencioso a disco local) |

---

## 2. Variables de Estado — PostgreSQL (`SONORA_STATE_BACKEND=postgres`)

| Variable | Obligatoria cuando | Secreto | Valores / Formato | Comportamiento si falta o es inválida |
| :--- | :--- | :---: | :--- | :--- |
| `SONORA_POSTGRES_DSN` | `SONORA_STATE_BACKEND=postgres` | **Sí** | `postgresql://...` o `postgres://...` con host válido | Falla al arrancar (`StateRepositoryConfigurationError`) |
| `SONORA_CREDENTIAL_PEPPER` *(alias legacy: `SONORA_AUTH_PEPPER`)* | `SONORA_STATE_BACKEND=postgres` | **Sí** | Cadena aleatoria `>= 8` caracteres (recomendado `>= 32`) | Falla al arrancar (`StateRepositoryConfigurationError`); no se permite modo PostgreSQL sin pepper |
| `SONORA_POSTGRES_POOL_MIN` | Opcional | No | Entero `>= 1` (predeterminado: `1`) | Falla si no es entero |
| `SONORA_POSTGRES_POOL_MAX` | Opcional | No | Entero `>= pool_min` (predeterminado: `5`) | Falla si no es entero. Límite máximo de conexiones simultáneas por proceso (`PostgresConnectionManager`) |
| `SONORA_POSTGRES_CONNECT_TIMEOUT` | Opcional | No | Segundos, entero `>= 1` (predeterminado: `10`) | Falla si no es entero |
| `SONORA_POSTGRES_STATEMENT_TIMEOUT` | Opcional | No | Milisegundos, entero `>= 500` (predeterminado: `15000`) | Falla si no es entero |

### Gestión de conexiones y migraciones
- **Conexiones por instancia:** `PostgresStateRepository` y `PostgresLeaseCoordinator` comparten un único `PostgresConnectionManager` por proceso acotado a `SONORA_POSTGRES_POOL_MAX` (predeterminado `5`). Con `N` instancias independientes, el máximo teórico es `N * SONORA_POSTGRES_POOL_MAX`.
- **Migraciones concurrente-seguras:** `PostgresStateRepository.apply_migrations()` adquiere `pg_advisory_xact_lock(730918452019374611)` antes de leer `schema_migrations`, aplica solo migraciones pendientes en orden (`backend/migrations/postgres/*.sql`) y libera el bloqueo automáticamente al confirmar o revertir la transacción.

---

## 3. Variables de Almacenamiento de Objetos — Cloudflare R2 (`SONORA_OBJECT_STORAGE_BACKEND=r2`)

| Variable | Obligatoria cuando | Secreto | Valores / Formato | Comportamiento si falta o es inválida |
| :--- | :--- | :---: | :--- | :--- |
| `SONORA_R2_ACCOUNT_ID` | `SONORA_OBJECT_STORAGE_BACKEND=r2` (si no se define `SONORA_R2_ENDPOINT_URL`) | No | `[a-zA-Z0-9_-]{8,64}` | Construye `https://<account_id>.r2.cloudflarestorage.com`; falla si faltan ambos |
| `SONORA_R2_ENDPOINT_URL` | `SONORA_OBJECT_STORAGE_BACKEND=r2` (si no se define `SONORA_R2_ACCOUNT_ID`) | No | URL `https://...` sin credenciales embebidas | Falla (`StorageConfigurationError`) si no es HTTPS o trae usuario/contraseña |
| `SONORA_R2_ACCESS_KEY_ID` | `SONORA_OBJECT_STORAGE_BACKEND=r2` | **Sí** | Access Key ID de token R2 | Falla (`StorageConfigurationError`) |
| `SONORA_R2_SECRET_ACCESS_KEY` | `SONORA_OBJECT_STORAGE_BACKEND=r2` | **Sí** | Secret Access Key de token R2 | Falla (`StorageConfigurationError`) |
| `SONORA_R2_BUCKET` | `SONORA_OBJECT_STORAGE_BACKEND=r2` | No | Nombre de bucket S3 válido (`[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]`) | Falla (`StorageConfigurationError`) |
| `SONORA_R2_REGION` | Opcional | No | Predeterminado: `auto` | Usa `auto` |

> **Nota sobre caché comunitaria heredada (`cloud_cache.py`):** La sincronización de catálogo comunitario heredada lee `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` y `R2_BUCKET` (ya declaradas en `backend/render.yaml` con `sync: false`). Mantener buckets o prefijos separados entre entorno de pruebas y producción.

---

## 4. Variables de Cuotas, Límites de Carga y Operación

| Variable | Predeterminado | Rango / Uso | Secreto |
| :--- | :--- | :--- | :---: |
| `GEMINI_API_KEY` | *(ninguno)* | Clave API Gemini del servidor | **Sí** |
| `GEMINI_DAILY_MAX_TOKENS` | `800000` | Tope diario de tokens Gemini (compartido en PostgreSQL cuando `SONORA_STATE_BACKEND=postgres`) | No |
| `GEMINI_DAILY_MAX_REQUESTS` | `200` | Tope diario de solicitudes Gemini | No |
| `SONORA_MAX_UPLOAD_MB` | `150` | Límite máximo de carga HTTP en `POST /jobs/upload` (rango `1..1024`) | No |
| `SONORA_MAX_QUEUE_SIZE` | `5` | Trabajos concurrentes/en cola por instancia | No |
| `SONORA_JOB_TIMEOUT_SEC` | `900` | Timeout máximo por trabajo | No |
| `SONORA_DURABLE_STORE_DIR` | `backend/durable_store_sim` | Ruta local cuando `SONORA_OBJECT_STORAGE_BACKEND=local` | No |
| `SONORA_ADMIN_TOKEN` | *(deshabilitado)* | Token requerido para `POST /admin/clients/{client_id}/revoke` | **Sí** |
| `SONORA_ALLOW_LEGACY_PUBLIC_JOBS` | `0` | `0` deshabilita trabajos anónimos heredados | No |
| `SONORA_TRUST_PROXY_HOPS` | `1` | Saltos de proxy confiables para extracción de IP | No |

---

## 5. Activación por modo

1. **Modo local (predeterminado, compatible con desarrollo y rollback):**
   - `SONORA_STATE_BACKEND=local` (o ausente)
   - `SONORA_OBJECT_STORAGE_BACKEND=local` (o ausente)
2. **Modo PostgreSQL + almacenamiento local simulado (validación intermedia):**
   - `SONORA_STATE_BACKEND=postgres`
   - `SONORA_POSTGRES_DSN=<secreto>`
   - `SONORA_CREDENTIAL_PEPPER=<secreto>`
   - `SONORA_OBJECT_STORAGE_BACKEND=local`
3. **Modo durable completo (PostgreSQL + Cloudflare R2 — solo tras validación real 3.5J y autorización de despliegue):**
   - `SONORA_STATE_BACKEND=postgres` + `SONORA_POSTGRES_DSN` + `SONORA_CREDENTIAL_PEPPER`
   - `SONORA_OBJECT_STORAGE_BACKEND=r2` + `SONORA_R2_BUCKET` + `SONORA_R2_ENDPOINT_URL`/`SONORA_R2_ACCOUNT_ID` + `SONORA_R2_ACCESS_KEY_ID` + `SONORA_R2_SECRET_ACCESS_KEY` + `SONORA_R2_REGION=auto`
