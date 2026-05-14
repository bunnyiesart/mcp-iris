FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY src/ src/

RUN pip install --no-cache-dir .

ENV IRIS_UA="iris-mcp/1.0 (+DFIR-IRIS)" \
    IRIS_TZ="America/Sao_Paulo" \
    IRIS_RATE_LIMIT="150" \
    IRIS_TIMEOUT="20" \
    IRIS_INSECURE="0" \
    IRIS_PER_PAGE="200" \
    IRIS_LOOKUP_TTL="300" \
    IRIS_MAX_PAGES="10" \
    IRIS_URL=""

ENTRYPOINT ["python", "-m", "iris_mcp.server"]
