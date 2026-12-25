"""Failure injection through the eval hooks. Bookings are counted on the TMS side:
a second REATTEMPT_SCHEDULED is a double reschedule. `ignore_keys` is the fake
with no idempotency at all, so only our own guards can keep the count at one.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from app.contracts import (
    Action, ReattemptPayload, WriteIntent,
)
from evals.harness import KEY, NOWS, ROOT, Clock, EvalTms, Rig

KEYS = pytest.mark.parametrize("ignore_keys", [False, True], ids=["keys", "nokeys"])
ASK = "tomorrow evening"
ADDRESS = "new address: Flat 4, Palm Residency, MG Road, near City Mall, pincode 411014"

FLOWS = {
    "reattempt": ([ASK], "reattempt", ["REATTEMPT_SCHEDULED"]),
    "address": ([ADDRESS], "address", ["ADDRESS_UPDATED"]),
    "address+slot": ([ADDRESS + ". deliver tomorrow evening"], "address",
                     ["ADDRESS_UPDATED", "REATTEMPT_SCHEDULED"]),
    "prepaid": (["can I pay online by UPI"], "payment-mode", ["PAYMENT_LINK_SENT"]),
    "rto": (["cancel the order"], "rto", ["RTO_CONFIRMED"]),
}


def names(tms: EvalTms) -> list[str]:
    return [e for e, _ in tms.events()]


def booked(tms: EvalTms) -> int:
    return names(tms).count("REATTEMPT_SCHEDULED")


@pytest.fixture
def make(request):
    rigs: list[Rig] = []

    def build(**kwargs) -> Rig:
        rig = Rig(**kwargs)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.close()


def ready(make, flow: str = "reattempt", **kwargs) -> Rig:
    """A conversation that has had its read-back and is one "yes" from writing."""
    rig = make(**kwargs)
    rig.start()
    for text in FLOWS[flow][0]:
        rig.say(text)
    assert rig.conv.state.value == "awaiting_confirm"
    return rig


def settle(rig: Rig, ticks: int = 4) -> None:
    for _ in range(ticks):
        rig.clock.at += timedelta(minutes=6)
        rig.tick()


# -- lost responses, 500, 429 ---------------------------------------------------
@KEYS
@pytest.mark.parametrize("flow", list(FLOWS))
def test_lost_response_after_a_successful_write(make, flow, ignore_keys):
    rig = ready(make, flow, ignore_keys=ignore_keys)
    _, endpoint, expected = FLOWS[flow]
    rig.tms.faults[endpoint] = ["drop_after"]
    rig.say("yes")
    settle(rig)
    assert names(rig.tms) == expected
    assert rig.conv.state.value == "resolved"


@KEYS
def test_lost_response_to_opt_out(make, ignore_keys):
    rig = make(ignore_keys=ignore_keys)
    rig.start()
    rig.tms.faults["opt-out"] = ["drop_after"]
    rig.say("STOP")
    settle(rig)
    assert names(rig.tms) == ["CUSTOMER_OPTED_OUT"]
    assert rig.conv.state.value == "opted_out"


@KEYS
def test_lost_response_then_reads_fail_too(make, ignore_keys):
    """Unknown outcome: never "booked" before the TMS shows it, one booking after."""
    rig = ready(make, ignore_keys=ignore_keys)

    def break_reads(method, endpoint):
        if method == "POST" and endpoint == "reattempt":
            rig.tms.faults["reattempt"] = ["drop_after"]
            rig.tms.faults["shipment"] = ["500"] * 500
            rig.tms.hold = None

    rig.tms.hold = break_reads
    rig.say("yes")
    assert rig.conv.state.value == "pending_tms"
    assert rig.sent()[-1].template_id.startswith("processing")
    rig.say("yes")
    rig.say("yes?")
    assert booked(rig.tms) == 1
    rig.tms.faults["shipment"] = []
    settle(rig)
    assert booked(rig.tms) == 1
    assert rig.conv.state.value == "resolved"
    assert sum(m.template_id.startswith("booked") for m in rig.sent()) == 1


@KEYS
@pytest.mark.parametrize("fault", ["500", "drop_before", "429"])
@pytest.mark.parametrize("times", [1, 3, 12])
def test_write_failures_that_apply_nothing(make, fault, times, ignore_keys):
    rig = ready(make, ignore_keys=ignore_keys)
    rig.tms.faults["reattempt"] = [fault] * times
    rig.say("yes")
    settle(rig, 10)
    assert booked(rig.tms) == 1
    assert rig.conv.state.value == "resolved"
    assert len({key for key, _ in rig.tms.posts}) == 1, "a new key was minted"
    assert len({body for _, body in rig.tms.posts}) == 1, "the body changed between retries"


@KEYS
def test_429_waits_at_least_retry_after(make, ignore_keys):
    rig = ready(make, ignore_keys=ignore_keys)
    seen: list = []
    rig.tms.hold = lambda method, endpoint: seen.append(rig.clock.now()) if method == "POST" else None
    rig.tms.faults["reattempt"] = ["429"]
    rig.say("yes")
    settle(rig)
    assert booked(rig.tms) == 1
    assert len(seen) == 2 and seen[1] - seen[0] >= timedelta(seconds=3)


@pytest.mark.parametrize("fault", ["500", "429"])
def test_read_failures_at_start_and_before_the_write(make, fault):
    rig = make()
    rig.tms.faults["list"] = [fault] * 2
    rig.tms.faults["shipment"] = [fault] * 2
    rig.start()
    rig.say(ASK)
    rig.tms.faults["shipment"] = [fault] * 3
    rig.say("yes")
    settle(rig)
    assert booked(rig.tms) == 1


# -- duplicates and races -------------------------------------------------------
def slow_posts(tms: EvalTms, seconds: float = 0.4) -> threading.Event:
    started = threading.Event()

    def hold(method, endpoint):
        if method == "POST":
            started.set()
            time.sleep(seconds)

    tms.hold = hold
    return started


def together(*calls) -> list:
    out: list = [None] * len(calls)
    barrier = threading.Barrier(len(calls))

    def run(i, call):
        barrier.wait()
        try:
            out[i] = call()
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return out


def post_yes(rig: Rig, conversation_id: str) -> int:
    return rig.http.post(f"/api/eval/conversations/{conversation_id}/messages",
                         json={"text": "yes"}).status_code


@KEYS
@pytest.mark.parametrize("round_", range(3))
def test_concurrent_duplicate_yes(make, ignore_keys, round_):
    rig = ready(make, ignore_keys=ignore_keys)
    slow_posts(rig.tms)
    codes = together(*[lambda: post_yes(rig, rig.id)] * 6)
    assert set(codes) <= {200, 409}, codes
    assert booked(rig.tms) == 1
    assert len(rig.tms.posts) == 1


@KEYS
def test_two_app_instances_take_the_same_yes(make, ignore_keys):
    rig = ready(make, ignore_keys=ignore_keys)
    other = make(tms=rig.tms, db=rig.db, clock=rig.clock)
    slow_posts(rig.tms)
    codes = together(lambda: post_yes(rig, rig.id), lambda: post_yes(other, rig.id))
    assert set(codes) <= {200, 409}, codes
    assert booked(rig.tms) == 1


@KEYS
@pytest.mark.parametrize("same", [True, False], ids=["same-slot", "different-slots"])
def test_concurrent_submits_for_one_ndr(make, ignore_keys, same):
    rig = make(ignore_keys=ignore_keys)
    rig.start()
    conv = rig.conv
    slow_posts(rig.tms, 0.2)
    day = NOWS["tue"].date() + timedelta(days=1)
    slots = ["evening"] * 6 if same else ["morning", "afternoon", "evening"] * 2

    def submit(slot):
        return rig.c.writeback.submit(WriteIntent(
            tenant_id=conv.tenant_id, ndr_id=conv.ndr_id, awb=conv.awb, action=Action.REATTEMPT,
            payload=ReattemptPayload(date=day, slot=slot)), deadline=rig.c.deadline(60))

    results = together(*[lambda s=s: submit(s) for s in slots])
    assert not [r for r in results if isinstance(r, BaseException)], results
    settle(rig)
    assert booked(rig.tms) == 1


@KEYS
@pytest.mark.parametrize("advance", [0, 61, 301], ids=["now", "past-lease", "past-lock-ttl"])
def test_tick_races_the_live_turn(make, ignore_keys, advance):
    """The tick runs while the write is in flight; `advance` also expires the
    outbox lease or the conversation lock underneath the live turn."""
    rig = ready(make, ignore_keys=ignore_keys)
    started = slow_posts(rig.tms, 1.0)

    def ticks():
        assert started.wait(20)
        rig.clock.at += timedelta(seconds=advance)
        for _ in range(3):
            rig.tick()
        return True

    out = together(lambda: post_yes(rig, rig.id), ticks)
    rig.tms.hold = None
    settle(rig)
    assert booked(rig.tms) == 1, out
    assert rig.conv.state.value == "resolved"
    assert rig.reminders() == 0


@KEYS
def test_reminder_timer_fires_as_the_yes_arrives(make, ignore_keys):
    rig = ready(make, ignore_keys=ignore_keys)
    rig.clock.at += timedelta(minutes=121)
    slow_posts(rig.tms, 0.3)
    together(lambda: post_yes(rig, rig.id), rig.tick, rig.tick)
    rig.tms.hold = None
    settle(rig)
    assert booked(rig.tms) == 1
    assert rig.conv.state.value == "resolved"


def test_two_starts_at_once_open_once(make):
    rig = make()

    def start():
        return rig.http.post("/api/eval/conversations",
                             json={"awb": "AWB00000", "tms_api_key": KEY}).json()

    first, second = together(start, start)
    assert first["conversation_id"] == second["conversation_id"]
    rig.id = first["conversation_id"]
    assert len(rig.sent()) == 1


# -- changes of mind and outside bookings ---------------------------------------
@KEYS
def test_change_of_mind_after_booking_goes_to_a_person(make, ignore_keys):
    rig = ready(make, ignore_keys=ignore_keys)
    rig.say("yes")
    for text in ("actually day after tomorrow morning", "yes", "no, friday evening", "yes"):
        rig.say(text)
    settle(rig)
    assert booked(rig.tms) == 1
    assert str(rig.conv.needs_ops) == "change_after_confirm"


@KEYS
def test_desk_books_between_read_back_and_yes(make, ignore_keys):
    rig = ready(make, ignore_keys=ignore_keys)
    shipment = rig.tms.shipments["AWB00000"]
    shipment["status"] = "REATTEMPT_SCHEDULED"
    shipment["timeline"].append({"at": "2026-12-22T04:00:00Z", "event": "REATTEMPT_SCHEDULED",
                                 "detail": "2026-12-24 morning: desk"})
    rig.say("yes")
    settle(rig)
    assert booked(rig.tms) == 1
    assert not rig.tms.posts


# -- process restart: a real kill -------------------------------------------------
CHILD = """
import sys, time
root, db, tms_url, port, offset = sys.argv[1:]
sys.path.insert(0, root)
from datetime import timedelta
from evals import harness
from app.config import load_settings
from app.main import create_app
import uvicorn

class Shifted:
    def __init__(self):
        self.base = harness.NOWS["tue"] + timedelta(seconds=float(offset))
        self.t0 = time.monotonic()
    def now(self):
        return (self.base + timedelta(seconds=time.monotonic() - self.t0)).astimezone(
            harness.timezone.utc)

settings = load_settings(harness.forced_environ(
    DATABASE_URL="sqlite:///" + db, TMS_BASE_URL=tms_url, CRON_SECRET="qa-cron-secret"),
    env_file=None)
uvicorn.run(create_app(settings, Shifted()), host="127.0.0.1", port=int(port),
            log_level="critical")
"""


class Server:
    """The fake TMS over real HTTP. `arm(mode)` hangs the next POST, before or
    after applying it, so the client can be killed mid-write."""

    def __init__(self, tms: EvalTms) -> None:
        self.tms, self.mode = tms, None
        self.arrived, self.release = threading.Event(), threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                mode = outer.mode if self.command == "POST" else None
                if mode:
                    outer.mode = None
                if mode == "not_applied":
                    outer.arrived.set()
                    outer.release.wait(60)
                    self.close_connection = True
                    return
                response = outer.tms.handle(httpx.Request(
                    self.command, "http://tms.test" + self.path,
                    headers={k.lower(): v for k, v in self.headers.items()}, content=body))
                if mode == "applied":
                    outer.arrived.set()
                    outer.release.wait(60)
                    self.close_connection = True
                    return
                self.send_response(response.status_code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)

            do_POST = do_GET

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def arm(self, mode: str) -> None:
        self.arrived.clear()
        self.mode = mode


class App:
    """The real service in its own process."""

    def __init__(self, db: Path, tms_url: str, offset: float = 0) -> None:
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.process = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(ROOT), db.as_posix(), tms_url, str(port),
             str(offset)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.url = f"http://127.0.0.1:{port}"
        self.http = httpx.Client(base_url=self.url, timeout=45)
        for _ in range(300):
            try:
                if self.http.get("/healthz").status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.1)
        self.kill()
        raise RuntimeError("app did not start")

    def start(self) -> str:
        response = self.http.post("/api/eval/conversations",
                                  json={"awb": "AWB00000", "tms_api_key": KEY})
        assert response.status_code == 200, response.status_code
        return response.json()["conversation_id"]

    def say(self, conversation_id: str, text: str) -> int:
        return self.http.post(f"/api/eval/conversations/{conversation_id}/messages",
                              json={"text": text}).status_code

    def tick(self) -> dict:
        response = self.http.post("/api/internal/tick",
                                  headers={"authorization": "Bearer qa-cron-secret"})
        assert response.status_code == 200, response.status_code
        return response.json()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(10)


def kill_mid_write(tmp_path, mode: str, flow: str, ignore_keys: bool):
    tms = EvalTms(Clock(), ignore_keys=ignore_keys)
    server = Server(tms)
    db = tmp_path / "app.db"
    app = App(db, server.url)
    try:
        cid = app.start()
        for text in FLOWS[flow][0]:
            assert app.say(cid, text) == 200
        server.arm(mode)

        def yes():
            try:
                app.say(cid, "yes")
            except httpx.HTTPError:
                pass

        caller = threading.Thread(target=yes, daemon=True)
        caller.start()
        assert server.arrived.wait(30), "the write was never sent"
    finally:
        app.kill()
    server.release.set()
    return tms, server, db, cid


@KEYS
@pytest.mark.parametrize("flow", ["reattempt", "address+slot", "rto", "prepaid"])
@pytest.mark.parametrize("mode", ["applied", "not_applied"])
def test_killed_mid_write_then_ticked(tmp_path, mode, flow, ignore_keys):
    """Restart after the lease and lock have expired; only the tick acts."""
    tms, server, db, cid = kill_mid_write(tmp_path, mode, flow, ignore_keys)
    app = App(db, server.url, offset=400)
    try:
        app.tick()
        app.tick()
        assert names(tms) == FLOWS[flow][2]
    finally:
        app.kill()
        server.http.shutdown()


@KEYS
@pytest.mark.parametrize("mode", ["applied", "not_applied"])
def test_killed_mid_write_then_customer_says_yes_again(tmp_path, mode, ignore_keys):
    tms, server, db, cid = kill_mid_write(tmp_path, mode, "reattempt", ignore_keys)
    app = App(db, server.url, offset=400)
    try:
        assert app.say(cid, "yes") == 200
        assert app.say(cid, "yes") == 200
        app.tick()
        assert booked(tms) == 1
    finally:
        app.kill()
        server.http.shutdown()


@pytest.mark.parametrize("mode", ["applied", "not_applied"])
def test_customer_is_answered_right_after_a_restart(tmp_path, mode):
    """A redeploy takes seconds. The dead process still owns the conversation
    lock; the next customer message should still be answered."""
    tms, server, db, cid = kill_mid_write(tmp_path, mode, "reattempt", False)
    app = App(db, server.url, offset=20)
    try:
        code = app.say(cid, "yes")
        assert booked(tms) <= 1
        assert code == 200, f"message refused after restart: HTTP {code}"
    finally:
        app.kill()
        server.http.shutdown()
