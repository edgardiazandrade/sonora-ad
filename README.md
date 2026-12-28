# AudioDub AD (Proyecto Completo: App Android + Backend Independiente)

Todo el proyecto de la app Android vive aislado dentro de esta carpeta (sin cruzar archivos con tu proyecto de Windows `anime-dub-ad`):

- `app/`: Aplicación Android nativa (Kotlin + Jetpack Compose + Media3 + YouTube IFrame Player), **100% TalkBack** y con **TTS ilimitado del dispositivo**.
- `backend/`: Servidor ligero en Python (FastAPI) con caché comunitaria de `manifest.json` y candado diario de capa gratuita para Gemini.

## Cómo usar hoy en tu teléfono Android
1. Entra a `backend/` y ejecuta **`INICIAR_SERVIDOR.bat`** (la primera vez creará automáticamente su propio `.venv` e instalará dependencias; también te mostrará en pantalla la IP de tu Wi-Fi).
2. Instala **`app/build/outputs/apk/debug/app-debug.apk`** en tu teléfono Android (conectado al mismo Wi-Fi).
3. En la app, abre **Ajustes** y escribe `http://TU_IP_LOCAL:8000`.
4. Pega o comparte un enlace de YouTube, pulsa **Buscar o generar AD/Doblaje gratis (servidor)** y reproduce usando **TTS Teléfono (Doblaje + AD)** o **TTS Teléfono (Solo AD)** sin límites ni tarjetas.
