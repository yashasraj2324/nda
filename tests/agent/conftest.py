import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import fakes  # noqa: E402
from app.agent.service import Agent  # noqa: E402
from app.channels.web import WebChannel  # noqa: E402
from app.db import open_store  # noqa: E402


class World:
    def __init__(self, tmp_path):
        self.clock = fakes.FakeClock()
        self.store = open_store(f"sqlite:///{(tmp_path / 'a.db').as_posix()}", "test-secret")
        self.tms, self.wb = fakes.FakeTms(), fakes.FakeWriteback()
        self.channel = WebChannel(self.store, fakes.Guard(), self.clock)
        self.agent = Agent(self.store, self.tms, self.wb, self.channel, fakes.NoRedactor(),
                           fakes.NoLlm(), self.clock)
        self.id = None

    def start(self, awb="AWB1"):
        from app.contracts import Channel

        result = self.agent.start_conversation("t_1", awb, channel=Channel.EVAL,
                                               deadline=fakes.deadline(self.clock))
        self.id = result.conversation_id
        return result

    def say(self, text, **kw):
        result = self.agent.handle_message(self.id, text, deadline=fakes.deadline(self.clock), **kw)
        return " ".join(m.text for m in result.messages)

    @property
    def conv(self):
        return self.store.conversations.get(self.id)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.store.close()
