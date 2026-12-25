# Decisions

## 1. Trade-offs

| # | Decision | Rejected | Why rejected / cost accepted |
|---|---|---|---|
| D1 | WhatsApp-style web chat; no real WhatsApp provider (the requirements allow this) | WhatsApp Business provider; Twilio sandbox; Telegram in place of the web chat (see D18) | Onboarding and templates add risk in ~3 days. Cost: delivery, fees and real reply behaviour are unproven |
| D2 | Build the two eval hooks exactly as specified, on the same code path as chat, behind `ENABLE_EVAL_HOOKS=1` (required for grading) | Separate test path; always on | A separate path would test something else; always-on exposes a public endpoint in production. Cost: while on, the hooks are public and can consume LLM budget |
| D3 | Deterministic code decides actions; LLM only classifies and extracts into a schema | LLM agent with TMS tools | Can double-book, break the date window or promise discounts |
| D4 | Replies from reviewed templates | LLM drafts wording (proposed in the earlier plan) | Free text can contain a promise; CLAUDE.md forbids it. Cost: stiffer replies |
| D5 | Rules first; common paths work with no LLM | LLM on every turn | Cost, latency, outage and PII exposure |
| D6 | Extract address, pincode and phone locally; placeholders before any LLM call; skip the LLM when unsure | Send raw text under a provider data agreement | Brief and legal forbid it. Cost: weaker understanding of messy addresses; more desk handoffs |
| D7 | One outbox; key from tenant, NDR, action, canonical payload; unknown writes reconciled | Fire and retry; rely on TMS dedupe alone | Caused the double reschedule last quarter |
| D8 | One confirmed re-attempt per NDR; changes go to a human | Let the agent reschedule again | Double-booking penalises couriers. Cost: desk work |
| D9 | Confirm before every TMS write except opt-out | Write on first message; confirm opt-out too | A misread date costs a failed attempt; asking someone who said STOP to confirm risks messaging them again |
| D10 | Ambiguous STOP: ask or hand to ops | Substring "stop"; exact match only | Substring silences angry customers who did not opt out; exact match misses `stop bhejna band karo` |
| D11 | Poll as source of truth, webhook as accelerator | Webhook only | Karan: it drops events |
| D12 | Null `preferred_language`: open bilingual (English plus Tamil for Chennai and Coimbatore, else Hindi), then follow the customer's message | English only; city default alone | 613 of 2,000 have no language; a wrong-language opener loses the customer |
| D13 | Show "rescue scheduled" separately from "delivered" | Count every write as rescued | Overstates results to Ritu |
| D14 | One service, FastAPI and SQLite, server-rendered console, hosted on the Railway free trial: one instance with a persistent volume, no card | Separate workers, hosted database, single-page app | Too much to build and run in 3 days. Cost: one instance only; the trial is $5 of credit once, for 30 days, with a 0.5 GB volume, and the service stops when the credit ends. Pilot hosting only. Verified 25 Dec on https://ndr-production.up.railway.app with the walking-skeleton version: the English reschedule passed with a real sandbox write, and data survived a redeploy. The later M2-M6 code and Telegram are not deployed |
| D15 | Proposed (fde-lead to confirm in architecture): keep an eval conversation's `tms_api_key` server-side, never logged or returned | Memory only | An unknown write could not be reconciled after a restart. Cost: a secret on disk |
| D16 | Pincode check and Hindi/Tamil script replies are built as part of M3 | Treat as later bonus work | M3 needs them anyway; they are only claimed as bonus once shown live |
| D17 | No voice call | Build it for the extra points | Depends on a voice provider and PII review; mandatory items come first |
| D18 | A Telegram bot is a second customer channel beside the web chat, for the pilot demo. A bot cannot message a customer first, so the customer must open a deep link | Telegram as the only channel or as the rollout channel | The web chat stays the baseline. A real rollout needs the WhatsApp Business API, with approved message templates and customer opt-in, to reach customers first. Cost: a second channel to maintain; the demo does not prove proactive reach |
| D19 | The chat model stays optional: no live NVIDIA call has succeeded | Make the service depend on it | Rules and templates carry the common paths (D5). Model quality, latency and cost are unproven |

## 2. Tensions in the brief
1. **30-minute reach vs 30 calls/min.** A page carries 50 NDRs, so reading 2,000 takes 40 calls (over 1 minute of allowance). Steady arrival looks manageable (the sample averages about 17 NDRs an hour), but a backlog is not: at 3-5 calls per resolved NDR (estimate), 2,000 need roughly 3-6 hours. So 30 minutes applies to first contact, not resolution, and writes outrank polling. Real peak volume is unknown.
2. **30-minute reach vs quiet hours.** Nobody mentioned sending hours. A night NDR cannot meet both.
3. **31% RTO vs 18% first-attempt failure.** 31% cannot be RTO over all COD shipments if only 18% fail first time, unless pilot brands are far worse than average. The denominator must be confirmed.
4. **Median under 2 hours vs customer silence and the reminder.** The clock runs while we wait, and overnight.
5. **4-week outcome targets vs a sandbox pilot.** Delivery outcomes cannot be shown before a real rollout.
6. **"Reach in their language" vs 30.6% with no language** and no Hinglish value in the field.
7. **Rs 10 per rescue vs unknown messaging fees.** The web chat hides the largest possible cost.
8. **"Today" re-attempts and Sundays.** A slot may already have passed, and today+3 can be a Sunday (from Thu 24 Dec it is Sun 27 Dec).

## 3. Open questions and working assumptions

| # | Question | Assumption we proceed on |
|---|---|---|
| Q1 | What hours may we message? Legal consent basis? | Opening messages and reminders only 09:00-21:00 IST, configurable; replies to an inbound message any time; consent exists for delivery messages |
| Q2 | How long before the reminder, and before handoff? | Reminder after 2 h, handoff 2 h after that, both configurable |
| Q3 | What is the denominator of 31%, which brands are in the pilot, and is there a comparison group? | NDR shipments with a final status; all brands in the data |
| Q4 | What counts as rescued? | As in `discovery.md`: scheduled and delivered reported separately |
| Q5 | Does Rs 10 include messaging fees, hosting and desk time? | LLM plus messaging; hosting and desk time reported separately |
| Q6 | Does an address fix also need a re-attempt booked? | Book one only when the customer agrees a slot; verify TMS behaviour |
| Q7 | Does the TMS confirm that a prepaid link was paid? | No; we report "link requested", not "paid" |
| Q8 | Does STOP cover all brands and shipments for that phone? May the desk still phone them? | All messages to that phone within the tenant; desk calls are the client's decision, the console sends nothing |
| Q9 | Customer changes their mind after a confirmed re-attempt, or the second attempt fails? | Hand to the desk; a new NDR id starts a new conversation unless opted out |
| Q10 | What ops contact do we give angry customers? | A configurable placeholder; we will not invent a number |
| Q11 | Which LLM provider and region, and what budget? | Provider is configurable; the user supplies the key; the system works without it |
| Q12 | Courier holidays besides Sunday? | None |
| Q13 | Who reviews Hindi and Tamil wording? | The user arranges it; otherwise marked unreviewed |

## 4. Dependencies
CLAUDE.md requires a reason here for each added dependency. Base stack (FastAPI, SQLite, pytest) is given. Owners report additions to the engineering manager for this list.
