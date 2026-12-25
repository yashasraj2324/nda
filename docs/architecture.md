# Architecture

One FastAPI service on Vercel (Python runtime), hosted Postgres, NVIDIA's OpenAI-compatible API as an optional classifier. Types and interfaces: `app/contracts.py`. TMS behaviour and traps (T1 to T9): `docs/tms-api.md`.

```
 external scheduler --> POST /api/internal/tick --+
 TMS webhook ---------> POST /api/tms/webhook ----+--> ingest --+
 web chat ------------> /chat ...                               |
 eval hooks ----------> /api/eval ... --------------------------+--> AgentService --> ChannelAdapter (opt-out, guard)
 ops console ---------> /console ...                            |      |    |
                                                                |      |    +--> redactor --> LLM gateway --> NVIDIA
                                                                |      +--> Writeback (outbox) --> TmsClient (DB rate limiter) --> TMS
                                                                +--> Store (Postgres; SQLite locally)
```

## 1. Platform facts

Read from vendor docs on 24 Dec 2026.

| Fact | Source | Effect |
|---|---|---|
| Function max duration with Fluid compute: Hobby 300 s default and max; Pro 800 s | vercel.com/docs/functions/limitations | `maxDuration` 300; our own request deadline 240 s |
| Python 3.12 (default), 3.13, 3.14, 3.15; set by `.python-version` or `pyproject.toml` | vercel.com/docs/functions/runtimes/python | Pin 3.13 |
| FastAPI entrypoint may be `app/main.py` exporting `app`; the whole app is one function; `maxDuration` goes in `vercel.json` under that file | same, and configuring-functions/duration | |
| Cron: Hobby once per day with hour precision, more frequent expressions fail deployment; Pro once per minute | vercel.com/docs/cron-jobs/usage-and-pricing | Hobby needs an **external** scheduler |
| Cron sends `Authorization: Bearer $CRON_SECRET` by GET; delivery is best effort, may duplicate or overlap, no retry | vercel.com/docs/cron-jobs/manage-cron-jobs | Tick is idempotent and locked; accepts GET and POST |
| NVIDIA: `POST https://integrate.api.nvidia.com/v1/chat/completions` | docs.api.nvidia.com/nim/reference/llm-apis | |
| `google/gemma-3-12b-it` and `qwen/qwen4-35b-a3b` are in the live `/v1/models` list | integrate.api.nvidia.com/v1/models | Default model below |

**UNVERIFIED**: the account's Vercel plan; filesystem persistence (assume none, `/tmp` only and per instance); whether Python can do work after the response (assume not: do everything inside the request); NVIDIA Hindi/Tamil quality, latency, JSON mode, rate limits and data retention (no key yet); which external scheduler to use.

### Model

`NVIDIA_MODEL`, default `google/gemma-3-12b-it` (model card: 140+ languages; not a reasoning model, so no thinking tokens). Alternative `qwen/qwen4-35b-a3b` with `chat_template_kwargs: {"reasoning_effort": "off"}` (Hugging Face card; unverified on NVIDIA's endpoint). The NVIDIA list changes often, so a 404 or any error must fall back to rules. Neither is chosen on measured quality: conversation-engineer and qa compare them on the sample set once the key exists. Timeout 8 s, temperature 0, JSON only, validated against `Classification`.

Rules-only is the baseline: the system must pass the common paths with `NVIDIA_API_KEY` unset. The rules classifier runs first; the LLM is asked only when rules return `UNCLEAR` or low confidence. An LLM answer may never on its own trigger opt-out or a write: opt-out needs a rule match or a "do you want us to stop messaging?" question, and writes need the customer's yes.

## 2. Serverless design

No memory, disk or process is assumed to survive a request. Connections and clients may be cached per instance, never state.

- **Database.** Production: Postgres (Neon or similar, **not provisioned yet**) via its pooled URL; with a transaction pooler use no session state (no session advisory locks; psycopg `prepare_threshold=None`). Local and tests: SQLite. To keep them honest: one SQL module, identical DDL (TEXT ids, ISO-8601 UTC TEXT times, TEXT JSON, INTEGER booleans), only `INSERT ... ON CONFLICT`, `UPDATE ... WHERE ... RETURNING` (no `FOR UPDATE`, no dialect functions), and one repository test suite that runs on SQLite always and on Postgres when `TEST_DATABASE_URL` is set. It must be run on Postgres before release. If `VERCEL` is set and `DATABASE_URL` is not Postgres, refuse to start.
- **Locks.** A `locks` table with owner and expiry; take over only when expired. `conv:{id}` (TTL 300 s) serialises turns; `tick` (TTL 90 s) stops overlapping ticks. `Conversation.version` is the backstop.
- **Rate limiter.** One row per tenant holding the last 60 s of call times, updated by compare-and-set. Ceilings by priority (`RATE_CEILING`): poll 15, live 24, write 28 of 30, so polling can never starve writes. 429 sets `blocked_until` from `Retry-After`. Others (the grader) may use the same key, so 429 is normal and handled.
- **Tick** `GET|POST /api/internal/tick`, `Authorization: Bearer $CRON_SECRET`, budget `TICK_BUDGET_S` (default 25 s, short enough for schedulers with 30 s timeouts). Order: drain outbox, fire due timers, poll, contact new NDRs. Each step stops at the deadline and resumes next tick. Intended cadence: every minute.
- **Startup reconciliation** does not exist. A `SENDING` entry whose lease expired is treated as `UNKNOWN` by the next drain, which covers a killed function. Outbox drain also runs at the start of any turn for that AWB.
- **Polling.** `?status=open` shifts as NDRs close (T8) and a full sweep is 40 calls. Each tick: a *tail* read (from `last_page - 1`, follow `next_page`) for new NDRs, then a few pages of a rolling full sweep from a stored cursor. Dedupe on `(tenant_id, ndr_id)`. The 30-minute outreach target holds for new NDRs only with a per-minute scheduler; the first import of 2,000 takes several ticks and contacting all of them is bounded by `CONTACT_BATCH` per tick (`AUTO_CONTACT=0` disables it). Only the tenant of `TMS_API_KEY` is polled.
- **Reminders.** `due_at` on the conversation; tick calls `on_timer`. `REMINDER_AFTER_MINUTES` (30), then `HANDOFF_AFTER_MINUTES` (60). Accuracy is the scheduler's.

## 3. Writes

`Writeback.submit` is the only write path.

1. **Preflight** `GET /v1/shipments/{awb}`. Refuse if `opted_out`; if `RTO_CONFIRMED` (T4); or, for reattempt, if already scheduled and it is not our `ref` (T3). The console flags it.
2. **Persist** the outbox entry with `idempotency_key(intent)` and the exact body (commit before sending).
3. **Lease and send** once. On 200, check `response.awb` (T1), mark `CONFIRMED`.
4. On 5xx or transport error: `UNKNOWN`. Read the shipment: if the timeline shows the write (table in tms-api.md) mark `CONFIRMED`; else resend the same key and body with jittered backoff, until the deadline.
5. On 4xx: `REJECTED`. Not on a retry of an `UNKNOWN` entry until a read shows it did not land.
6. Still unknown at the deadline: state `PENDING_TMS`, "being processed" template, `needs_ops=TMS_UNKNOWN`; tick continues and calls `on_write_resolved`.

One write per `(tenant, ndr, action)`. A different payload for an existing one returns `DIFFERENT_INTENT_EXISTS` and goes to a human. This also avoids the A, B, A trap where a reused key would replay silently.

Opt-out: record in `opt_outs` first (stops all messages at once), send the single confirmation, then submit the TMS opt-out after any unresolved writes for that AWB (T6).

## 4. Conversation

The table in `contracts.TRANSITIONS` is the state machine; this is its shape.

```
NEW -open-> AWAITING_REPLY -detail-> COLLECTING -propose-> AWAITING_CONFIRM -yes-> WRITING -> RESOLVED
                                          ^--------- no ----------'                   |-> PENDING_TMS -> RESOLVED
                                          ^------- bad date/pincode ------------------|
open states -abuse-> CLOSED      open states -timeout/rejected/unsure-> HANDED_TO_OPS
any state -opt_out-> OPTED_OUT   any -takeover-> HUMAN -release-> HANDED_TO_OPS
```

Turn order (stop at the first that applies): opted out or HUMAN: record only. Opt-out intent. Abuse. Refund/discount request: template without a promise, offer re-attempt or return. Off topic: steer back. In `AWAITING_CONFIRM`: yes/no. In `RESOLVED` with a change: hand to ops. Else collect and propose.

Policy the code enforces:
- Dates are computed in IST by code: today to +3, never Sunday, never an elapsed slot (assumed cut-offs: morning 12:00, afternoon 16:00, evening 20:00). If not allowed, say so and offer another; never move silently.
- Address: line1, landmark, pincode, then `check_pincode`, then read back. City comes from the NDR unless the customer names one. An address update does not schedule a re-attempt.
- "Never ordered": confirm once, then RTO.
- Writes need an explicit yes. STOP needs none.

## 5. Data

| Table | Key / constraints | Notes |
|---|---|---|
| `tenants` | `tenant_id` PK | `api_key_enc` (Fernet with `APP_SECRET_KEY`) |
| `ndrs` | `(tenant_id, ndr_id)`; index `(tenant_id, awb)` | NDR JSON, contains PII |
| `conversations` | `id`; unique `(tenant_id, ndr_id)`; index `due_at`, `(tenant_id, state)` | |
| `messages` | `id`; unique `(conversation_id, client_msg_id)` | raw text, contains PII |
| `outbox` | `id`; unique `(tenant_id, idempotency_key)`; partial unique `(tenant_id, ndr_id, action)` where status not in (rejected, cancelled) | |
| `timeline` | time-sortable `id`; index `(tenant_id, awb)` | no PII |
| `opt_outs` | `(tenant_id, phone_hmac)` | |
| `locks`, `rate`, `cursors` | by name / tenant | |

**Per-tenant keys for eval hooks.** `POST /api/eval/conversations` registers `tms_api_key` (encrypted, keyed by `tenant_id_for(key)`), and the conversation and its outbox rows carry `tenant_id`. Later turns and tick retries, after any restart, fetch the key from `tenants` and use only that one. The key is a `SecretStr`, never logged, never in a response, the console, the timeline or an error message. Request bodies of this route are not logged, and validation errors must not echo input.

PII lives in our database (needed to do the job); it never goes to logs or the LLM.

## 6. Entry point and HTTP routes

Both web chat and eval hooks call `AgentService.start_conversation` / `handle_message` (contracts). Neither contains conversation logic.

| Route | Owner | Behaviour |
|---|---|---|
| `POST /api/eval/conversations`, `.../{id}/messages` | conversation | Only if `ENABLE_EVAL_HOOKS=1`, else 404. Response shapes exactly as required. All TMS work finishes or is queued before returning |
| `/chat/{conversation_id}` + JSON send/poll | conversation | Same service; browser polls for new messages |
| `/console/...` | console | Password `CONSOLE_PASSWORD`. List, filters, transcript, timeline, takeover, metrics. Default tenant, plus a tenant switch showing ids only |
| `GET/POST /api/internal/tick` | tms (`app/ingest`) | Bearer `CRON_SECRET`; refuse if unset |
| `POST /api/tms/webhook/{WEBHOOK_SECRET}` | tms | Acknowledge after `on_webhook`; the TMS does not authenticate (unverified), so the body is only a hint |
| `GET /health` | platform | |

Metrics: contacted = has `contacted_at`; resolved = `RESOLVED`; rescued = resolved with outcome reattempt, address_update or prepaid; time to resolve = `resolved_at - contacted_at`. PM's definitions win if they differ.

**Latency and budget for one eval turn:** start = 2 TMS calls (NDR by awb, shipment), an address yes = 3 (pincode was checked the turn before; preflight, write, plus reconcile reads on errors). Well inside 240 s unless many conversations share one key, where the limiter queues them and a turn may end `PENDING_TMS`.

## 7. Module layout and seams

| Path | Owner | Exposes | Uses |
|---|---|---|---|
| `app/contracts.py` | fde-lead | types, state machine, key derivation | pydantic only |
| `app/main.py` | platform | `app`, builds `Container`, includes routers | factories below |
| `app/config.py` | platform | `Settings` (env table below) | |
| `app/db.py` | platform | `open_store(database_url, secret_key) -> Store`, schema setup | |
| `vercel.json`, `.python-version`, deps, CI, README | platform | | |
| `app/tms/client.py` | tms | `HttpTmsClientFactory(base_url, store, clock)` | `store.tenants`, `store.rate` |
| `app/writeback/service.py` | tms | `OutboxWriteback(store, tms, clock)` | |
| `app/ingest/service.py`, `router.py` | tms | `NdrIngest(store, tms, writeback, agent, clock, settings)`, `router` | |
| `app/agent/service.py` | conversation | `Agent(store, tms, writeback, channel, redactor, llm, clock)` | |
| `app/agent/{rules,extract,dates,templates}.py` | conversation | rules classifier, local address/pincode extraction, date policy, reviewed replies per language | |
| `app/channels/web.py` | conversation | `WebChannel(store, guard, clock)`, chat `router` | |
| `app/eval_hooks.py`, `config/brands.yaml` | conversation | `router` | `container.agent`, `store.tenants` |
| `app/safety/redact.py` | safety | `DefaultRedactor()` | |
| `app/safety/llm.py` | safety | `build_llm(settings) -> LLMClassifier` (NVIDIA or null); the **only** module that calls a model | |
| `app/safety/guard.py`, `logs.py` | safety | `PromiseGuard()`, `install_log_redaction()` | |
| `app/console/router.py` | console | `router` | `container.store` (reads), `container.agent` (takeover, release, operator message) |

Constructor names above are the seam: `main.py` calls exactly these. Each owner tests against fakes of the Protocols; platform should land `db.py` first since everyone else needs a `Store`. `opt_outs` is written by the agent and checked by channel and writeback. State changes are made only by `app/agent`; other modules call `AgentService`. `tick` passes resolved entries from `writeback.drain` to `agent.on_write_resolved`.

Who records timeline events: ingest (`NDR_RECEIVED`), channel (messages), writeback (`WRITE_*`), agent (state, opt-out, handoff, LLM call, operator).

### Environment

| Variable | Needed | Use |
|---|---|---|
| `TMS_BASE_URL`, `TMS_API_KEY` | yes | default tenant (both already in local `.env`) |
| `DATABASE_URL` | yes on Vercel | Postgres; default `sqlite:///./local.db` |
| `APP_SECRET_KEY` | yes | encrypts tenant keys, HMACs phones |
| `CRON_SECRET`, `WEBHOOK_SECRET`, `CONSOLE_PASSWORD`, `PUBLIC_BASE_URL` | yes on Vercel | |
| `ENABLE_EVAL_HOOKS` | graded deploy: `1` | |
| `NVIDIA_API_KEY`, `NVIDIA_BASE_URL`, `NVIDIA_MODEL` | no | unset key means rules only |
| `TICK_BUDGET_S`, `REMINDER_AFTER_MINUTES`, `HANDOFF_AFTER_MINUTES`, `AUTO_CONTACT`, `CONTACT_BATCH` | no | |

### Dependencies (for `docs/decisions.md`)

`fastapi`, `pydantic`, `httpx` (TMS and NVIDIA), `psycopg[binary]` (Postgres), `cryptography` (tenant keys sit in a hosted database), `jinja2` (console). No ORM, no LLM SDK. `uvicorn` and `pytest` for local work.

## 8. Open items

1. Provision Postgres and choose a scheduler (needs the user; nothing was created).
2. `NVIDIA_API_KEY`, then measure model choice, latency and cost.
3. Confirm the Vercel plan. On Hobby, without an external scheduler, polling, reminders and retries effectively stop.
4. Webhook payload: record field names on first delivery.

## 9. Telegram channel (additive; web chat unchanged)

Signatures: `contracts.py` (`TelegramRepo`, `TelegramSender`, `AgentService.connect_telegram`, `create_telegram_link`).

```
console: create_telegram_link -> t.me/<bot>?start=<token> (operator passes it on)
POST /api/telegram/webhook -> claim_update -> "/start t": connect_telegram
                                           -> text: conversation_for(chat) -> handle_message
any outbound -> ChannelAdapter (opt-out, guard, store, timeline) -> TelegramSender if channel is telegram
```

| Owner | Work |
|---|---|
| platform | `Store.telegram` in `db.py`: `telegram_links(token_hash PK, conversation_id, expires_at, used_at)`, `telegram_chats(chat_id PK, conversation_id UNIQUE)`, `telegram_updates(update_id PK, at)`. Settings `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`; any unset means the feature is off (no route, no sender, no console button). `main.py` builds `HttpTelegramSender(token)`, passes it as `WebChannel(store, guard, clock, telegram=sender)` (default `None`), includes `app.channels.telegram.router`, and registers the webhook at `PUBLIC_BASE_URL` with the secret |
| conversation | `app/channels/telegram.py`: `HttpTelegramSender(token)` with `deliver` and `set_webhook(url, secret) -> bool`, and `router`. Delivery in `WebChannel.send`. `Agent.connect_telegram` |
| console | Button calling `create_telegram_link(container.store, conv, bot_username=..., now=clock.now())`; handle `LinkUnavailable`; show `url.get_secret_value()` once |

Webhook rules:
- Compare the `X-Telegram-Bot-Api-Secret-Token` header with the secret in constant time; 403 otherwise.
- Private chats and text messages only; ignore the rest (a group would expose the shipment to others). Reply 200 to anything ignored or duplicate.
- Text goes to `handle_message(conversation_id, text, client_msg_id=f"tg-{update_id}")`. The claim makes processing at-most-once; if a turn fails, log the error type only and still reply 200.
- Unbound chat, or a bad link from an unbound chat: one fixed reviewed line naming no shipment, sent directly (there is no conversation to send it through). A bound chat gets nothing outside the `ChannelAdapter`, so opted-out stays silent.
- Never log chat ids, tokens, message text or Telegram URLs. `main.py` already keeps `httpx` at WARNING.

A STOP from a chat with no current binding is still honoured through `stale_conversation_for`. For local use without a public URL, `python -m app.channels.telegram` polls for updates (`TELEGRAM_POLLING`).

Limits: whoever opens the link first gets that conversation (single use, 24 h). A chat that redeems a new link loses the old conversation; that one stays `telegram`, so its messages are stored and shown on the web chat but delivered nowhere until a new link is redeemed. Ingest re-sends a missing opening only for `web` conversations. Delivery is not retried. Telegram API behaviour is **unverified** here (no bot token used).

