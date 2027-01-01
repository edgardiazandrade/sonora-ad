# Stage 1: Imagen oficial fijada de bgutil-ytdlp-pot-provider 2.0.2 (Node 26 Bookworm)
FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2 AS bgutil_stage

# Stage 2: Backend Python + FFmpeg + QuickJS + runtime Node y servidor bgutil interno (127.0.0.1:4416)
# Debian Trixie incluye el paquete quickjs en sus repositorios oficiales.
FROM python:3.11-slim-trixie

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libatomic1 \
    quickjs \
    && qjs -e "if (1 + 1 !== 2) throw new Error('QuickJS smoke test failed')" \
    && rm -rf /var/lib/apt/lists/*

# Copiar Node.js moderno y servidor compilado de bgutil desde la imagen oficial verificada
COPY --from=bgutil_stage /usr/local/bin/node /usr/local/bin/node
COPY --from=bgutil_stage /app/build /opt/bgutil/build
COPY --from=bgutil_stage /app/node_modules /opt/bgutil/node_modules
COPY --from=bgutil_stage /app/package.json /opt/bgutil/package.json

# Usuario no-root (UID 1000)
RUN useradd -m -u 1000 user

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY main.py server.py supervisor.py ./
COPY src/ ./src/
COPY migrations/ ./migrations/

RUN mkdir -p cache_overlays/youtube work/server_jobs && \
    chown -R user:user /app /opt/bgutil

USER user

ENV HOME=/home/user
ENV PYTHONUNBUFFERED=1
ENV PYTHONUTF8=1
ENV PORT=7860
ENV POT_PROVIDER_URL=http://127.0.0.1:4416
ENV POT_PROVIDER_ENABLED=1
ENV BGUTIL_MAIN_JS=/opt/bgutil/build/main.js
ENV BGUTIL_MAX_OLD_SPACE_MB=128
ENV SONORA_LOW_MEMORY=1
ENV SONORA_MAX_QUEUE_SIZE=5
ENV SONORA_MAX_WHISPER_DURATION_SEC=300

# Solo se expone el puerto HTTP de la API; 4416 queda estrictamente interno en 127.0.0.1
EXPOSE 7860

CMD ["python", "supervisor.py"]
