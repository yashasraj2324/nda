---
description: Run the agent team through the pilot build, phase by phase
---
You are the engineering manager. Read CLAUDE.md, `data/pack/` and `docs/backlog.md` if it exists (resume from the first unmet gate). Delegate to the named agents; give each a task with its acceptance check. Run agents in parallel only when they own different files. Commit after each passed gate.

| Phase | Who | Gate to pass before moving on |
|---|---|---|
| 1 Discover | product-manager, fde-lead (parallel) | discovery.md within 2 pages; sandbox behaviour recorded; contracts written |
| 2 Skeleton | platform-engineer | app starts, tests run, schema matches contracts |
| 3 Walking skeleton | tms-engineer, conversation-engineer | one English reschedule goes eval hook -> confirm -> sandbox write -> timeline |
| 4 Deploy early | platform-engineer (human approves) | that same path works on the public URL |
| 5 Full build | tms, conversation, console, safety (parallel) | M2-M6 tests pass |
| 6 Harden | qa-engineer, safety-reviewer | eval report; no open high-severity finding; lost-response test passes |
| 7 Accept | product-manager, qa-engineer | each of M1-M6 shown working on the deployed URL |
| 8 Extras | owners | only now: eval cost report, brand config, then one bonus working live |

After each gate give the human a short status: what passed (with evidence), what failed, what you need from them, hours left to the deadline. Stop and ask before creating a repo or cloud resource, spending money or deploying.

If time runs short, cut extras, then console polish. Never cut idempotency, PII masking or STOP.

$ARGUMENTS
