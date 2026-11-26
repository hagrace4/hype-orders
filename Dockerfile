FROM python:3.12-slim

ARG GIT_SHA=unknown
LABEL org.opencontainers.image.title="hype-orders" \
      org.opencontainers.image.description="Read-only order-book walls and liquidation panel for Hyperliquid" \
      org.opencontainers.image.source="https://github.com/hagrace4/hype-orders" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.revision=$GIT_SHA

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md LICENSE VERSION ./
COPY hypeorders/ hypeorders/
RUN pip install --no-cache-dir .

COPY config.toml ./
COPY web/ web/

# A fresh named volume inherits this directory's owner, so the non-root collector
# can write to it.
RUN mkdir -p /app/data && chown 10001:10001 /app/data

USER 10001:10001
EXPOSE 8095

# /api/healthz answers 200 only while the feed is fresh, so a cold start reads as
# unhealthy for the first seconds; hence the generous start period.
HEALTHCHECK --interval=30s --timeout=6s --start-period=120s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8095/api/healthz', timeout=5)"

# Collector, read-only API and the static panel in one process on one port.
CMD ["python", "-m", "hypeorders.collector", "--config", "/app/config.toml", \
     "--serve", "8095", "--static", "/app/web/html"]
