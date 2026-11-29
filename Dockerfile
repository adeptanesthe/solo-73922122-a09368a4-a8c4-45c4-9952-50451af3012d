FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DRILL_DB=/data/drill.sqlite3

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py drill.py cli.py ./
COPY templates ./templates
COPY static ./static
COPY samples ./samples

RUN mkdir -p /data && chown -R 10001:10001 /data /app
USER 10001:10001

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"

# One worker: every mutation is a serialised SQLite transaction, and a single
# worker keeps the operator view simple.  Increase --workers only if needed;
# SQLite still serialises writers safely.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", \
     "--access-logfile", "-", "app:app"]
