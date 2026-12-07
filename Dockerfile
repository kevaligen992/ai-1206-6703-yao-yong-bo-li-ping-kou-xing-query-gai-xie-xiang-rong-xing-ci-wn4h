FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GVQ_HOST=0.0.0.0 \
    GVQ_PORT=8000 \
    GVQ_DB_PATH=/app/data/vial_compat.sqlite3 \
    GVQ_CONFIG_DIR=/app/configs \
    GVQ_EXPORT_DIR=/app/data/exports

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY docs ./docs
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data /app/data/exports

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "glass_vial_query.server"]
