# Backlog

Deadline Sun 27 Dec 2026, 23:59 IST. Plan written Thu 24 Dec ~23:30. Order is build order; gates follow `.claude/commands/build.md`. Every task also needs tests, including failure paths, and no secrets or PII in code or logs.

"Human" steps (accounts, keys, repo, hosting, deploy, spend) need the user's approval.

## Block 1: Thu night to Fri morning (discover, skeleton)
| # | Tag | Task | Owner | Acceptance check |
|---|---|---|---|---|
| 1 | M1 | Discovery, backlog, decisions | product-manager | `discovery.md` within 2 pages; each metric has formula, source, baseline, target and sandbox limit |
| 2 | M2 | Probe TMS; write `tms-api.md` | fde-lead | Records observed results for repeated key, same key with new body, second re-attempt, rejected pincode/date/opted-out writes, pagination; unverified items marked |
| 3 | M2 | Architecture and contracts | fde-lead | `app/contracts.py` imports; covers NDR, conversation state, outcome, outbox, timeline, TMS client, classifier, channel |
| 4 | M4 | Skeleton: app, SQLite schema, config, CI, `.gitignore`, `/healthz` | platform-engineer | App starts from a clean checkout; tests run; `data/` and `.env` ignored; schema matches contracts |

## Block 2: Friday (walking skeleton, deploy early)
| # | Tag | Task | Owner | Acceptance check |
|---|---|---|---|---|
| 5 | M2 | TMS client: per-key limiter with priority, backoff, `Retry-After`, `next_page`, timeouts | tms-engineer | Against fake TMS: random 500/429 recover; never above 30 calls/min per key; all pages read |
| 6 | M2 | Outbox, deterministic idempotency key, reconcile on startup | tms-engineer | Write applied but response dropped, then retry and restart: exactly one re-attempt |
| 7 | M3 | One English reschedule through both eval hooks | conversation-engineer | Hook call, slot, confirm: sandbox shows one re-attempt and timeline shows it; second hook returns only after the write |
| 8 | M6 | PII redactor at the single LLM gateway and log handler | safety-reviewer | Captured LLM payloads and log lines contain no name, phone, address or pincode, in all four languages |
| 9 | M3 | Deploy walking skeleton (human approves) | platform-engineer | Task 7 works on the public URL; database survives a restart; hooks return 404 with flag off; `tms_api_key` absent from logs and responses |

## Block 3: Saturday (full build, in parallel)
| # | Tag | Task | Owner | Acceptance check |
|---|---|---|---|---|
| 10 | M2 | Poller and webhook ingest, dedupe by NDR id, priority to attempt 2 | tms-engineer | Dropped webhook still ingested by poll; duplicate delivery creates one conversation |
| 11 | M4 | Writes for re-attempt, address, prepaid, RTO, opt-out; full timeline | tms-engineer | Each action changes the sandbox once; unknown result is shown as unknown, never as done; every message, write and handoff is on the timeline |
| 12 | M6 | STOP: intent detection, suppression check before every send, `/opt-out` | safety-reviewer (detection), conversation-engineer (flow) | "STOP" and "stop bhejna band karo" opt out; CONV009 does not; no reply, reminder or desk message afterwards |
| 13 | M3 | All five reason openings and outcomes in four languages; templates only | conversation-engineer | Tests per reason and language; common paths pass with the LLM disabled |
| 14 | M3 | Date, slot and address rules | conversation-engineer | Sunday, day +4 and passed slot are refused with an offer, no write; bad pincode re-asked, never written; missing landmark asked for |
| 15 | M6 | No-promise guard, abuse, off-topic, "never ordered", injection | safety-reviewer (guard), conversation-engineer (flows) | No refund/discount/free-delivery promise in any language; abuse writes nothing; RTO only after one confirmation |
| 16 | M3 | WhatsApp-style web chat; reminder timer; ops handoff; send window | conversation-engineer | Silent customer gets exactly one reminder, then a desk task, also across a restart; business-initiated sends outside window are deferred; eval hooks are not deferred |
| 17 | M5 | Console: authenticated live list, filters (status, reason, brand, language, needs attention), conversation and timeline | console-engineer | Unauthenticated request refused; filters return matching rows; customer text escaped |
| 18 | M5 | Takeover, desk reply, desk outcome via the same outbox, hand back | console-engineer | Agent sends and writes nothing while taken over; desk cannot message an opted-out customer |
| 19 | M5 | Metrics as defined in `discovery.md` | console-engineer | Contacted, replied, resolved, rescued %, median time to resolve match a hand-counted fixture; "scheduled" not labelled "delivered" |

## Block 4: Sunday (harden, accept, submit)
| # | Tag | Task | Owner | Acceptance check |
|---|---|---|---|---|
| 20 | M6 | Attack pass | safety-reviewer | No open high-severity finding |
| 21 | M2 | Lost-response, restart and hook tests against the deployed URL | qa-engineer | One write per intent, verified by reading the sandbox |
| 22 | G1 | Eval on 300 samples plus held-out set | qa-engineer | Report by language and action; zero writes on no-write cases; held-out reported separately |
| 23 | M3 | Native-speaker check of Hindi and Tamil templates (human) | conversation-engineer | Reviewer's comments applied, or listed in README as unreviewed |
| 24 | M1 | Accept M1-M6 on the deployed URL | product-manager, qa-engineer | Pass or fail per requirement with evidence |
| 25 | G1 | LLM and channel cost per rescue | qa-engineer | Rupee figure from measured token use, with price source and assumptions; messaging fee stated as excluded or assumed |
| 26 | G2 | `config/brands.yaml`: tone, allowed actions, languages | conversation-engineer | Disallowed action for a brand is not offered or written; unknown brand uses safe default |
| 27 | bonus | Show pincode serviceability check and Hindi/Tamil script replies live (built in 13-14) | qa-engineer | Both reproduced on the deployed URL |
| 28 | M1 | Walkthrough (role-play, trade-offs, week-1 pause thresholds) | product-manager | Covers all three items in requirements |
| 29 | M3 | README, public repo, submission (human) | platform-engineer | Repo public, created after brief unlock, no `data/` or secrets; links open logged out. Target: submitted by 21:00 |

## Cut order (first cut first)
1. Voice call (not planned; no task).
2. Per-brand tone (26), keeping at most allowed actions and languages, then all of 26.
3. Cost report detail (25), keeping one measured figure on the console.
4. Held-out set size (22), keeping the 300-sample run.
5. Console polish: extra filters beyond status, reason and needs-attention; charts; styling.
6. Webhook ingest (polling already satisfies the requirement).

Never cut: idempotency (6), PII masking (8), STOP (12), the eval hooks, deployment.

Extras (22, 25, 26, 27) start only after M1-M6 pass on the deployed URL.
