FROM python:3.11-slim

WORKDIR /app

# Set timezone and install system packages (ffmpeg, curl, tzdata)
ENV TZ=Asia/Singapore
ENV PYTHONUNBUFFERED=1
ENV STORAGE_DIR=/app/data

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY static/ ./static/
COPY seed_data/ ./seed_data/

# Persistent data directories
RUN mkdir -p /app/data/audio /app/data/episodes /app/data/cache

# Default backend listener port; TECHPULSE_LISTEN_PORT selects the runtime listener
EXPOSE 8000

# Loopback HTTP healthcheck bound to validated TECHPULSE_LISTEN_PORT
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "src.settings", "healthcheck"]

CMD ["python", "-m", "src.settings", "serve"]