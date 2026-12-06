"""What a 403 says: hosted pages (marked by the server) never name tokens,
terminals or tailnets; local pages get one short line."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from annealage_ember import embed

REFUSAL_JS = Path(embed.__file__).resolve().parent / "static" / "refusal.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _messages(auth):
    script = (
        "globalThis.document = { documentElement: { dataset: %s } };"
        "const { refusedMessage } = await import(process.argv[1]);"
        "console.log(JSON.stringify([refusedMessage(false), refusedMessage(true)]));"
        % json.dumps({"auth": auth} if auth else {})
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", script, REFUSAL_JS.as_uri()],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(out.stdout)


def test_a_hosted_page_is_only_told_to_sign_in():
    assert _messages("hosted") == ["Signed out. Sign in again."] * 2


def test_a_local_page_gets_one_short_line_each():
    without_token, with_token = _messages(None)
    assert "tailnet" in without_token and "stale" in with_token
    assert all("\n" not in m and len(m) < 100 for m in (without_token, with_token))


def test_the_server_marks_only_a_hosted_page():
    page = embed.render_agent_page(product="x", title="t", hosted=True)
    assert '<html lang="en" data-product="x" data-auth="hosted">' in page
    assert "data-auth" not in embed.render_agent_page(product="x", title="t")
