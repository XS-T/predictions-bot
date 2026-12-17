FROM python:3.12-slim

LABEL org.opencontainers.image.title="predictions-bot" \
      org.opencontainers.image.description="Crypto trading bot for Alpaca that learns from its own data and from the CPTB and PCBP bots"

ARG APP_VERSION=dev
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2 \
    HOST=0.0.0.0 PORT=8000 DATA_DIR=/data BACKUP_DIR=/backups APP_VERSION=${APP_VERSION}

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Run as an unprivileged user with uid 900 — the same uid PCBP runs as, because PCBP saves its model files readable
# only by their owner. CPTB's files are readable by anyone, so both advisors can be read without extra rights.
# A named volume mounted at /data inherits this ownership on first use. /advisors/* are read-only mounts.
RUN useradd --uid 900 --create-home bot && mkdir -p /data /backups /advisors/cptb /advisors/pcbp && chown -R bot:bot /data /backups /app
USER bot

VOLUME /data /backups
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "app.main"]
