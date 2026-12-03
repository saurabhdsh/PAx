# PAx HTTP service. Build:  docker build -t pax .
# Run:    docker run -p 8080:8080 -v $PWD/keys.json:/run/secrets/pax-keys.json:ro \
#           -e PAX_API_KEYS_FILE=/run/secrets/pax-keys.json -e PAX_FHIR_URL=https://fhir.example/r4 pax
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PAX_POLICIES=/app/policies PAX_DB=/data/pax.db

WORKDIR /app
COPY pyproject.toml README.md ./
COPY pax ./pax
RUN pip install ".[server]" && useradd --system --uid 10001 pax && mkdir -p /data /app/policies && chown pax /data

# Baseline policy packs. In production mount the payer's approved packs over /app/policies.
COPY examples/policies /app/policies

USER pax
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health').status==200 else 1)"
CMD ["pax", "serve", "--host", "0.0.0.0", "--port", "8080", "--workers", "2"]
