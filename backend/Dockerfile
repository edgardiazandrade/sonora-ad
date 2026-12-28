FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    && rm -rf /var/lib/apt/lists/*

# Usuario no-root (UID 1000) requerido por Hugging Face Spaces
RUN useradd -m -u 1000 user

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY main.py server.py ./
COPY src/ ./src/

RUN mkdir -p cache_overlays/youtube work/server_jobs && \
    chown -R user:user /app

USER user

ENV HOME=/home/user
ENV PYTHONUNBUFFERED=1
ENV PYTHONUTF8=1
ENV PORT=7860

EXPOSE 7860

CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-7860}"]
