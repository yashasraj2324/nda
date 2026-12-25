# One instance, with a persistent disk mounted at /data (see railway.json).
FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# .dockerignore keeps secrets, data/ and local databases out
COPY . .
RUN useradd --create-home svc && mkdir /data && chown svc:svc /data
ENV DATABASE_URL=sqlite:////data/app.db REQUIRE_SECRETS=1 TICK_INTERVAL_S=60 \
    PYTHONUNBUFFERED=1 HOME=/home/svc
EXPOSE 8000
# A mounted volume is owned by root: hand it to svc, then drop root before starting.
CMD ["sh", "-c", "chown -R svc:svc /data && exec setpriv --reuid=svc --regid=svc --init-groups uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
