FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Run unprivileged. The named volume inherits this ownership when first created.
RUN groupadd --system --gid 10001 adguard \
    && useradd --system --uid 10001 --gid adguard --home-dir /app --shell /usr/sbin/nologin adguard \
    && mkdir -p /app/data \
    && chown -R adguard:adguard /app

COPY --chown=adguard:adguard app ./app

USER adguard

VOLUME ["/app/data"]
EXPOSE 8080

# Overridden by docker-compose.yml for the webui service.
CMD ["python", "-m", "app.bot"]
