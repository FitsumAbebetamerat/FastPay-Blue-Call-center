FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
# Tesseract for KYC document OCR
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir $(grep -vE "^(#|pytest|respx)" requirements.txt | tr '\n' ' ')
COPY app ./app
COPY web ./web
COPY migrations ./migrations
COPY alembic.ini .
COPY sample_data ./sample_data
RUN mkdir -p /srv/storage
RUN useradd --system --uid 10001 cc && chown -R cc /srv
USER cc
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz')" || exit 1
# Behind nginx on a private network, so trust its X-Forwarded-* headers.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*", "--workers", "2", "--no-server-header"]
