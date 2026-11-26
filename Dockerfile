# FastAPI server that spawns allowlisted containers through the host
# docker socket. The socket is mounted at runtime; it is not used here.

FROM python:3.12-alpine

RUN apk add --no-cache docker-cli

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app \
    SPAWNER_CONFIG_DIR=/config \
    SPAWNER_HOST=0.0.0.0 \
    SPAWNER_PORT=8877 \
    SPAWNER_STATE_DIR=/var/spawner \
    SPAWNER_PROXY_IMAGE=container-spawner-proxy:latest

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY container_spawner /app/container_spawner
COPY config /config

EXPOSE 8877

CMD ["python", "-m", "container_spawner"]
