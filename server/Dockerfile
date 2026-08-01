FROM python:3.11-slim

WORKDIR /app

# Optional: drop extra CA certificates into docker/certs/ if this image has to be built
# behind a TLS-inspecting proxy. The directory is empty by default, so this is a no-op
# on a normal network.
COPY docker/certs/ /usr/local/share/ca-certificates/extra/
RUN set -eu; \
    if ls -A /usr/local/share/ca-certificates/extra/*.crt >/dev/null 2>&1; then \
        cat /usr/local/share/ca-certificates/extra/*.crt >> /etc/ssl/certs/ca-certificates.crt; \
    fi; \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    pip install --no-cache-dir "uvicorn[standard]==0.35.0" "redis==5.2.1"

COPY server /app/server

ENV MODE=stateless REPLICA_ID=replica-0
EXPOSE 8000
CMD ["uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning", "--no-access-log"]
