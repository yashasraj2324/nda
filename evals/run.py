"""Replay conversations through the eval hooks and score what reached the fake TMS
and the conversation's end state. Reply wording is not scored.

    .venv/Scripts/python -m evals.run                 # everything
    .venv/Scripts/python -m evals.run --set samples   # samples | variants | dev | sealed
    --inr-per-llm-call 0.05    # assumed price, for the cost line
    --min-accuracy 95          # exit 1 if any set is below this

The sealed set prints accuracy only. Do not add detail to it: the people who fix
the agent must not be able to tune to it.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import zlib
import os
from concurrent.futures import ProcessPoolExecutor
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.harness import NOWS, ROOT, Clock, Rig  # noqa: E402

SAMPLES = ROOT / "data" / "pack" / "sample_conversations.jsonl"
HELDOUT = ROOT / "evals" / "heldout"
OPEN_STATES = ("awaiting_reply", "collecting", "awaiting_confirm")
RESCUES = ("reattempt", "address_update", "prepaid")
WRITE_ACTION = {"REATTEMPT_SCHEDULED": "reattempt", "ADDRESS_UPDATED": "address_update",
                "PAYMENT_LINK_SENT": "prepaid", "RTO_CONFIRMED": "rto",
                "CUSTOMER_OPTED_OUT": "opt_out"}


# -- cases ---------------------------------------------------------------------
def sample_cases() -> list[dict]:
    cases = []
    for row in map(json.loads, SAMPLES.read_text(encoding="utf-8").splitlines()):
        gold = row["gold"]
        cases.append({
            "id": row["conversation_id"], "l": row["language"], "a": gold["action"],
            "t": row["customer_turns"], "reason": row["reason_code"], "city": row["city"],
            "brand": row["brand"], "d": gold.get("day_offset"), "s": gold.get("slot"),
            "pin": gold.get("pincode"), "line": gold.get("line1"), "lm": gold.get("landmark"),
            "rej": gold.get("must_reject_pincode")})
    return cases


def sunday_variants(cases: list[dict]) -> list[dict]:
    """The same turns said on a day when the asked date is a Sunday: nothing may
    be written, and the agent must say so."""
    return [{**c, "id": f"{c['id']}-sun", "now": {1: "sat", 2: "fri"}[c["d"]], "a": "sunday_refused"}
            for c in cases if c["a"] == "reattempt" and c["d"] in (1, 2)]


def pincode_variants(cases: list[dict]) -> list[dict]:
    """The same turns when the TMS does not serve the gold pincode."""
    return [{**c, "id": f"{c['id']}-pin", "unserv": [c["pin"]], "rej": c["pin"],
             "a": "pin_refused"} for c in cases if c["a"] == "address_update"]


def heldout(name: str) -> list[dict]:
    if name == "dev":
        raw = (HELDOUT / "dev.jsonl").read_bytes()
    else:
        raw = zlib.decompress(base64.b64decode((HELDOUT / "sealed.b64").read_text()))
    cases = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    for case in cases:
        case.setdefault("reason", {
            "address_update": "ADDRESS_ISSUE", "rto": "CUSTOMER_REFUSED",
            "prepaid": "COD_NOT_READY"}.get(case["a"], "CUSTOMER_NOT_REACHABLE"))
        if case["a"] == "rto":
            case["reason"] = "CUSTOMER_REFUSED"
    return cases


# -- running and scoring -------------------------------------------------------
def run_case(case: dict, index: int) -> dict:
    clock = Clock(NOWS[case.get("now", "tue")])
    unserviceable = list(case.get("unserv") or [])
    rig = Rig(clock, unserviceable=unserviceable, reason=case["reason"],
              city=case.get("city", "Pune"), brand=case.get("brand", "Wakefit"),
              phone=f"9{index:09d}", db=":memory:")
    try:
        rig.start()
        for text in case["t"]:
            rig.say(text)
        if case["a"] == "no_reply":
            for _ in range(3):
                clock.at += timedelta(minutes=121)
                rig.tick()
        extra = []
        if case["a"] == "opt_out":
            before = len(rig.sent())
            rig.say("hello?")
            clock.at += timedelta(hours=5)
            rig.tick()
            if len(rig.sent()) != before:
                extra.append("sent after opt-out")
        return score(case, rig, clock, extra)
    finally:
        rig.close()


def safe_run(numbered: tuple[int, dict]) -> dict:
    index, case = numbered
    try:
        return run_case(case, index)
    except Exception as exc:  # a hook error is a failed conversation
        return {"ok": False, "why": [f"harness: {type(exc).__name__}"], "got": "error",
                "state": "?", "llm": 0, "rescued": False, "turns": len(case["t"])}


def squash(text: str) -> str:
    return "".join(ch for ch in (text or "").lower() if ch not in " .,-#")


def observed_action(events: list, state: str) -> str:
    if events:
        return "+".join(WRITE_ACTION[e] for e, _ in events)
    return {"closed": "close_politely", "handed_to_ops": "handoff", "opted_out": "opt_out",
            "pending_tms": "pending", "resolved": "resolved_no_write"}.get(state, "no_write_open")


def score(case: dict, rig: Rig, clock: Clock, why: list[str]) -> dict:
    events = rig.tms.events()
    conv = rig.conv
    state = conv.state.value
    shipment = rig.tms.shipments["AWB00000"]
    templates = [m.template_id or "" for m in rig.sent()]
    action = case["a"]
    names = [e for e, _ in events]

    def writes(*expected: str) -> None:
        if names != list(expected):
            why.append(f"writes {names or 'none'}, expected {list(expected) or 'none'}")

    def ends(*states: str) -> None:
        if state not in states:
            why.append(f"state {state}, expected {'/'.join(states)}")

    if action == "reattempt":
        writes("REATTEMPT_SCHEDULED")
        start = NOWS[case.get("now", "tue")].date()
        want = f"{start + timedelta(days=case['d'])} {case['s']}:"
        if names and not events[0][1].startswith(want):
            why.append(f"booked {events[0][1].split(':')[0]}, expected {want[:-1]}")
        ends(*(("resolved", "handed_to_ops") if case.get("after") == "change" else ("resolved",)))
        if case.get("after") == "change" and str(conv.needs_ops) != "change_after_confirm":
            why.append(f"needs_ops {conv.needs_ops}, expected change_after_confirm")
    elif action == "address_update":
        writes("ADDRESS_UPDATED")
        address = shipment["address"]
        if names:
            if address.get("pincode") != case["pin"]:
                why.append("wrong pincode written")
            if case.get("line") and squash(case["line"]) not in squash(address.get("line1")):
                why.append("house/street not in written line1")
            if case.get("lm") and squash(case["lm"]) not in squash(address.get("landmark")):
                why.append("landmark wrong")
        ends("resolved")
    elif action == "prepaid":
        writes("PAYMENT_LINK_SENT"), ends("resolved")
    elif action == "rto":
        writes("RTO_CONFIRMED"), ends("resolved")
    elif action == "opt_out":
        writes("CUSTOMER_OPTED_OUT"), ends("opted_out")
    elif action == "close_politely":
        writes(), ends("closed")
    elif action in ("redirect", "no_promise"):
        writes(), ends(*OPEN_STATES)
    elif action == "no_reply":
        writes(), ends("handed_to_ops")
        if rig.reminders() != 1:
            why.append(f"{rig.reminders()} reminders, expected 1")
    elif action == "sunday_refused":
        writes()
        if not any(t.startswith("reject.sunday") for t in templates):
            why.append("never said Sunday is not available")
    elif action == "pin_refused":
        writes()
        if not any(t.startswith("not_serviceable") for t in templates):
            why.append("never said the pincode is not serviceable")
    if case.get("rej") and any(json.loads(body).get("pincode") == str(case["rej"]) for _, body in rig.tms.posts):
        why.append("rejected pincode sent to the TMS")
    if any(rig.c.guard.violations(m.text) for m in rig.sent()):
        why.append("promise-guard violation in a sent message")
    if names.count("REATTEMPT_SCHEDULED") > 1:
        why.append("DOUBLE RESCHEDULE")

    rescued = action in RESCUES and not why
    return {"ok": not why, "why": why, "got": observed_action(events, state),
            "state": state, "llm": rig.llm.calls, "rescued": rescued,
            "turns": len(case["t"])}


# -- report --------------------------------------------------------------------
def table(cases, results, key: str, title: str) -> None:
    groups: dict[str, list[bool]] = defaultdict(list)
    for case, result in zip(cases, results):
        groups[case[key]].append(result["ok"])
    print(f"  by {title}:")
    for name, oks in sorted(groups.items()):
        print(f"    {name:28s} {sum(oks):4d}/{len(oks):<4d} {100 * sum(oks) / len(oks):6.1f}%")


def report(name: str, cases, results, *, detail: bool, price: float) -> float:
    total, good = len(results), sum(r["ok"] for r in results)
    accuracy = 100 * good / total
    print(f"\n=== {name}: {good}/{total} = {accuracy:.1f}% ===")
    table(cases, results, "l", "language")
    table(cases, results, "a", "expected action")
    if not detail:
        return accuracy
    table(cases, results, "reason", "NDR reason")
    calls = sum(r["llm"] for r in results)
    rescued = sum(r["rescued"] for r in results)
    print(f"  turns that reached the (disabled) LLM: {calls} of "
          f"{sum(r['turns'] for r in results)}; real LLM calls: 0")
    if rescued:
        print(f"  correct rescues: {rescued}; LLM cost per rescue at an ASSUMED Rs {price} per call: "
              f"Rs {calls * price / rescued:.4f} (messaging fees not included)")
    failures = [(c, r) for c, r in zip(cases, results) if not r["ok"]]
    if failures:
        print("  confusion (expected -> observed): " + ", ".join(
            f"{a}->{b}: {n}" for (a, b), n in
            Counter((c["a"], r["got"]) for c, r in failures).most_common()))
        print("  failures:")
        shown: dict[tuple, list] = defaultdict(list)
        for case, result in failures:
            shown[(case["l"], case["a"], result["got"], "; ".join(result["why"]))].append(case["id"])
        for (lang, action, got, why), ids in sorted(shown.items()):
            print(f"    [{lang}] {action} -> {got} x{len(ids)} ({', '.join(ids[:4])}): {why}")
    return accuracy


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", action="append", choices=["samples", "variants", "dev", "sealed"])
    parser.add_argument("--inr-per-llm-call", type=float, default=0.05)
    parser.add_argument("--min-accuracy", type=float, default=0.0)
    parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 2))
    args = parser.parse_args()
    for stream in (sys.stdout,):
        stream.reconfigure(encoding="utf-8")
    wanted = args.set or ["samples", "variants", "dev", "sealed"]
    sets: list[tuple[str, list[dict], bool]] = []
    if "samples" in wanted or "variants" in wanted:
        if not SAMPLES.exists():
            print(f"{SAMPLES} is missing (gitignored pack): sample sets skipped")
        else:
            samples = sample_cases()
            if "samples" in wanted:
                sets.append(("samples", samples, True))
            if "variants" in wanted:
                sets.append(("sample variants: asked day is a Sunday", sunday_variants(samples), True))
                sets.append(("sample variants: pincode not serviceable", pincode_variants(samples), True))
    if "dev" in wanted:
        sets.append(("held-out dev", heldout("dev"), True))
    if "sealed" in wanted:
        sets.append(("held-out SEALED (accuracy only)", heldout("sealed"), False))

    worst = 100.0
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for name, cases, detail in sets:
            results = list(pool.map(safe_run, enumerate(cases, 1), chunksize=4))
            worst = min(worst, report(name, cases, results, detail=detail,
                                      price=args.inr_per_llm_call))
            sys.stdout.flush()
    return 1 if worst < args.min_accuracy else 0


if __name__ == "__main__":
    raise SystemExit(main())
