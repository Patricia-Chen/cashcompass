# CashCompass application image (PRD §14 packaging; single-host compose deploy per D15).
#
#   docker build -t cashcompass .
#   docker compose up            # full local stack, see docker-compose.yml
#
# The entrypoint seeds (taxonomy, help documents, exchange rates, demo logins)
# before the server binds, so a fresh volume is a working product (NFR-20).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

WORKDIR /app

# Dependencies first: code edits do not invalidate the pip layer.
COPY requirements.txt ./
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY migrations ./migrations
COPY .env.example ./

# Run unprivileged; the data volume belongs to the app user.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8000
VOLUME /data

ENTRYPOINT ["python", "scripts/docker_entrypoint.py"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
