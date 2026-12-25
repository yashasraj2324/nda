"""A real process dies after the TMS applied the write and before it got the answer."""

from __future__ import annotations

import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from app.contracts import OutboxStatus
from tests.tms.conftest import World
from tests.tms.fake_tms import FakeTms

ROOT = Path(__file__).resolve().parents[2]

CHILD = """
import sys
url, base, tenant, root = sys.argv[1:]
# Set explicitly: no reliance on the working directory or a `tests` package.
sys.path[:0] = [root, root + "/tests/tms"]
from datetime import datetime, timedelta, timezone
from app.contracts import Action, Deadline, ReattemptPayload, WriteIntent
from app.db import open_store
from app.tms.client import HttpTmsClientFactory
from app.writeback.service import OutboxWriteback
from fake_tms import Clock

store, clock = open_store(url, "test-secret"), Clock()
writeback = OutboxWriteback(store, HttpTmsClientFactory(base, store, clock), clock)
intent = WriteIntent(tenant_id=tenant, ndr_id="NDR00000", awb="AWB00000",
    action=Action.REATTEMPT, payload=ReattemptPayload(date="2026-12-26", slot="morning"),
    conversation_id="c1")
writeback.submit(intent, deadline=Deadline(at=clock.now() + timedelta(seconds=60)))
"""


def serve(fake: FakeTms, applied: threading.Event, release: threading.Event):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            response = fake.handle(httpx.Request(
                self.command, "http://tms.test" + self.path,
                headers={k.lower(): v for k, v in self.headers.items()}, content=body))
            if self.command == "POST":
                applied.set()
                release.wait(30)  # the answer never reaches the client
                return
            self.send_response(response.status_code)
            self.send_header("content-length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_killed_mid_write_then_restarted_gives_one_reattempt(tmp_path):
    world = World(tmp_path / "k.db")
    applied, release = threading.Event(), threading.Event()
    server = serve(world.fake, applied, release)
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, world.url,
         f"http://127.0.0.1:{server.server_port}", world.tenant, str(ROOT)], cwd=ROOT)
    try:
        assert applied.wait(30), "the child never sent the write"
        child.kill()
        child.wait(10)
        world.boot()
        world.clock.sleep(121)  # the dead process's lease expires
        assert [e.status for e in world.drain()] == [OutboxStatus.CONFIRMED]
        assert world.submit().status is OutboxStatus.CONFIRMED
        assert world.fake.scheduled() == 1
        assert len(world.fake.posts) == 1
    finally:
        if child.poll() is None:
            child.kill()
        release.set()
        server.shutdown()
        for store in world.stores:
            store.close()
