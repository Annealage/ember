"""A hosted conversation's three channels (``hosted_state.HostedFeed``).

Streamed text is never journaled: its durable record is the agent's own session file,
synced before each tool intent, tool result and turn end; open pages see the text live
through the control plane's relay.
"""

import asyncio
import base64
import hashlib
import json
import urllib.error

import pytest

from annealage_ember import hosted_state
from annealage_ember.hosted_state import HostedFeed
from annealage_ember.session.base import TextDelta, ToolResult, ToolUse, TurnEnd, UserTurn
from annealage_ember.session.events import EventLog

pytestmark = pytest.mark.asyncio

HEADER = {"type": "session", "version": 3, "id": "native-1", "cwd": "/work"}


class Registry:
    def __init__(self):
        self.frames = []

    async def broadcast(self, frame):
        self.frames.append(frame)


class Front:
    """The worker state API as the feed reaches it: records every POST, answers as Hosted does."""

    def __init__(self):
        self.posts = []
        self.fail_live = 0
        self.held = 0

    def __call__(self, path, payload):
        self.posts.append((path, json.loads(json.dumps(payload))))
        if path == "/project-state/feed":
            return {
                "event_id": "ember:%d" % payload["native_sequence"],
                "sequence": len(self.posts),
            }
        if path == "/project-state/live":
            if self.fail_live:
                self.fail_live -= 1
                raise TimeoutError("the relay post was lost")
            return {"accepted": len(payload["events"])}
        if path == "/project-state/native-progress":
            data = base64.b64decode(payload["data_base64"])
            if payload["offset"] == 0:
                self.held = 0
            elif payload["offset"] != self.held:
                raise urllib.error.HTTPError(path, 409, "progress_offset", {}, None)
            self.held += len(data)
            return {"size": self.held, "part": 0}
        raise AssertionError(path)

    def paths(self):
        return [path for path, _ in self.posts]

    def feed_kinds(self):
        return [
            payload["envelope"]["event"]["kind"]
            for path, payload in self.posts
            if path == "/project-state/feed"
        ]

    def relayed(self):
        return [
            item
            for path, payload in self.posts
            if path == "/project-state/live"
            for item in payload["events"]
        ]


def write(path, *entries):
    with open(path, "ab") as stream:
        for entry in entries:
            stream.write(json.dumps(entry).encode() + b"\n")


def message(ident, parent, role, content):
    return {
        "type": "message",
        "id": ident,
        "parentId": parent,
        "message": {"role": role, "content": content},
    }


@pytest.fixture
def native(tmp_path):
    path = tmp_path / "session.jsonl"
    write(path, HEADER, message("u1", None, "user", [{"type": "text", "text": "Pick an LDO"}]))
    return path


def make_feed(monkeypatch, native):
    monkeypatch.setattr(hosted_state, "LIVE_INTERVAL", 0.01)
    feed = HostedFeed("http://front.invalid", "task-token", "20261203T000000Z-0a1b2c3d")
    front = Front()
    monkeypatch.setattr(feed, "_post", front)
    feed.native_path = lambda: str(native)
    return feed, front


async def test_classified_error_reaches_local_viewers_but_not_the_project_feed(monkeypatch, native):
    from annealage_ember.session.base import AgentError

    feed, front = make_feed(monkeypatch, native)
    registry, log = Registry(), EventLog()
    error = AgentError(stderr="private detail", remediation="retry", turn=1, stop_cause="provider")
    feed.publish(registry, log, error)
    await feed.settled()
    assert registry.frames[0]["event"] == error.to_wire()
    assert log.replay(0).events[0][1] == error.to_wire()
    assert front.posts == []


async def test_a_long_streamed_reply_writes_no_per_delta_rows_and_still_reaches_open_pages(
    monkeypatch, native
):
    feed, front = make_feed(monkeypatch, native)
    registry, log = Registry(), EventLog()
    feed.publish(registry, log, UserTurn(turn=1, blocks=[{"type": "text", "text": "Pick an LDO"}]))
    words = ["word%d " % index for index in range(600)]
    for word in words:
        feed.publish(registry, log, TextDelta(turn=1, text=word))
        if word == "word300 ":
            await asyncio.sleep(0.03)  # the relay passes on what it has while the reply streams
    # omp records the finished assistant message before it runs the tool it asked for.
    write(
        native,
        message(
            "a1",
            "u1",
            "assistant",
            [
                {"type": "text", "text": "".join(words)},
                {"type": "toolCall", "id": "call-1", "name": "read"},
            ],
        ),
    )
    feed.publish(
        registry, log, ToolUse(turn=1, tool_use_id="call-1", name="read", input={"path": "a"})
    )
    await feed._tail  # the tool runs for a while
    write(
        native,
        {
            "type": "message",
            "id": "r1",
            "parentId": "a1",
            "message": {
                "role": "toolResult",
                "toolCallId": "call-1",
                "toolName": "read",
                "content": [{"type": "text", "text": "3V3"}],
            },
        },
    )
    feed.publish(registry, log, ToolResult(tool_use_id="call-1", is_error=False, text="3V3"))
    await feed._tail
    write(native, message("a2", "r1", "assistant", [{"type": "text", "text": "The TPS7A02."}]))
    feed.publish(registry, log, TextDelta(turn=1, text="The TPS7A02."))
    feed.publish(registry, log, TurnEnd(turn=1, stop_reason="end_turn", cost_usd=None))
    assert await feed.settled() == log.current_seq

    # The journal holds the prompt, the tool call and result and the turn end: not one delta.
    assert front.feed_kinds() == ["user_turn", "tool_use", "tool_result", "turn_end"]
    # An open page still got every word, in order, in a few batches rather than one per delta.
    relayed = front.relayed()
    assert [item["native_sequence"] for item in relayed] == list(range(1, log.current_seq + 1))
    assert "".join(
        item["event"]["text"] for item in relayed if item["event"]["kind"] == "text_delta"
    ) == ("".join(words) + "The TPS7A02.")
    batches = [payload for path, payload in front.posts if path == "/project-state/live"]
    assert 2 <= len(batches) < 50
    assert [batch["previous"] for batch in batches] == [0] + [
        batch["events"][-1]["native_sequence"] for batch in batches[:-1]
    ]
    # The words are durable through the agent's own file, synced before each row that follows them.
    paths = [path for path in front.paths() if path != "/project-state/live"]
    assert paths == [
        "/project-state/feed",
        "/project-state/native-progress",
        "/project-state/feed",
        "/project-state/native-progress",
        "/project-state/feed",
        "/project-state/native-progress",
        "/project-state/feed",
    ]
    uploads = [payload for path, payload in front.posts if path == "/project-state/native-progress"]
    assert uploads[0]["offset"] == 0
    assert (
        b"".join(base64.b64decode(item["data_base64"]) for item in uploads) == native.read_bytes()
    )
    assert uploads[-1]["sha256"] == hashlib.sha256(native.read_bytes()).hexdigest()
    assert [item["native_sequence"] for item in uploads] == [1, 602, 603]
    # The local stream frames are not durable; the journaled ones are.
    durable = {frame["seq"] for frame in registry.frames if frame.get("durable")}
    assert durable == {1, 602, 603, 605}


async def test_a_lost_relay_batch_is_reported_to_the_relay_as_a_gap(monkeypatch, native):
    feed, front = make_feed(monkeypatch, native)
    front.fail_live = 1
    registry, log = Registry(), EventLog()
    feed.publish(registry, log, UserTurn(turn=1, blocks=[{"type": "text", "text": "Pick an LDO"}]))
    feed.publish(registry, log, TextDelta(turn=1, text="lost "))
    await asyncio.sleep(0.05)
    feed.publish(registry, log, TextDelta(turn=1, text="kept"))
    await feed.settled()
    batches = [payload for path, payload in front.posts if path == "/project-state/live"]
    assert [item["native_sequence"] for item in batches[-1]["events"]] == [3]
    assert (
        batches[-1]["previous"] == 2
    )  # the relay holds up to 0: it marks what came after as a gap


async def test_a_sync_resends_the_whole_file_when_the_control_plane_holds_another_length(
    monkeypatch, native
):
    feed, front = make_feed(monkeypatch, native)
    registry, log = Registry(), EventLog()
    feed.publish(registry, log, UserTurn(turn=1, blocks=[{"type": "text", "text": "Pick an LDO"}]))
    write(
        native,
        message("a1", "u1", "assistant", [{"type": "toolCall", "id": "call-1", "name": "read"}]),
    )
    feed.publish(registry, log, ToolUse(turn=1, tool_use_id="call-1", name="read", input={}))
    await feed.settled()
    first = len(native.read_bytes())
    front.held = 7  # what a control-plane retry left stored differs from what this worker sent
    write(
        native,
        {
            "type": "message",
            "id": "r1",
            "parentId": "a1",
            "message": {
                "role": "toolResult",
                "toolCallId": "call-1",
                "toolName": "read",
                "content": "ok",
            },
        },
    )
    feed.publish(registry, log, ToolResult(tool_use_id="call-1", is_error=False, text="ok"))
    await feed.settled()
    uploads = [payload for path, payload in front.posts if path == "/project-state/native-progress"]
    assert [item["offset"] for item in uploads] == [0, first, 0]
    assert base64.b64decode(uploads[-1]["data_base64"]) == native.read_bytes()


async def test_a_failed_sync_fails_the_feed_before_its_row_is_journaled(monkeypatch, native):
    feed, front = make_feed(monkeypatch, native)
    stopped = []
    feed.on_failure = lambda: stopped.append(True)

    def refuse(path, payload):
        if path == "/project-state/native-progress":
            raise urllib.error.HTTPError(path, 403, "forbidden", {}, None)
        return front(path, payload)

    monkeypatch.setattr(feed, "_post", refuse)
    registry, log = Registry(), EventLog()
    feed.publish(registry, log, ToolUse(turn=1, tool_use_id="call-1", name="read", input={}))
    with pytest.raises(RuntimeError):
        await feed.settled()
    assert front.feed_kinds() == [] and stopped == [True]
