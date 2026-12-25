# Dellivery NDR Rescue

An agent that reaches customers after a failed cash-on-delivery attempt (NDR) on a WhatsApp-style chat (and optionally Telegram), fixes the problem and writes the result back to the TMS, with an ops console.

Pilot in progress. `/healthz` lists under `missing` any component not yet built.

## Architecture

    in-process tick (every 60 s) -----+
    TMS webhook ----------------------+-> ingest --+
    web chat, eval hooks, Telegram ----------------+-> agent -> channel (opt-out, guard) -> chat
    ops console -----------------------------------+     |-> redactor -> LLM (optional)
                                                         |-> outbox write-back -> TMS client -> TMS
                                                         +-> store (SQLite on a persistent disk)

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

Reminders and polling run when `TICK_INTERVAL_S` is above 0 (for example `TICK_INTERVAL_S=60 uvicorn app.main:app`), or when `POST /api/internal/tick` is called with `Authorization: Bearer $CRON_SECRET`.

`TEST_DATABASE_URL=postgresql://...` also runs the store tests on Postgres. It **drops the tables** there, so use a throwaway database. CI does this with a temporary service container.

If pytest reports `PermissionError` on its temp folder, add `--basetemp=<some writable folder>`.

### Telegram (optional second channel)

A bot cannot message a customer first. The operator creates a link in the console (`t.me/<bot>?start=<token>`, single use, 24 hours) and passes it to the customer, who opens it and presses Start. The web chat keeps working either way.

1. In Telegram, ask [@BotFather](https://t.me/BotFather) for a new bot (`/newbot`). Use a **separate bot for local runs**, never the deployed one.
2. Put `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME` and `TELEGRAM_WEBHOOK_SECRET` (letters, digits, `_` and `-` only) in `.env`. The feature is off unless all three are set.
3. Run the web app as above and, in a second terminal, the poller:

        python -m app.channels.telegram

    Telegram refuses polling while the bot has a webhook. `--delete-webhook` (or `TELEGRAM_POLLING=1`) deletes it first, which stops incoming messages to whatever deployment registered it, until that deployment restarts.

The web app never polls. A deployment uses the webhook instead: at startup it registers `$PUBLIC_BASE_URL/api/telegram/webhook` with the secret. If that fails, the app still starts and logs `telegram webhook not registered`.

## Deploy (Railway, one instance with a persistent volume)

Commands are for Git Bash in the project folder. These steps create cloud resources, so they need the owner's approval.

**Cost:** the [free trial](https://docs.railway.com/reference/pricing/free-trial) gives $5 of credit once, for 30 days, with a 0.5 GB volume and no card. The service stops when the credit ends, so watch the usage page. The GitHub account must get the Full Trial ([railway.com/verify](https://railway.com/verify)): the Limited Trial restricts outbound network access.

1. Install the CLI and log in: `npm i -g @railway/cli`, then `railway login`.
2. Create the project, service and volume, and set the port:

        railway init --name dellivery-ndr-rescue
        railway add --service ndr --variables PORT=8000 --variables ENABLE_EVAL_HOOKS=1
        railway service link ndr
        railway volume add --mount-path /data

3. Write the production secrets to `.env.production` (ignored by git and Docker). This generates the random ones and copies the TMS and NVIDIA values from `.env` without printing them:

        source .venv/Scripts/activate
    python - <<'PY'
        import secrets
        from pathlib import Path
        from app.config import read_env_file
        local = read_env_file(Path(".env"))
        target = Path(".env.production")
        assert not target.exists(), "keep the existing file: APP_SECRET_KEY must not change"
        lines = [f"{k}={secrets.token_urlsafe(32)}" for k in
                 ("APP_SECRET_KEY", "CRON_SECRET", "WEBHOOK_SECRET", "CONSOLE_PASSWORD")]
        lines += [f"{k}={local[k]}" for k in ("TMS_API_KEY", "NVIDIA_API_KEY") if local.get(k)]
        target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        PY

    Keep the file. `APP_SECRET_KEY` must never change: stored tenant keys and opt-outs depend on it.

4. Load the secrets, create the public address, deploy:

        while IFS='=' read -r k v; do
          printf %s "$v" | railway variable set "$k" --stdin --skip-deploys
        done < .env.production
        railway domain --port 8000
        railway variable set PUBLIC_BASE_URL=https://<the domain> --skip-deploys
        railway up --ci

For Telegram, before `railway up` (the token is read without echo, so it stays out of the shell history):

    read -rs -p 'Bot token: ' T; printf %s "$T" | railway variable set TELEGRAM_BOT_TOKEN --stdin --skip-deploys; unset T; echo
    python -c "import secrets; print(secrets.token_urlsafe(32), end='')" | railway variable set TELEGRAM_WEBHOOK_SECRET --stdin --skip-deploys
    railway variable set TELEGRAM_BOT_USERNAME=<bot username, without @> --skip-deploys

On a project that is already running, set them the same way and then run `railway up --ci`. Check `railway logs` for `telegram webhook registered`.

`DATABASE_URL` and `TICK_INTERVAL_S=60` are set in the `Dockerfile`; one instance with no sleeping is set in `railway.json`.

### Verify

    curl -s https://<the domain>/healthz

Expect `"database":"ok"`, `"eval_hooks":true` and `"missing": []`. Note `storage_created_at`, run `railway redeploy`, and check it is unchanged: that shows the volume is kept. Logs: `railway logs`.

### The periodic tick

A thread in the app calls `ingest.tick` every `TICK_INTERVAL_S` seconds. Due times, outbox, cursors and locks are database rows, so a restart only delays the next run. No external scheduler is needed. `/healthz` shows its state and last run under `tick`.

### What this setup costs in reliability

- **One instance, one volume.** A deploy or restart is a short outage. Do not deploy while grading runs.
- The health check gates a new deployment; it does not by itself restart a hung process.
- Backups of the volume are not set up.

### Another container host

The `Dockerfile` runs anywhere with a persistent disk mounted at `/data`, as one instance:

    docker build -t ndr .
    docker run -p 8000:8000 --env-file .env.production -v ndr-data:/data -e DATABASE_URL=sqlite:////data/app.db ndr

## Environment variables

See [.env.example](.env.example). Real environment variables override `.env`; `.env` is not read when deployed. An empty value means the default.

| Variable | Needed | Use |
|---|---|---|
| `TMS_BASE_URL`, `TMS_API_KEY` | yes | default tenant |
| `DATABASE_URL` | deployments (set by the `Dockerfile`) | default `sqlite:///./local.db`; `postgresql://` also accepted |
| `APP_SECRET_KEY` | deployments | encrypts tenant keys, hashes phone numbers |
| `CRON_SECRET`, `WEBHOOK_SECRET`, `PUBLIC_BASE_URL` | deployments | tick and webhook |
| `CONSOLE_PASSWORD` | for the console | basic auth on `/console`, any user name; unset disables it |
| `ENABLE_EVAL_HOOKS` | graded deploy | `1` exposes `/api/eval` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET` | no | Telegram bot; off unless all three are set |
| `TELEGRAM_POLLING` | no | local only: `1` lets the poller delete the bot's webhook |
| `NVIDIA_API_KEY` | no | unset means rules only |
| `NVIDIA_BASE_URL`, `NVIDIA_MODEL`, `NVIDIA_DECISION_MODEL`, `LLM_TIMEOUT_S`, `DECISION_TIMEOUT_S` | no | LLM layer |
| `REMINDER_AFTER_MINUTES`, `HANDOFF_AFTER_MINUTES` | no | 120 and 120 |
| `SEND_WINDOW_START_HOUR`, `SEND_WINDOW_END_HOUR` | no | IST, 9 to 21 |
| `TICK_INTERVAL_S` | deployments (set by the `Dockerfile`) | in-process tick; 0 is off |
| `REQUEST_DEADLINE_S`, `TICK_BUDGET_S`, `AUTO_CONTACT`, `CONTACT_BATCH`, `OPS_CONTACT`, `LOG_LEVEL` | no | tuning |

## Known limits

- The Railway deployment was checked only with an early version ([docs/decisions.md](docs/decisions.md), D14). The current code there and Postgres are unverified.
- Telegram has not been tried against the real Telegram API: tests replace the network call.
- Whoever opens a Telegram link first gets that conversation. Delivery is not retried: the message stays on the web chat and the console.
- No schema migrations: a column change needs a new database.
- One database connection per instance, so queries within an instance are serialised.
- Console login has no rate limit or per-user accounts: use a long random password.
- Log scrubbing is pattern based and cannot recognise names or free-text addresses. Code must not log them.
- The webhook secret is in the URL path: it is scrubbed from our logs but can appear in the host's access logs.
- No real WhatsApp provider: a WhatsApp-style web chat, plus optional Telegram.
