FROM python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf

WORKDIR /app

# Set timezone and install system packages (ffmpeg, tzdata)
ENV TZ=Asia/Singapore
ENV PYTHONUNBUFFERED=1
ENV STORAGE_DIR=/app/data

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade setuptools \
    && pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY static/ ./static/
COPY seed_data/ ./seed_data/

# Non-root runtime user and persistent data directories (keep app code root-owned)
RUN groupadd -g 1000 app && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin app \
    && mkdir -p /app/data/audio /app/data/episodes /app/data/cache \
    && chown -R app:app /app/data

USER app

# Default backend listener port; TECHPULSE_LISTEN_PORT selects the runtime listener
EXPOSE 8000

# Loopback HTTP healthcheck bound to validated TECHPULSE_LISTEN_PORT
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "src.settings", "healthcheck"]

CMD ["python", "-m", "src.settings", "serve"]