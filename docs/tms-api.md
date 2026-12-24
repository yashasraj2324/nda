# Dellivery TMS sandbox: observed behaviour

Probed Thu 24 Dec 2026, 23:28 to 23:35 IST, base `https://d2fx6o52qv8n2b.cloudfront.net`, with our own sandbox key.
Reproduce: `python scripts/probe_tms.py reads|writes|rules|webhook|followup` (key from `.env`; redacted transcripts in `data/probe/`, gitignored).
Everything below was observed unless marked **UNVERIFIED**. Names, phones and addresses are replaced with `<...>`.

## Read this first: traps

| # | Observed | What we must do |
|---|---|---|
| T1 | **Idempotency-Key is global to the tenant**, not per shipment or endpoint. Reusing a key returns the first response (for the first AWB) and does nothing. | Key includes tenant, NDR id, action and payload. Treat a response whose `awb` differs from the request as an error. |
| T2 | **Same key, different body: 200 with the original response.** No error, no replay header. The new body is ignored. | Never reuse a key for a changed intent. |
| T3 | **A second re-attempt with a new key is accepted** and appended to the timeline. Without a key, every call writes again. | The TMS does not stop double booking. We enforce one re-attempt per NDR. |
| T4 | **A re-attempt is accepted after `RTO_CONFIRMED`** and flips the status back. | Read the shipment before writing; never write over RTO. |
| T5 | Address without `landmark` is accepted (`landmark: null`). | We enforce the landmark. |
| T6 | After opt-out every other write is `409 OPTED_OUT`. | Send confirmed outcome writes before the opt-out write. |
| T7 | Repeating `payment-mode` or `opt-out` with a new key adds another timeline event (a second payment link). | One per NDR. |
| T8 | `status=open` is the **default** list and closed NDRs drop out of it, so offset pages shift while we write. | Dedupe by `ndr_id`; re-sweep; never treat page number as a stable cursor. |
| T9 | A past slot today is accepted (`date=today, slot=evening` sent at 23:30). | We reject elapsed slots. |

## Auth, limits, errors

`Authorization: Bearer <key>`. Keys come from `POST /v1/sandbox/tenants {"name"}` -> `201 {"tenant_id","api_key","ndr_events":2000}`.

Error envelope (all errors):
```json
{"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key"}}
```

| Status | code | When |
|---|---|---|
| 400 | `BAD_JSON` | "Body is not JSON" |
| 401 | `UNAUTHORIZED` | no or wrong key |
| 404 | `NOT_FOUND` | "No such shipment" (read or write); "No such route" (e.g. `/v1/pincodes/abcdef`) |
| 409 | `OPTED_OUT` | "Customer opted out of messages" |
| 422 | `BAD_DATE` | "date must be between 2026-12-24 and 2026-12-27" (past, too far, bad format, missing) |
| 422 | `SUNDAY` | "No deliveries on Sunday" |
| 422 | `BAD_SLOT` | "slot must be morning, afternoon or evening" |
| 422 | `BAD_PINCODE` | "pincode must be 6 digits" |
| 422 | `NOT_SERVICEABLE` | "We do not deliver to this pincode" |
| 422 | `BAD_MODE` | "Only prepaid is supported" |
| 500 | `INTERNAL` | "Upstream timeout" (random) |

- 500s: 7 of 85 GETs (about 8%), at worst two in a row on one path before success. **0 of 51 POSTs returned 5xx**, so a lost write response was never observed: **UNVERIFIED** how it looks (status, or a dropped connection, and whether it really applied). Design for both.
- 429 and `Retry-After`: documented, **UNVERIFIED** (we stayed under 24/min on purpose). Window shape (fixed or sliding) **UNVERIFIED**. No `x-ratelimit-*` headers were seen.
- Latency 0.13 to 2.2 s.
- A 4xx does **not** consume the Idempotency-Key: after `422 BAD_DATE` with key K, a valid body with K was applied. Whether a 500 consumes the key is **UNVERIFIED**.
- A cached key is answered before validation: a used key with an invalid body returns the cached 200.
- Two concurrent requests with one key: **UNVERIFIED**. Key expiry: **UNVERIFIED**.

## Listing NDRs

`GET /v1/ndr?status=open|closed&page=1&per_page=50`
```json
{"data": [ { "ndr_id": "NDR97C900001", "awb": "DLV97C9100000", "brand": "Wakefit",
  "reason_code": "CUSTOMER_NOT_REACHABLE", "courier_remark": "Phone switched off, no answer at door",
  "attempt_no": 2, "attempted_at": "2026-12-21T10:23:23.119Z", "payment_mode": "COD", "cod_amount": 399,
  "customer": {"name": "<name>", "phone": "<phone>", "preferred_language": null},
  "address": {"line1": "<line1>", "city": "Mumbai", "pincode": "<pincode>"},
  "items": [{"sku": "SKU8413", "name": "<item>", "qty": 1}] } ],
 "page": 1, "per_page": 50, "total": 1994, "next_page": 2}
```
- Pagination fields: `data`, `page`, `per_page`, `total`, `next_page` (`null` at the end). Follow `next_page`.
- `per_page` is capped at 50 (asked for 500, got pages of 50).
- Past the end: `200 {"data": [], "page": 999, "per_page": 50, "total": 2000, "next_page": null}`.
- No `status` parameter means `open` (after closing 7 of 2001, unfiltered `total` was 1994).
- List items have **no** `status` field.
- Order is by creation, not `attempted_at`. A newly created NDR appeared **last** on the last page. That real NDRs behave the same is an inference.

### `?awb=` lookup

`GET /v1/ndr?awb=DLV97C9100000` returns the same envelope with `per_page: 1`, `total: 1`, and the item **does** carry `"status": "open"|"closed"`. Closed NDRs are still found. Unknown AWB: `200 {"data": [], "page": 1, "per_page": 1, "total": 0, "next_page": null}` (not 404).

NDR closes after `reattempt` and `rto`. It stays `open` after `payment-mode` and `opt-out`. An address update alone leaves shipment status `NDR` (list status not checked directly: **UNVERIFIED**).

## Shipment and timeline

`GET /v1/shipments/{awb}`
```json
{"awb": "DLV97C9100622", "brand": "The Souled Store", "status": "REATTEMPT_SCHEDULED",
 "payment_mode": "COD", "cod_amount": 849,
 "address": {"line1": "<line1>", "city": "Jaipur", "pincode": "<pincode>"},
 "next_attempt": {"date": "2026-12-25", "slot": "morning"}, "opted_out": false,
 "timeline": [
   {"at": "2026-12-21T15:59:17.757Z", "event": "DELIVERY_FAILED", "detail": "ADDRESS_ISSUE"},
   {"at": "2026-12-24T17:59:01.225Z", "event": "REATTEMPT_SCHEDULED", "detail": "2026-12-25 morning: probe"}]}
```
`payment_link` is also present once one exists; `address.landmark` once an address was written. Status values seen: `NDR`, `REATTEMPT_SCHEDULED`, `RTO_CONFIRMED`.

### Which field shows a write landed

The timeline carries no key or request id. Use `timeline[].event` + `timeline[].detail`, plus the state field:

| Write | event | detail | also check |
|---|---|---|---|
| reattempt | `REATTEMPT_SCHEDULED` | `"<date> <slot>: <note>"` (no colon part without a note) | `next_attempt`, `status` |
| address | `ADDRESS_UPDATED` | `"<line1>, <pincode>"` | `address.line1/landmark/pincode` |
| payment-mode | `PAYMENT_LINK_SENT` | the link URL | `payment_mode = PREPAID_PENDING`, `payment_link` |
| rto | `RTO_CONFIRMED` | the `reason` string | `status = RTO_CONFIRMED` |
| opt-out | `CUSTOMER_OPTED_OUT` | `""` | `opted_out = true` |

`note` (reattempt) and `reason` (rto) are echoed verbatim, so we put `ref:<12 hex of the key>` in them and can match our own write exactly.
`next_attempt` is **not** cleared by RTO (one shipment showed `RTO_CONFIRMED` with a `next_attempt`), so read `status`, not `next_attempt`, for the current state.

## Writes

All writes return `200` with a shipment summary (no `brand`, `cod_amount` or `timeline`):
```json
{"awb": "DLV97C9100622", "status": "REATTEMPT_SCHEDULED",
 "next_attempt": {"date": "2026-12-25", "slot": "morning"},
 "address": {"line1": "<line1>", "city": "Jaipur", "pincode": "<pincode>"},
 "payment_mode": "COD", "payment_link": null, "opted_out": false}
```

| Endpoint | Request | Notes |
|---|---|---|
| `POST /v1/shipments/{awb}/reattempt` | `{"date":"2026-12-25","slot":"morning","note":"..."}` | today to today+3 IST, not Sunday; `note` optional |
| `POST /v1/shipments/{awb}/address` | `{"line1":"<line1>","landmark":"<landmark>","city":"Mumbai","pincode":"<pincode>"}` | status stays `NDR`, nothing is scheduled. Missing `line1` or `city`: **UNVERIFIED** |
| `POST /v1/shipments/{awb}/payment-mode` | `{"mode":"prepaid"}` | response `payment_mode: "PREPAID_PENDING"`, `payment_link: "https://pay.dellivery.example/<awb>"`. Whether payment is ever confirmed back: **UNVERIFIED** |
| `POST /v1/shipments/{awb}/rto` | `{"reason":"..."}` | missing `reason`: **UNVERIFIED** |
| `POST /v1/shipments/{awb}/opt-out` | `{}` | response `opted_out: true` |

### Idempotency, as asked

| Question | Answer (observed) |
|---|---|
| Same key, same body, twice | Second call: `200`, identical body, no new timeline event, no replay header |
| Same key, different body | `200` with the **first** response. New body silently ignored |
| Same key, different AWB or endpoint | `200` with the first AWB's response. Nothing happens on the second |
| Second re-attempt, new key | **Accepted** (same or different slot); `next_attempt` overwritten, event appended |
| No key, twice | Two events |

### How writes are rejected

| Case | Response |
|---|---|
| Unserviceable pincode | `422 NOT_SERVICEABLE` on `/address`; `GET /v1/pincodes/999999` -> `200 {"pincode":"999999","valid":true,"serviceable":false}` |
| Short pincode | `422 BAD_PINCODE`; lookup -> `{"valid":false,"serviceable":false}` |
| Sunday inside the window | `422 SUNDAY` |
| Out of range | `422 BAD_DATE` (message states the allowed range) |
| Opted-out shipment | `409 OPTED_OUT` on reattempt, address and rto. `payment-mode` after opt-out: **UNVERIFIED** (assume 409) |

Serviceability: always call the endpoint. Real city pincodes such as 400001, 560001, 600001 and 800001 are **not** serviceable; the serviceable ones we tried sit in the ranges the seeded data uses (e.g. 400010 to 400099). That pattern is an inference; do not code it.

## Webhook and test NDRs

`POST /v1/webhooks {"url": "https://.../ndr"}` -> `200 {"url": "https://.../ndr"}`. No URL validation: an unresolvable `.invalid` host was accepted, and `{}` returned `200 {}` (it may clear the registration: **UNVERIFIED**).

**Webhook payload: UNVERIFIED.** Receiving it needs a public URL, and using a third-party receiver would send customer data outside. The docs only say it delivers `ndr.created`. Treat the body as a hint: pull any `awb` out of it, then fetch with `?awb=`. Signing or auth headers: **UNVERIFIED**. Retries and delivery order: **UNVERIFIED**; the kick-off call says events are dropped. After first deployment, record the body's field names (not values) here.
The probe left `https://probe.invalid/ndr` registered on the probe tenant.

`POST /v1/sandbox/ndr {"reason_code","language","customer_name"}` -> `201` with one NDR object (same shape as a list item). AWB and ids look different (`DLVS...`, `NDRS...`), so do not parse them. Its `courier_remark` did not match the requested reason.

## Still unverified

429 behaviour; write 5xx and lost responses; key behaviour after a 500, under concurrency, or over time; webhook payload, auth and retries; payment confirmation; whether "today" rolls over exactly at 00:00 IST.
