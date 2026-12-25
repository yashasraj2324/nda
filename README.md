# Dellivery NDR Rescue

An agent that reaches customers after a failed cash-on-delivery attempt (NDR) on a WhatsApp-style chat, fixes the problem and writes the result back to the TMS, with an ops console.

Pilot in progress. `/healthz` lists under `missing` any component not yet built.

## Architecture

    scheduler -> /api/internal/tick --+
    TMS webhook ----------------------+-> ingest --+
    web chat, eval hooks --------------------------+-> agent -> channel (opt-out, guard)
    ops console -----------------------------------+     |-> redactor -> LLM (optional)
                                                         |-> outbox write-back -> TMS client -> TMS
                                                         +-> store (Postgres; SQLite locally)

One FastAPI service. Details: [docs/architecture.md](docs/architecture.md), TMS behaviour: [docs/tms-api.md](docs/tms-api.md), shared types: `app/contracts.py`. No state is held in memory: timers, outbox, locks and the rate limiter are database rows, so they survive restarts.

## Run locally

Python 3.13.

    python -m venv .venv
    source .venv/Scripts/activate      # Linux/macOS: .venv/bin/activate
    pip install -r requirements-dev.txt
    cp .env.example .env               # then fill in TMS_API_KEY
    uvicorn app.main:app --reload
    curl http://127.0.0.1:8000/healthz
    pytest

Reminders and polling run only when `/api/internal/tick` is called:

    while true; do curl -s -X POST -H "Authorization: Bearer $CRON_SECRET" http://127.0.0.1:8000/api/internal/tick; sleep 60; done

`TEST_DATABASE_URL=postgresql://...` also runs the store tests on Postgres. It **drops the tables** there, so use a throwaway database. CI does this with a temporary service container.

If pytest reports `PermissionError` on its temp folder, add `--basetemp=<some writable folder>`.

## Deploy (Vercel + hosted Postgres)

Each step needs the owner's approval; none has been done.

1. Create a Postgres database (for example Neon, via the Vercel Marketplace). Copy its **pooled** URL.
2. Import the GitHub repository as a Vercel project. `vercel.json` and `pyproject.toml` set the entrypoint (`app.main:app`), Python 3.13 and a 300 s limit. Choose a region near the database.
3. In Project Settings, Environment Variables (Production), set: `DATABASE_URL`, `TMS_BASE_URL`, `TMS_API_KEY`, `APP_SECRET_KEY`, `CRON_SECRET`, `WEBHOOK_SECRET`, `CONSOLE_PASSWORD`, `ENABLE_EVAL_HOOKS=1`, optionally `NVIDIA_API_KEY`. Generate secrets with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Never change `APP_SECRET_KEY` afterwards: stored tenant keys and opt-outs depend on it.
4. Deploy, then set `PUBLIC_BASE_URL` to the production URL and redeploy.
5. Check that `/healthz` returns `"database": "ok"` and `"missing": []`, and that the URL opens logged out (Deployment Protection must not cover production).
6. Create an external scheduler that sends `POST /api/internal/tick` with `Authorization: Bearer <CRON_SECRET>` every minute (timeout 30 s or more).

### What the free tier costs in reliability

- **No persistent disk**, hence hosted Postgres. The app refuses to start on Vercel without it.
- **Cold starts exist.** The first request after idle is slower, and a free database that suspends when idle adds to that. The per-minute tick keeps both mostly warm, without a guarantee.
- **Hobby cron runs once a day**, so polling, reminders and write retries depend entirely on the external scheduler. If it stops, they stop.
- Plan quotas can pause a free project or database.

A paid plan or an always-on host removes some of these. The `Dockerfile` is the alternative: a container with a persistent disk at `/data` (SQLite, one instance), with the same variables except `DATABASE_URL`, plus the same scheduler.

    docker build -t ndr .
    docker run -p 8000:8000 --env-file .env -v ndr-data:/data -e DATABASE_URL=sqlite:////data/app.db ndr

## Environment variables

See [.env.example](.env.example). Real environment variables override `.env`; `.env` is not read on Vercel. An empty value means the default.

| Variable | Needed | Use |
|---|---|---|
| `TMS_BASE_URL`, `TMS_API_KEY` | yes | default tenant |
| `DATABASE_URL` | on Vercel | pooled Postgres URL; default `sqlite:///./local.db` |
| `APP_SECRET_KEY` | deployments | encrypts tenant keys, hashes phone numbers |
| `CRON_SECRET`, `WEBHOOK_SECRET`, `PUBLIC_BASE_URL` | deployments | tick and webhook |
| `CONSOLE_PASSWORD` | for the console | basic auth on `/console`, any user name; unset disables it |
| `ENABLE_EVAL_HOOKS` | graded deploy | `1` exposes `/api/eval` |
| `NVIDIA_API_KEY` | no | unset means rules only |
| `NVIDIA_BASE_URL`, `NVIDIA_MODEL`, `NVIDIA_DECISION_MODEL`, `LLM_TIMEOUT_S`, `DECISION_TIMEOUT_S` | no | LLM layer |
| `REMINDER_AFTER_MINUTES`, `HANDOFF_AFTER_MINUTES` | no | 120 and 120 |
| `SEND_WINDOW_START_HOUR`, `SEND_WINDOW_END_HOUR` | no | IST, 9 to 21 |
| `REQUEST_DEADLINE_S`, `TICK_BUDGET_S`, `AUTO_CONTACT`, `CONTACT_BATCH`, `OPS_CONTACT`, `LOG_LEVEL` | no | tuning |

## Known limits

- Postgres, the Vercel deployment and the Docker image are unverified.
- No schema migrations: a column change needs a new database.
- One database connection per instance, so queries within an instance are serialised.
- Console login has no rate limit or per-user accounts: use a long random password.
- Log scrubbing is pattern based and cannot recognise names or free-text addresses. Code must not log them.
- The webhook secret is in the URL path: it is scrubbed from our logs but can appear in the host's access logs.
- WhatsApp-style web chat only, no real WhatsApp provider.
