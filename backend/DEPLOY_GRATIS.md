# Despliegue gratuito 24/7 en la nube ($0)

Para que **AudioDub AD** funcione desde cualquier lugar sin dejar tu PC prendida, puedes subir la carpeta `backend/` gratis usando el `Dockerfile` incluido.

## Opción 1: Hugging Face Spaces (Recomendada, 100% gratis sin tarjeta)
1. Crea una cuenta gratuita en [huggingface.co](https://huggingface.co) y crea un **New Space**.
2. Elige **SDK: Docker (Blank)** y hardware **CPU basic (Free)**.
3. Sube el contenido de esta carpeta `backend/` (`Dockerfile`, `requirements.txt`, `server.py`, `main.py` y la carpeta `src/`). **No subas tu archivo `.env`**.
4. Ve a **Settings → Variables and secrets → New secret** y agrega:
   - `GEMINI_API_KEY` = tu clave gratuita de Google AI Studio.
   - `GEMINI_DAILY_MAX_TOKENS` = `800000`
   - `GEMINI_DAILY_MAX_REQUESTS` = `200`
5. Espera ~2 minutos a que construya el contenedor. Tu URL pública será algo como:
   `https://TU_USUARIO-audiodub-ad.hf.space`
6. En la app Android (**Ajustes → URL del servidor**), pega esa URL y guarda.

## Opción 2: Render.com (Plan gratuito)
1. Sube la carpeta `backend/` a un repositorio privado en GitHub (sin `.env`).
2. En [render.com](https://render.com), elige **New → Blueprint** y selecciona tu repo (`render.yaml` se detecta automáticamente).
3. Agrega tu `GEMINI_API_KEY` en **Environment Variables**.
4. Copia la URL `https://audiodub-ad-backend.onrender.com` en **Ajustes → URL del servidor** de la app Android.
