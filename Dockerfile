# Pure standard-library Python: no third-party runtime dependencies.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FAT16_HOST=0.0.0.0 \
    FAT16_PORT=8080 \
    FAT16_DATA_DIR=/data

WORKDIR /app

COPY app ./app
COPY scripts ./scripts
COPY samples ./samples
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /data && cp -r samples /samples

EXPOSE 8080
VOLUME ["/data"]

HEALTHCHECK --interval=10s --timeout=3s --start-period=3s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status==200 else 1)"

ENTRYPOINT ["/entrypoint.sh"]
