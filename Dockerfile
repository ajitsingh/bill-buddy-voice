FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080

WORKDIR /srv
RUN useradd --create-home --uid 10001 app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
RUN mkdir -p data && chown app:app data

USER app
EXPOSE 8080

# WebSockets need long-lived connections; --proxy-headers so client IPs are
# correct behind Cloud Run.
CMD exec uvicorn app.web:create_app --factory --host 0.0.0.0 --port "$PORT" \
    --proxy-headers --forwarded-allow-ips="*" --ws-max-size 1048576
