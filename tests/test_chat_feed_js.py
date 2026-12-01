"""Hosted chat durability through the real socket, store and pane under Node."""

import json
import shutil
import subprocess

import pytest
from test_chat_history_js import HARNESS as HISTORY_HARNESS
from test_chat_js import STATIC

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")

# Use the integrated history harness's fake DOM, socket and real application modules.
HARNESS = (
    HISTORY_HARNESS.split("const out = {historyTurns:")[0]
    + r"""
const feedEvent = (seq, value, provisional) => ({
  type:"event", seq, event:value, durable:true, provisional,
});
const state = (turn) => {
  const item = store.getState().chat.turns.find((t) => t.turn === turn);
  const node = row(turn);
  const find = (root) => {
    if (root.className === "feedstatus") return root.textContent;
    for (const child of root.children || []) {
      const found = find(child); if (found !== undefined) return found;
    }
  };
  return {text:item.segments.filter((s) => s.kind === "text").map((s) => s.text).join(""),
          state:node.dataset.feedState || null, label:find(node) || null};
};
const out = {};
const hostedHello = (seq) => ({...hello("s",seq), hosted_feed:true});
socket.deliver(hostedHello(0));
socket.deliver(feedEvent(1,user(1),false));
socket.deliver(feedEvent(2,text(1,"Hello"),true)); flush();
out.provisional = state(1);

// The next central append was not acknowledged to this connection. Nothing
// unacknowledged is injected into the pane. Replay supplies it after reconnect.
socket.close(); await new Promise((resolve) => setTimeout(resolve,1200));
socket = sockets[1]; socket.open(); out.reconnect = socket.sent[0];
socket.deliver(hostedHello(4));
socket.deliver(feedEvent(2,text(1,"Hello"),true));
socket.deliver(feedEvent(3,text(1," world"),true)); flush();
out.replayed = state(1);
// Re-delivery at the same sequence must not double the assistant's text.
socket.deliver(feedEvent(3,text(1," world"),true));
socket.deliver(feedEvent(4,end(1),false)); flush();
out.confirmed = state(1);

// Only a terminal interruption is authoritative; without a terminal record
// an unfinished turn stays provisional rather than falsely interrupted.
socket.deliver(feedEvent(5,user(3),false));
socket.deliver(feedEvent(6,text(3,"partial"),true));
const interrupted = {type:"hosted_interrupted",event_id:"interruption-3",turn:3,
                     reason:"worker stopped",durable:true};
socket.deliver(interrupted);
socket.deliver(interrupted); // Replayed authority marker must be idempotent.
socket.deliver(feedEvent(7,user(4),false));
socket.deliver(feedEvent(8,text(4,"still running"),true)); flush();
out.interrupted = state(3);
out.unfinished = state(4);

// The ordinary local mode does not gain hosted durability badges.
socket.deliver(hello("local",0));
socket.deliver(page(true,null,[],{session_id:"local",through:0,has_more:false,pending_request_ids:[]}));
socket.deliver(event(1,user(2)));
socket.deliver(event(2,text(2,"local")));
socket.deliver(event(3,end(2))); flush();
out.local = state(2);
console.log(JSON.stringify(out)); process.exit(0);
"""
)


@pytest.fixture(scope="module")
def observed(tmp_path_factory):
    harness = tmp_path_factory.mktemp("chat-feed-js") / "harness.mjs"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(harness), str(STATIC)], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_hosted_stream_is_provisional_until_confirmed(observed):
    assert observed["provisional"] == {
        "text": "Hello",
        "state": "provisional",
        "label": "Provisional",
    }
    assert observed["confirmed"] == {"text": "Hello world", "state": "saved", "label": "Saved"}


def test_lost_ack_reconnect_replays_without_duplicate_text(observed):
    assert observed["reconnect"]["last_seq"] == 2
    assert observed["reconnect"]["session_id"] == "s"
    assert observed["replayed"] == {
        "text": "Hello world",
        "state": "provisional",
        "label": "Provisional",
    }
    assert observed["confirmed"]["text"] == "Hello world"


def test_interrupted_and_unfinished_turns_are_distinct(observed):
    assert observed["interrupted"] == {
        "text": "partial",
        "state": "interrupted",
        "label": "Interrupted",
    }
    assert observed["unfinished"] == {
        "text": "still running",
        "state": "provisional",
        "label": "Provisional",
    }


def test_local_chat_does_not_show_hosted_feed_status(observed):
    assert observed["local"] == {"text": "local", "state": None, "label": None}
