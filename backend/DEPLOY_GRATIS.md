# Despliegue gratuito en la nube — Sonora AD Backend

URL pública oficial configurada por defecto en la app Android:
`https://sonora-ad.onrender.com`

## Opción 1: Render.com (Plan Free Docker — actual)
1. Conecta el repositorio `edgardiazandrade/sonora-ad` en [dashboard.render.com](https://dashboard.render.com).
2. Usa **Blueprint** (`backend/render.yaml`) o **Web Service → Docker** con:
   - **Root Directory:** `backend`
   - **Dockerfile Path:** `./Dockerfile`
   - **Health Check Path:** `/health`
3. Configura las variables de entorno en **Environment**:
   - `GEMINI_API_KEY` = tu clave gratuita de Google AI Studio.
   - `GEMINI_DAILY_MAX_TOKENS` = `800000`
   - `GEMINI_DAILY_MAX_REQUESTS` = `200`
   - `POT_PROVIDER_URL` = `http://127.0.0.1:4416`
   - `POT_PROVIDER_ENABLED` = `1`
   - `BGUTIL_MAX_OLD_SPACE_MB` = `192`
   - *(Opcional seguridad extra)* `SONORA_API_TOKEN` = token compartido si deseas restringir el servidor a un grupo cerrado.
4. **Persistencia (recomendado en Render Free):** como el disco local de Render Free es efímero al reiniciarse, configura las 4 variables de **Cloudflare R2** (`R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`) para respaldar tanto los `manifest.json` comunitarios como el contador de cuotas diarias (`state/gemini_quota_*.json`).

## Opción 2: Migración futura a VPS (Oracle Cloud / Hetzner / DigitalOcean)
1. Clona `edgardiazandrade/sonora-ad` en el VPS y entra a `backend/`.
2. Crea `backend/.env` con tus variables (`GEMINI_API_KEY`, etc.).
3. Ejecuta `docker compose up -d --build`.
   - `docker-compose.yml` levanta `bgutil-provider` (`2.0.2`) en una red interna aislada (sin exponer el puerto `4416`) y `sonora-backend` conectado a `http://bgutil-provider:4416`.
