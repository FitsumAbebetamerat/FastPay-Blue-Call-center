FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir fastapi==0.165.0 httpx==0.29.0 pydantic==2.13.5 pydantic-settings==2.16.3 uvicorn==0.54.0
COPY app ./app
COPY admin ./admin
RUN useradd --system --uid 10001 adapter
USER adapter
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/docs')" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-server-header"]
