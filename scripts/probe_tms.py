"""Probe the Dellivery TMS sandbox and record how it really behaves.

Usage (stdlib only):
    python scripts/probe_tms.py reads
    python scripts/probe_tms.py writes
    python scripts/probe_tms.py rules
    python scripts/probe_tms.py all

Reads TMS_BASE_URL and TMS_API_KEY from .env. The key is never printed or recorded.
Stays under the 30 req/min limit (shared across runs), honours Retry-After, and
writes a redacted transcript to data/probe/ (gitignored).

The write probes change sandbox state: each run takes fresh open shipments.
"""

from __future__ import annotations

import json
import random
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "probe"
IST = timezone(timedelta(hours=5, minutes=30))

MAX_PER_WINDOW = 24  # deliberately below the documented 30
WINDOW_S = 60.0
MIN_SPACING_S = 2.2
MAX_ATTEMPTS = 5

# Never echo these: customer PII and secrets.
PII_KEYS = {"name", "phone", "line1", "line2", "landmark", "pincode", "address_line",
            "api_key", "tms_api_key", "customer_name"}
SHOWN_HEADERS = ("retry-after", "idempotent-replayed", "idempotency-replayed",
                 "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
                 "content-type")


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def redact(value, key: str = ""):
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    if key in PII_KEYS and value not in (None, ""):
        return f"<{key}>"
    if isinstance(value, str):
        return re.sub(r"(?<!\d)[6-9]\d{9}(?!\d)", "<phone>", value)
    return value


class Probe:
    def __init__(self) -> None:
        env = load_env()
        self.base = env["TMS_BASE_URL"].rstrip("/")
        self._key = env["TMS_API_KEY"]
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        self.stamp_file = OUT_DIR / "ratelimit.json"
        self.log_file = OUT_DIR / f"transcript-{datetime.now(IST):%Y%m%d-%H%M%S}.jsonl"
        self.run = uuid.uuid4().hex[:8]

    # ---------------------------------------------------------------- transport
    def _throttle(self) -> None:
        stamps = json.loads(self.stamp_file.read_text()) if self.stamp_file.exists() else []
        while True:
            now = time.time()
            stamps = [s for s in stamps if now - s < WINDOW_S]
            wait = 0.0
            if len(stamps) >= MAX_PER_WINDOW:
                wait = WINDOW_S - (now - stamps[0]) + 0.1
            if stamps:
                wait = max(wait, MIN_SPACING_S - (now - stamps[-1]))
            if wait <= 0:
                break
            time.sleep(wait)
        stamps.append(time.time())
        self.stamp_file.write_text(json.dumps(stamps))

    def once(self, label, method, path, body=None, idem=None, auth="ok", raw=None):
        """One HTTP exchange. Returns (status, parsed_body, headers)."""
        self._throttle()
        headers = {"Accept": "application/json"}
        if auth == "ok":
            headers["Authorization"] = f"Bearer {self._key}"
        elif auth == "bad":
            headers["Authorization"] = "Bearer not-a-real-key"
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        if idem:
            headers["Idempotency-Key"] = idem
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, text, hdrs = resp.status, resp.read().decode(), dict(resp.headers)
        except urllib.error.HTTPError as err:
            status, text, hdrs = err.code, err.read().decode(), dict(err.headers)
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            status, text, hdrs = 0, f"transport error: {type(err).__name__}", {}
        elapsed = round(time.time() - started, 2)
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = text[:600]
        hdrs = {k.lower(): v for k, v in hdrs.items()}
        entry = {
            "at": datetime.now(IST).isoformat(timespec="seconds"),
            "label": label, "method": method, "path": redact_path(path),
            "idempotency_key": idem, "auth": auth,
            "request": redact(body), "status": status, "elapsed_s": elapsed,
            "headers": {k: v for k, v in hdrs.items() if k in SHOWN_HEADERS},
            "response": redact(parsed),
        }
        with self.log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(f"--- {label}\n{method} {entry['path']}"
              + (f"  key={idem}" if idem else "")
              + (f"\n  > {json.dumps(entry['request'])}" if body is not None else "")
              + f"\n  < {status} {entry['headers']} ({elapsed}s)\n  < "
              + json.dumps(entry["response"], ensure_ascii=False)[:900], flush=True)
        return status, parsed, hdrs

    def call(self, label, method, path, body=None, idem=None, **kw):
        """With retries. A write is only re-sent with the same key (or none was
        given, in which case it is not re-sent). After a 5xx on a shipment write
        the shipment is read first, to learn whether the write had landed."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            status, parsed, hdrs = self.once(f"{label} [try {attempt}]", method, path,
                                             body=body, idem=idem, **kw)
            if status == 429:
                time.sleep(float(hdrs.get("retry-after", 60)) + 1)
                continue
            if status == 0 or status >= 500:
                if method != "GET":
                    m = re.match(r"(/v1/shipments/[^/]+)/", path)
                    if m:
                        self.call(f"{label} read-back after {status}", "GET", m.group(1))
                    if not idem:
                        return status, parsed, hdrs
                backoff = float(hdrs.get("retry-after", 0)) or 2 ** attempt
                time.sleep(backoff + random.random())
                continue
            return status, parsed, hdrs
        return status, parsed, hdrs

    # ---------------------------------------------------------------- helpers
    def fresh_awbs(self, count: int) -> list[str]:
        _, body, _ = self.call("pick fresh open shipments", "GET",
                               f"/v1/ndr?status=open&per_page=50&page={random.randint(2, 30)}")
        rows = next(v for v in body.values() if isinstance(v, list))
        return [r["awb"] for r in random.sample(rows, count)]

    def key(self, name: str) -> str:
        return f"probe-{self.run}-{name}"


def redact_path(path: str) -> str:
    # pincodes in paths are probe inputs we chose, so they stay readable
    return path


def day(offset: int) -> str:
    return (datetime.now(IST).date() + timedelta(days=offset)).isoformat()


def next_allowed(start: int = 1) -> str:
    for off in range(start, 4):
        if date.fromisoformat(day(off)).weekday() != 6:
            return day(off)
    raise RuntimeError("no allowed day in window")


# -------------------------------------------------------------------- scenarios
def reads(p: Probe) -> None:
    _, body, _ = p.call("list page 1", "GET", "/v1/ndr?status=open&page=1&per_page=2")
    awb = next(v for v in body.values() if isinstance(v, list))[0]["awb"]
    p.call("per_page above 50", "GET", "/v1/ndr?per_page=500&page=40")
    p.call("page past the end", "GET", "/v1/ndr?page=999&per_page=50")
    p.call("lookup by awb", "GET", f"/v1/ndr?awb={awb}")
    p.call("lookup unknown awb", "GET", "/v1/ndr?awb=NOPE000")
    p.call("closed list", "GET", "/v1/ndr?status=closed&per_page=2")
    p.call("shipment", "GET", f"/v1/shipments/{awb}")
    p.call("unknown shipment", "GET", "/v1/shipments/NOPE000")
    p.call("no auth", "GET", "/v1/ndr?per_page=1", auth="none")
    p.call("bad auth", "GET", "/v1/ndr?per_page=1", auth="bad")
    for pin in ("400021", "110016", "999999", "000000", "800001", "737101", "40002", "abcdef"):
        p.call(f"pincode {pin}", "GET", f"/v1/pincodes/{pin}")


def writes(p: Probe) -> None:
    """Idempotency behaviour."""
    a, b, c = p.fresh_awbs(3)
    good = {"date": next_allowed(1), "slot": "morning", "note": "probe"}
    other = {"date": next_allowed(1), "slot": "evening", "note": "probe"}
    path = f"/v1/shipments/{a}/reattempt"
    p.call("before", "GET", f"/v1/shipments/{a}")
    p.call("reattempt K1", "POST", path, good, idem=p.key("k1"))
    p.call("after K1", "GET", f"/v1/shipments/{a}")
    p.call("same key, same body", "POST", path, good, idem=p.key("k1"))
    p.call("same key, different body", "POST", path, other, idem=p.key("k1"))
    p.call("after replays", "GET", f"/v1/shipments/{a}")
    p.call("new key, same body (second reattempt)", "POST", path, good, idem=p.key("k2"))
    p.call("new key, different body", "POST", path, other, idem=p.key("k3"))
    p.call("after new keys", "GET", f"/v1/shipments/{a}")
    p.call("closed lookup by awb", "GET", f"/v1/ndr?awb={a}")
    p.call("no key", "POST", f"/v1/shipments/{b}/reattempt", good)
    p.call("no key again", "POST", f"/v1/shipments/{b}/reattempt", good)
    p.call("after no-key writes", "GET", f"/v1/shipments/{b}")
    p.call("K1 reused on another shipment", "POST", f"/v1/shipments/{c}/reattempt", good,
           idem=p.key("k1"))
    p.call("that shipment after", "GET", f"/v1/shipments/{c}")
    p.call("K1 reused on another endpoint", "POST", f"/v1/shipments/{c}/rto",
           {"reason": "probe"}, idem=p.key("k1"))
    p.call("K1 with an invalid body", "POST", path,
           {"date": "2000-01-01", "slot": "x"}, idem=p.key("k1"))
    p.call("that shipment after both", "GET", f"/v1/shipments/{c}")


def rules(p: Probe) -> None:
    """Rejections: dates, pincodes, rto, opt-out, payment mode."""
    d, e, f, g, h = p.fresh_awbs(5)
    re_d = f"/v1/shipments/{d}/reattempt"
    sunday = next(day(o) for o in range(0, 14) if date.fromisoformat(day(o)).weekday() == 6)
    for label, dt in (("yesterday", day(-1)), ("today+4", day(4)), ("sunday", sunday),
                      ("bad format", "25/12/2026")):
        p.call(f"date {label} ({dt})", "POST", re_d, {"date": dt, "slot": "morning"},
               idem=p.key(f"date-{label.replace(' ', '')}"))
    p.call("bad slot", "POST", re_d, {"date": next_allowed(1), "slot": "night"}, idem=p.key("slot"))
    p.call("missing fields", "POST", re_d, {}, idem=p.key("empty"))
    p.call("not json", "POST", re_d, raw=b"{oops", idem=p.key("notjson"))
    p.call("unknown awb write", "POST", "/v1/shipments/NOPE000/reattempt",
           {"date": next_allowed(1), "slot": "morning"}, idem=p.key("nope"))
    p.call("rejected key reused with a valid body", "POST", re_d,
           {"date": next_allowed(1), "slot": "morning"}, idem=p.key("date-yesterday"))
    p.call("today (lower bound)", "POST", f"/v1/shipments/{e}/reattempt",
           {"date": day(0), "slot": "evening"}, idem=p.key("today"))

    addr = {"line1": "Flat 1, Probe Block", "landmark": "Probe Gate", "city": "Mumbai"}
    ad = f"/v1/shipments/{f}/address"
    p.call("address unserviceable pincode", "POST", ad, {**addr, "pincode": "999999"},
           idem=p.key("adbad"))
    p.call("address short pincode", "POST", ad, {**addr, "pincode": "40002"}, idem=p.key("adshort"))
    p.call("address missing landmark", "POST", ad,
           {"line1": addr["line1"], "city": "Mumbai", "pincode": "400021"}, idem=p.key("adnolm"))
    p.call("address ok", "POST", ad, {**addr, "pincode": "400021"}, idem=p.key("adok"))
    p.call("address replay", "POST", ad, {**addr, "pincode": "400021"}, idem=p.key("adok"))
    p.call("reattempt after address", "POST", f"/v1/shipments/{f}/reattempt",
           {"date": next_allowed(1), "slot": "morning"}, idem=p.key("adre"))
    p.call("after address", "GET", f"/v1/shipments/{f}")

    pm = f"/v1/shipments/{g}/payment-mode"
    p.call("payment mode cod", "POST", pm, {"mode": "cod"}, idem=p.key("pmcod"))
    p.call("payment mode prepaid", "POST", pm, {"mode": "prepaid"}, idem=p.key("pm1"))
    p.call("prepaid again, new key", "POST", pm, {"mode": "prepaid"}, idem=p.key("pm2"))
    p.call("reattempt after prepaid", "POST", f"/v1/shipments/{g}/reattempt",
           {"date": next_allowed(1), "slot": "morning"}, idem=p.key("pmre"))
    p.call("after prepaid", "GET", f"/v1/shipments/{g}")

    p.call("rto", "POST", f"/v1/shipments/{e}/rto", {"reason": "probe"}, idem=p.key("rto1"))
    p.call("rto again, new key", "POST", f"/v1/shipments/{e}/rto", {"reason": "probe"},
           idem=p.key("rto2"))
    p.call("reattempt after rto", "POST", f"/v1/shipments/{e}/reattempt",
           {"date": next_allowed(1), "slot": "morning"}, idem=p.key("rtore"))
    p.call("after rto", "GET", f"/v1/shipments/{e}")

    p.call("opt-out", "POST", f"/v1/shipments/{h}/opt-out", {}, idem=p.key("oo1"))
    p.call("opt-out again, new key", "POST", f"/v1/shipments/{h}/opt-out", {}, idem=p.key("oo2"))
    p.call("reattempt after opt-out", "POST", f"/v1/shipments/{h}/reattempt",
           {"date": next_allowed(1), "slot": "morning"}, idem=p.key("oore"))
    p.call("address after opt-out", "POST", f"/v1/shipments/{h}/address",
           {**addr, "pincode": "400021"}, idem=p.key("ooad"))
    p.call("rto after opt-out", "POST", f"/v1/shipments/{h}/rto", {"reason": "probe"},
           idem=p.key("oorto"))
    p.call("after opt-out", "GET", f"/v1/shipments/{h}")
    p.call("ndr after opt-out", "GET", f"/v1/ndr?awb={h}")


def webhook(p: Probe) -> None:
    """Registration only. The .invalid host can never receive anything, so no
    customer data leaves the sandbox. Payload shape is therefore NOT verified."""
    p.call("webhook missing url", "POST", "/v1/webhooks", {})
    p.call("webhook register", "POST", "/v1/webhooks", {"url": "https://probe.invalid/ndr"})
    status, body, _ = p.call("create test ndr", "POST", "/v1/sandbox/ndr",
                             {"reason_code": "ADDRESS_ISSUE", "language": "ta",
                              "customer_name": "Probe Test"})
    if status < 300 and isinstance(body, dict):
        awb = body.get("awb") or body.get("ndr", {}).get("awb")
        if awb:
            p.call("lookup created ndr", "GET", f"/v1/ndr?awb={awb}")
            p.call("created shipment", "GET", f"/v1/shipments/{awb}")


def followup(p: Probe) -> None:
    """Questions raised by the other scenarios."""
    for pin in ("560038", "226010", "600001", "641001", "302001", "411001", "500001", "800020"):
        p.call(f"pincode {pin}", "GET", f"/v1/pincodes/{pin}")
    a, b = p.fresh_awbs(2)
    p.call("rto", "POST", f"/v1/shipments/{a}/rto", {"reason": "probe ref:abc123"}, idem=p.key("f1"))
    p.call("ndr after rto", "GET", f"/v1/ndr?awb={a}")
    p.call("shipment after rto", "GET", f"/v1/shipments/{a}")
    p.call("prepaid", "POST", f"/v1/shipments/{b}/payment-mode", {"mode": "prepaid"}, idem=p.key("f2"))
    p.call("ndr after prepaid", "GET", f"/v1/ndr?awb={b}")
    p.call("closed list after writes", "GET", "/v1/ndr?status=closed&per_page=2")
    p.call("open list after writes", "GET", "/v1/ndr?status=open&per_page=2")
    p.call("unfiltered list", "GET", "/v1/ndr?per_page=2")


SCENARIOS = {"reads": reads, "writes": writes, "rules": rules, "webhook": webhook,
             "followup": followup}


def main() -> None:
    wanted = sys.argv[1:] or ["reads"]
    if wanted == ["all"]:
        wanted = list(SCENARIOS)
    sys.stdout.reconfigure(encoding="utf-8")
    probe = Probe()
    for name in wanted:
        SCENARIOS[name](probe)
    print(f"\ntranscript: {probe.log_file}")


if __name__ == "__main__":
    main()
