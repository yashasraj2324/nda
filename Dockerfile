# For a container host with a persistent disk mounted at /data (SQLite, one instance).
FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "uvicorn>=0.30,<1"
# .dockerignore keeps data/ and .env out
COPY . .
RUN useradd --create-home svc && mkdir /data && chown svc /data
USER svc
ENV DATABASE_URL=sqlite:////data/app.db REQUIRE_SECRETS=1 PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
