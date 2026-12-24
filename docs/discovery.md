# Discovery: Dellivery NDR Rescue pilot

Builds on `M1_Discovery_and_Plan.md`. Open questions and tensions: `docs/decisions.md`.

## Users
- **Ritu (ops head, client):** needs rescued shipments, cost per rescue, no billing or legal surprises.
- **NDR desk (Fatima; 40 people):** need every conversation visible, takeover, and a queue of what needs a human.
- **End customers:** COD buyers writing in English, Hinglish, Hindi or Tamil; some angry, off-topic or saying they never ordered.
- **Karan (TMS):** owns the TMS; needs no duplicate writes and a respected rate limit.

## Today's process
About 18% of COD shipments fail the first attempt. The desk calls from a spreadsheet and reaches about 35% of customers, usually after the courier has marked the shipment for return. Each RTO costs the brand INR 150-200.

Sample data (2,000 NDRs): not reachable 757, address issue 462, future delivery 270, refused or not ordered 266, COD not ready 245. 1,015 are second attempts (work these first). 613 have no preferred language.

## Success metrics (4 weeks, pilot brands)
"Rescued (scheduled)" = a re-attempt, address fix or prepaid switch confirmed by the TMS. "Rescued (delivered)" = that shipment is then delivered. Never report one as the other.

| Metric | Formula | Data source | Baseline | Target | Sandbox cannot prove |
|---|---|---|---|---|---|
| RTO rate | NDR shipments ending RTO / NDR shipments ending RTO or delivered | TMS final status | 31% (brief; denominator unconfirmed) | < 24% | The rate: no real couriers or customers |
| Re-attempt success | Delivered / agreed re-attempts that reached delivered or failed | Outbox joined to TMS status | Not given; pull prior 4 weeks | > 70% | That any re-attempt is delivered |
| Median time to resolve | median(TMS-confirmed outcome time - `attempted_at`) | Timeline | Not given | < 2 h | Real customers' reply delay |
| Cost per rescue | (LLM + messaging fees) / rescued shipments | LLM usage log, channel invoice | Not given | <= Rs 10 | Messaging fee (web chat is free); real conversation length |

Report beside the median: share of NDRs still unresolved, so it cannot look good by ignoring them. Cost uses "delivered" in the pilot and "scheduled" (labelled) until delivery data exists.

**Console counts (M5):**
- Contacted = NDRs with an outbound message / NDRs ingested.
- Replied = NDRs with a customer reply / contacted (nearest to today's 35% "reach").
- Resolved = confirmed re-attempt, address, prepaid, RTO or opt-out / contacted.
- Rescued % = rescued (scheduled) / contacted.
- Time to resolve = median as above.
- Also: time to first contact (target 30 min).

**What a sandbox can prove:** correct TMS writes, no double booking under lost responses, outcome accuracy on the 300 samples and a held-out set, delay from a created NDR to first message, LLM cost per test conversation.

## Scope
- Ingest NDRs by polling, with webhook as a speed-up; dedupe.
- Agent on a WhatsApp-style web chat: opening per reason code; English, Hinglish, Hindi, Tamil; confirm before writing.
- Outcomes: new slot (today to +3, no Sunday), corrected address (house/line, landmark, serviceable pincode), prepaid switch (TMS sends link), RTO.
- One reminder, then ops. Abuse: close politely. Off-topic: steer back. Discount or refund asks: never promise.
- STOP: opt out, confirm once, then silence.
- Idempotent write-back, per-shipment timeline.
- Console: list, filters, conversation, takeover, metrics.
- PII masked before any LLM call and in logs; eval hooks behind a flag.

## Non-scope
- Real WhatsApp provider (web chat is allowed by the requirements).
- Voice calls (bonus; only if everything mandatory passes).
- Discounts, refunds, compensation, or any offer.
- Payment collection or payment confirmation; our own payment links.
- Second re-attempt or change of mind by the agent (goes to a human).
- Desk staffing, courier routing, brand-facing dashboards.

## Risks
| Risk | Mitigation |
|---|---|
| Double reschedule after a timeout or 500 | One outbox, stored idempotency key, reconcile before retry |
| Wrong date, slot or address written, especially Hindi or Tamil | Confirm turn; date and pincode checks in code; ask when unsure; native-speaker review (not yet arranged) |
| Opt-out missed or wrongly applied ("stop wasting my time") | Intent rules with near-miss tests; suppression check before every send |
| PII reaches an LLM or log | Local extraction and placeholders; skip the LLM when unsure |
| Wrong RTO (someone else in the house ordered) | Confirm once; flag in console for desk review |
| Templated samples overstate accuracy (130 unique turn sequences in 300) | Held-out set, reported separately |
| 30/min limit or outage delays outreach | Shared limiter: writes, then live chats, then polling |
| Night-time messaging annoys customers or breaks legal rules | Proposed send window; needs client and legal answer |
| RTO change cannot be attributed to the agent | Agree a comparison group before rollout |
| About 3 days to build and deploy | Walking skeleton deployed first; cut order in `docs/backlog.md` |
