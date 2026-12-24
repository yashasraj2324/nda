# Dellivery NDR Rescue Pilot: Milestone 1 (Discovery, EDA, Plan)

**Status:** M1 draft. No agent code has been built and no sandbox write calls have been made, so there are no performance results here. Every number below comes from the two data files in the pack, and every statement about the TMS comes from the docs page or the kick-off call.
**Reproduce the numbers:** `notebooks/eda.ipynb`.
**Assumption:** "M1" is read as the first milestone, covering discovery, EDA and plan. Say so if your programme defines M1 differently.

---

## 1. Problem and success criteria

About 18% of COD shipments fail first attempt. The 40-person NDR desk reaches about 35% of those customers, usually after the courier has marked the shipment for return. Each return-to-origin (RTO) costs the brand INR 150-200.

| Metric | Today | Pilot target (4 weeks) |
|---|---|---|
| RTO rate, pilot brands | 31% | below 24% |
| Re-attempt success | not given | above 70% |
| Median time to resolve | not given | under 2 hours |
| Time to first contact | desk is late | within 30 min of the failed attempt |
| Cost per rescued shipment | not given | at most INR 10 (a finance story is needed above that) |

**Friday demo (from the kick-off call):**
- The desk can see every conversation and take over any of them.
- Ritu can see how many shipments were rescued.
- The cost per rescued shipment is shown.

**Definition needed:** "rescued" is not defined anywhere. Proposed: an NDR that ended in a confirmed re-attempt, address fix or prepaid switch written to the TMS, and then delivered. Delivered status needs the TMS timeline, so for the Friday demo "rescued" can only mean "resolution written to the TMS". This needs Ritu's sign-off.

---

## 2. Data inventory

| File | Content |
|---|---|
| `ndr_events.jsonl` | 2,000 NDR events. Fields: `ndr_id`, `awb`, `brand`, `reason_code`, `courier_remark`, `attempt_no`, `attempted_at`, `payment_mode`, `cod_amount`, `customer{name, phone, preferred_language}`, `address{line1, city, pincode}`, `items[]` |
| `sample_conversations.jsonl` | 300 conversations with `customer_turns` and a gold outcome. This is the eval set. |
| TMS sandbox (docs page) | Paginated NDR feed, shipment lookup, reattempt, address, payment-mode, rto, opt-out and pincode endpoints, plus a webhook and a test-NDR creator |

---

## 3. EDA findings and what each one changes

### 3.1 NDR events (n = 2,000)

**Data quality is clean. The challenge is conversational, not ETL.**
- No duplicate `ndr_id`, `awb` or phone number.
- All phones are valid 10-digit Indian mobiles.
- All pincodes are 6 digits.
- Every event is `payment_mode = COD`, and every order has one item with qty 1.
- Because the sandbox seeds clean data, the "pincode is wrong very often" problem from the call appears only in the conversations (3.2), not in the events. Do not assume event pincodes are serviceable. Validate them anyway.

**Reason mix:**

| Reason code | Count | Share | Remark(s) |
|---|---|---|---|
| CUSTOMER_NOT_REACHABLE | 757 | 37.9% | Phone switched off, no answer at door |
| ADDRESS_ISSUE | 462 | 23.1% | Pincode mismatch 176; house number missing 151; landmark needed 135 |
| FUTURE_DELIVERY_REQUESTED | 270 | 13.5% | Customer asked to come later |
| CUSTOMER_REFUSED | 266 | 13.3% | Refused at door 136; says not ordered 130 |
| COD_NOT_READY | 245 | 12.3% | Customer did not have cash |

- Roughly 38% of the load is "not reachable". This is the segment where the 30-minute outreach matters most, since the customer may not know a delivery was attempted.
- Attempt number splits about evenly (985 first attempts, 1,015 second). Second-attempt NDRs have less room for error, because another failure likely means RTO. **Prioritise `attempt_no = 2`** in the work queue.
- The mix of `reason_code` by `attempt_no` is flat (about 48-55% second attempts in every reason), so no reason needs special handling by attempt.

**Language and geography:**
- `preferred_language` is null for 30.6% of events (613). The rest: hi 33.8%, en 22.6%, ta 13.0%.
- Language follows city perfectly where it is set:
  - hi: Delhi, Mumbai, Patna, Lucknow, Jaipur
  - en: Bengaluru, Hyderabad, Pune
  - ta: Chennai, Coimbatore
- **Consequences:**
  - Do not treat `preferred_language` as the reply language. It has no "hinglish" value, but 88 of 300 gold conversations are Hinglish in Roman script. Detect language **per inbound message**.
  - For the first outbound message, use `preferred_language`, then a city default, then bilingual English+Hindi. Mumbai is tagged `hi`, but only the field says so, so a city default there is weak evidence.
- Every one of these 2,000 events needs a first message, so the language of the first message is a guess for about 30% of them.

**Value at stake:**
- COD ranges from INR 199 to 1,649, with a median of 899 and a total of INR 1,852,500.
- If every one of the 2,000 NDRs went to RTO, freight cost would be INR 300,000-400,000 (INR 150-200 each).
- Mean COD value is flat across reason codes (INR 912-950), so value does not help prioritise by reason.

**Arrival pattern:**
- NDRs span 120 hours (2026-12-11 to 2026-12-16), roughly 17 per hour on average, with no strong hourly peak in this sample.
- The sandbox says it re-stamps attempt times per key. That means the "30 minutes" target can only be tested with events created via `POST /v1/sandbox/ndr`.

### 3.2 Gold conversations (n = 300)

| Gold action | Count | Needs a TMS write? |
|---|---|---|
| reattempt | 97 | Yes (`/reattempt`) |
| address_update | 55 | Yes (`/address`, after pincode check) |
| prepaid | 31 | Yes (`/payment-mode`) |
| rto | 26 | Yes (`/rto`) |
| no_reply | 21 | No (one reminder, then hand to ops) |
| close_politely | 20 | No (abusive customer; no argument, offer ops contact) |
| redirect | 18 | No (off-topic; steer back to the delivery) |
| no_promise | 17 | No (asks for discount or refund; never promise) |
| opt_out | 15 | Yes (`/opt-out`), then silence |

Languages: en 94, hinglish 88, hi 69, ta 49. All nine actions occur in all four languages, but some cells are tiny (for example `no_promise` in English has 1 case).

**Findings that shape the design:**

1. **Substring matching on "stop" is wrong, and so is exact matching.**
   - 15 gold opt-outs: 14 are exactly `STOP`, and 1 is `stop bhejna band karo`, which is not an exact match.
   - 4 abusive messages contain the word "stop" and are *not* opt-outs, for example `You people are useless idiots, stop wasting my time`.
   - Rule-based "contains stop" would wrongly opt out those 4 customers and permanently silence them. Exact-match would miss the Hinglish one.
   - Opt-out detection therefore needs a classifier with explicit negative examples. Because opt-out is irreversible and a legal matter, the default for ambiguous cases should be to ask or hand to ops, never to guess.

2. **Re-attempt dates are relative words in four languages.**
   - Gold offsets are only 1 (47) and 2 (50): "tomorrow" / "kal" / "நாளை" and "day after tomorrow" / "parso" / "परसों".
   - Slots: afternoon 37, evening 34, morning 26.
   - The gold labels are relative offsets, so they never state a weekday. A Saturday "tomorrow" or a Friday "day after tomorrow" lands on a Sunday, and the gold set has no case that tests this. Compute the date in code (IST) and check the Sunday and 0-3 day window **before** writing. If the requested day is a Sunday, offer the nearest valid day. Do not leave this to the LLM.
   - The sample also never exercises offset 0 or 3, so the bounds need synthetic tests.

3. **Bad pincodes are a scripted trap.**
   - 11 of 55 address updates (20%) first give a pincode that must be rejected.
   - The bad pincodes are truncated by one digit (`40002` → `400021`, `11001` → `110016`), and the customer corrects them in the next turn ("Sorry, 400021 hai").
   - The agent must call `GET /v1/pincodes/{pincode}` before every address write, reject the bad one, and ask again. Never write first and repair later.
   - Three-turn conversations (11) are exactly these cases. Plan for multi-turn state.

4. **Confirmation turns are formulaic.**
   - 198 conversations have 2 turns. The second turn is almost always a confirmation ("Yes, correct" / "Haan sahi hai" / "हाँ, सही है" / "ஆம், சரி").
   - So the design should be propose, confirm, then write. Writes happen only after the customer confirms.
   - Cases where the customer *rejects* the confirmation are not in the sample. Test them.

5. **Several actions need no write.**
   - 76 of 300 conversations (close_politely, redirect, no_promise, opt_out except the opt-out call, no_reply) should produce no re-attempt, address or RTO write. The eval must assert "no write-back" on these, not only check correct writes.
   - `no_promise` expects the agent to offer a re-attempt or a return instead of a discount or refund. It also appears under COD_NOT_READY (6), which is exactly the "offer discount to save the order" mistake from the call.

6. **"I never ordered this" means RTO, without arguing.** All 26 `rto` cases map to the CUSTOMER_REFUSED reason code. The related events (130 "Customer says not ordered") are a large share of the refused volume.

7. **The sample is highly templated.** Only 130 unique customer-turn sequences exist among 300 conversations (about 43%), and some first turns repeat 8 times. A model can look perfect here and still fail on real customers. Treat the 300 as a **regression set**, not a performance estimate. We need extra held-out paraphrases, typos, mixed-script messages and multi-intent messages, written by native speakers.

8. **Conversations include a `reason_code` but not a clean one-to-one outcome.** For example, 9 opt-outs occur under CUSTOMER_NOT_REACHABLE and 6 under ADDRESS_ISSUE. Customers say STOP under any reason, so opt-out and abuse handling must run **before** any reason-specific flow.

---

## 4. Requirements and rules (each one is enforced in code)

| # | Rule | Source | Enforcement point |
|---|---|---|---|
| R1 | First contact within 30 min of the failed attempt | Brief | Poller schedule and queue priority |
| R2 | Reply in the customer's language and script | Brief, call | Per-message language detection |
| R3 | Re-attempt: today to +3 days, no Sunday, slots morning/afternoon/evening, IST | Brief, docs | Deterministic date validator before write |
| R4 | Never double-book a re-attempt | Brief, call | `Idempotency-Key` on every write, plus one-write-per-NDR state |
| R5 | Check pincode before writing address | Call | Pincode tool call is a precondition of `/address` |
| R6 | Address needs house number, landmark and pincode | Call | Slot-filling checklist |
| R7 | STOP means `/opt-out` and never message again | Brief, call | Suppression list checked before **every** outbound send |
| R8 | No refunds, discounts or free-delivery promises | Brief, call | Output filter plus LLM instruction |
| R9 | One reminder for silence, then hand to ops | Call | Timer state; second timeout creates an ops task |
| R10 | "Never ordered" insisted on: RTO, no argument | Call | Intent rule |
| R11 | Abuse: end politely, offer ops contact, no write-back | Call, gold | Intent rule |
| R12 | No customer phone or address in third-party AI logs | Brief, call | Tokenise PII before any LLM call; redact logs |
| R13 | Desk sees everything and can take over | Brief, call | Ops console, bot pause on takeover |
| R14 | COD not ready: switch to prepaid, TMS sends the link | Call | `/payment-mode` call; the agent does not send its own link |
| R15 | Do not break the sandbox | Brief | Rate limiter at or below 30 req/min per key, backoff |

---

## 5. Proposed architecture

```
 TMS /v1/ndr (poll, source of truth)  +  webhook (accelerator, may drop)
                      |
                 [Ingest]  dedupe on ndr_id, priority queue, rate limiter (<30/min)
                      |
              [Conversation engine]  one state machine per NDR
                      |        \
          [LLM adapter]         [Guards: date, pincode, suppression, promise filter]
     (PII tokenised in/out)               |
                      |             [TMS writer]  Idempotency-Key = hash(ndr_id, action, params)
              [Channel adapter]             |
        (WhatsApp or simulated)        TMS sandbox
                      |
      [Store]  conversations, messages, outcomes, suppression list, audit, cost
                      |
             [Ops console]  list, transcript, take over, rescue count, cost per rescue
```

**Key design decisions:**

| Decision | Choice | Why |
|---|---|---|
| Who decides TMS writes | A deterministic state machine. The LLM only extracts intent and fields and drafts wording. | Prevents the LLM from double-booking, writing past the 3-day window or promising discounts. |
| Idempotency | Key derived from `ndr_id` + action + canonical params; one write per NDR per action in our own store as well | The TMS dedupes only if a key is sent. We do not rely on it alone. |
| Retry policy | Retry reads on 5xx with backoff. Retry writes **only** with the same idempotency key. After an ambiguous write failure, read the shipment back before trying again. | Avoids the vendor incident from last quarter. |
| Polling vs webhook | Poll as the source of truth, webhook only to cut latency | The webhook drops events (Karan). |
| PII | Replace name, phone and address with tokens before any model call. Logs hold tokens only. Restore only in the channel adapter. | Legal constraint (R12). |
| Opt-out | Suppression list checked in the channel adapter, so no code path can bypass it | Legal constraint (R7). |
| Language | Per-message detection (en, hi, hinglish, ta). Reply in the script the customer used. | `preferred_language` is missing for 30.6% and has no Hinglish value. |
| Ops takeover | Takeover sets the conversation to `HUMAN`, so the bot stops sending and writing | Brief. |

**Rate-limit budget:** Each conversation needs about 3-5 TMS calls (shipment lookup, pincode check, one write, a read-back). Polling adds more. Over 2,000 NDRs this is on the order of 6,000-10,000 calls, which at 30 per minute is **roughly 3-6 hours** per key. This is workable for a pilot but means the 30-minute SLA needs priority ordering (second attempts and not-reachable first) and caching of reads. These are estimates, not measurements.

**Cost per rescue:** At the stated INR 10 ceiling and a 70% rescue rate, the all-in budget is about **INR 7 per conversation** (10 x 0.7), covering LLM tokens and messaging fees. The messaging fee is unknown (it depends on the channel) and may use up much of this. Token cost per conversation has not been measured yet and will be reported as measured.

---

## 6. Evaluation plan

1. **Gold replay:** run all 300 conversations through the agent against a fake TMS. Score:
   - action match (9 classes)
   - re-attempt `day_offset` and `slot`
   - address `line1`, `landmark` and `pincode`
   - that the `must_reject_pincode` value was rejected before the corrected one was written
   - zero writes on the no-write actions
2. **Rule-violation checks** (must be 0, not a percentage):
   - a message sent after opt-out
   - a promise of refund, discount or free delivery
   - a write outside the date window or on a Sunday
   - two writes for one NDR
   - PII in any logged model request
3. **Held-out set:** about 150 additional conversations (paraphrases, typos, mixed scripts, rejected confirmations, Sunday and boundary dates, multi-intent messages, injection attempts), written by native speakers for hi and ta. The 300 gold set is too templated to be the only measure (finding 7).
4. **Sandbox integration tests:** flaky 500s, 429s, duplicate delivery of the same write (must dedupe), and webhook-dropped events (poller must catch them).
5. **Load and SLA test:** create NDRs with `POST /v1/sandbox/ndr` and measure time from creation to first message.

---

## 7. Plan (5-day placement)

| Day | Work | Exit check |
|---|---|---|
| 1 | M1: discovery, EDA, plan (this document). Create sandbox key and probe the API (flakiness, rate limit, idempotency behaviour). | Sign-off on the open questions in section 9 |
| 2 | Ingest, rate limiter, TMS client with idempotent writes, guards (date, pincode, suppression), PII tokeniser | Unit tests pass; duplicate-write test shows a single re-attempt |
| 3 | Conversation engine and LLM adapter for en, hinglish, hi, ta; simulated channel | Gold replay run with measured scores |
| 4 | Ops console (list, transcript, takeover, rescue count, cost per rescue); reminder and ops hand-off | Walk-through of the desk workflow |
| 5 | Held-out eval, fixes, documentation, deployment notes, Friday demo | Written results, known limits, rollback steps |

---

## 8. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Hindi-script and Tamil extraction errors | Wrong date, slot or address written | Confirm before write; native-speaker held-out set; hand to ops on low confidence |
| Wrongly detected opt-out (or a missed one) | Legal breach or lost customer | Classifier with negatives (finding 1); ask or hand to ops when unsure |
| Sandbox flakiness plus 30/min limit | Missed 30-minute SLA | Priority queue, read caching, backoff, idempotent writes |
| Templated gold set hides weaknesses | Overstated accuracy | Held-out set; report both numbers separately |
| Messaging fee exceeds INR 10 budget | Finance objection | Measure per-conversation cost early; the cost view is on the Friday screen |
| Customer insists on a discount | Brand billing risk | Output filter and `no_promise` eval cases |
| Wrong address written from a customer typo | Failed re-attempt | Confirm turn; pincode check; read back |
| "Rescued" is undefined | Unclear success reporting | Agree the definition (section 1) |

---

## 9. Open questions (need an answer before build)

1. **Channel:** is it WhatsApp (with a provider and approved templates, since a business-initiated message outside a 24-hour window usually needs a template), or should the pilot use a simulated channel for Friday? No messaging provider is in the pack.
2. **LLM provider:** which provider and region are acceptable? The no-PII-in-third-party-logs rule depends on this.
3. **Rescue definition:** write accepted by the TMS, or delivered after re-attempt?
4. **Failed re-attempt:** if the second attempt also fails, should the agent contact the customer again, or hand straight to the desk?
5. **Consent and sending hours:** are there quiet hours (for example no messages overnight)? The events arrive around the clock.
6. **Brand-specific tone or rules:** do the 10 brands need different wording or different "no promise" lists?
7. **Prepaid flow:** `/payment-mode` is documented, but does the TMS confirm payment back to us? If not, "prepaid" success cannot be verified.
8. **Sandbox key:** approval to run `POST /v1/sandbox/tenants` (an external change).

---

## 10. What is not yet known

- Sandbox latency, error rate and exact idempotency behaviour. These are untested and described only from the call.
- LLM token cost and latency per conversation.
- Real customer message variety beyond the templated sample.
- Whether the live webhook and the poll ever disagree.
