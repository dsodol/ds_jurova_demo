FROM python:3.13-slim

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY scripts ./scripts
COPY evals ./evals

# Run as a non-root user; the database lives on a mounted volume.
RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown app /data
USER app
ENV DATABASE_PATH=/data/intakeflow.db
EXPOSE 8000
# Hosts such as Render inject PORT; default to 8000 elsewhere. One worker: the demo's built-in
# mock CRM and the in-memory rate limiter both assume a single process.
HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/healthz')"
CMD ["sh", "-c", "exec uvicorn --factory app.main:create_app --host 0.0.0.0 --port ${PORT:-8000}"]
