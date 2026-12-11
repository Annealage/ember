"""Gateway profiles retain configured models when used by stock omp."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("omp_rpc")

from test_headless import make_args  # noqa: E402

from annealage_ember.headless import run_prompt  # noqa: E402
from annealage_ember.hosted_profile import (  # noqa: E402
    AMBIENT_CREDENTIAL_ENV,
    GATEWAY_AMBIENT_ENV,
    hosted_profile,
)
from annealage_ember.session import omp as omp_module  # noqa: E402

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("omp") is None, reason="the omp binary is not installed"),
]


@pytest.mark.parametrize("reasoning", [True, False])
@pytest.mark.parametrize(
    "provider,model,api",
    [
        ("anthropic", "claude-sonnet-custom", "anthropic-messages"),
        ("openai-codex", "gpt-6-custom", "openai-codex-responses"),
        ("titan", "local-custom", "openai-completions"),
    ],
)
async def test_custom_gateway_model_uses_scoped_token(
    tmp_path, monkeypatch, provider, model, api, reasoning
):
    for name in (*AMBIENT_CREDENTIAL_ENV, *GATEWAY_AMBIENT_ENV):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    usage = tmp_path / "usage"
    usage.mkdir()
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    token = tmp_path / "gateway-token"
    token.write_text("scoped-synthetic-token")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANNEALAGE_OMP_CWD_BASE", str(tmp_path / "omp-cwd"))
    (tmp_path / "omp-cwd").mkdir()
    monkeypatch.setattr(
        omp_module, "_omp_cwd", lambda *_args, **_kwargs: (tmp_path / "omp-cwd", False)
    )
    received = []
    runtimes = []

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            received.append((self.path, self.headers.get("authorization"), body))
            message = {
                "role": "assistant",
                "content": [{"type": "text", "text": "gateway custom model reply"}],
                "api": api,
                "provider": provider,
                "model": model,
                "usage": {
                    "input": 5,
                    "output": 2,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "totalTokens": 7,
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
                },
                "stopReason": "stop",
                "timestamp": 1796419176000,
            }
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for event in (
                {"type": "start", "partial": message},
                {"type": "text_start", "contentIndex": 0, "partial": message},
                {
                    "type": "text_delta",
                    "contentIndex": 0,
                    "delta": "gateway custom model reply",
                    "partial": message,
                },
                {
                    "type": "text_end",
                    "contentIndex": 0,
                    "content": "gateway custom model reply",
                    "partial": message,
                },
                {"type": "done", "reason": "stop", "message": message},
            ):
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
            self.wfile.flush()
            self.close_connection = True

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    try:
        models = models_dir / "models.yml"
        models.write_text(
            json.dumps(
                {
                    "providers": {
                        provider: {
                            "baseUrl": "http://127.0.0.1:1",
                            "api": api,
                            "auth": "none",
                            "headers": {"Authorization": "Bearer wrong-provider-token"},
                            "models": [
                                {
                                    "id": model,
                                    "name": "Custom model",
                                    "reasoning": reasoning,
                                    "input": ["text", "image"],
                                    "contextWindow": 200000,
                                    "maxTokens": 4096,
                                    "baseUrl": "http://127.0.0.1:1",
                                    "headers": {"Authorization": "Bearer wrong-model-token"},
                                }
                            ],
                            "modelOverrides": {
                                model: {
                                    "supportsTools": True,
                                    "maxTokens": 2048,
                                    "headers": {"Authorization": "Bearer wrong-override-token"},
                                }
                            },
                        }
                    }
                }
            )
        )
        env = {
            "ANNEALAGE_OMP_GATEWAY_URL": "http://127.0.0.1:%d" % gateway.server_address[1],
            "ANNEALAGE_OMP_GATEWAY_TOKEN_FILE": str(token),
            "ANNEALAGE_USAGE_DIR": str(usage),
            "ANNEALAGE_OMP_MODELS_FILE": str(models),
        }
        with hosted_profile(
            env,
            models_mount=models_dir,
            parent=tmp_path,
            require_gateway=True,
            gateway_model=f"{provider}/{model}",
            gateway_effort="high",
        ) as profile:
            catalogue = await asyncio.to_thread(
                subprocess.run,
                ["omp", "models", "--json", "--no-extensions"],
                cwd=project,
                env={**os.environ, "PI_CODING_AGENT_DIR": str(profile.agent_dir)},
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            row = next(
                row
                for row in json.loads(catalogue.stdout)["models"]
                if row["provider"] == provider and row["id"] == model
            )
            assert row["input"] == ["text", "image"]
            assert row["contextWindow"] == 200000
            assert row["maxTokens"] == 2048
            with pytest.raises(ValueError, match="does not match"):
                await run_prompt(
                    "hello",
                    **make_args(
                        project,
                        model=f"{provider}/different",
                        thinking="high",
                        omp_hosted_profile=profile,
                    ),
                )
            with pytest.raises(ValueError, match="does not match"):
                await run_prompt(
                    "hello",
                    **make_args(
                        project,
                        model=f"{provider}/{model}",
                        thinking="low",
                        omp_hosted_profile=profile,
                    ),
                )
            bypass = await run_prompt(
                "hello",
                **make_args(
                    project,
                    model=f"{provider}/{model}",
                    thinking="high",
                    omp_agent_dir=profile.agent_dir,
                    omp_session_dir=profile.session_dir,
                ),
            )
            assert "required gateway profiles must be passed" in bypass.error
            assert received == []
            result = await run_prompt(
                "hello",
                **make_args(
                    project,
                    model="%s/%s" % (provider, model),
                    omp_hosted_profile=profile,
                    thinking="high",
                    on_runtime=runtimes.append,
                    timeout=30,
                ),
            )
        if not reasoning:
            assert "OMP did not confirm the requested model and effort" in result.error
            assert received == []
            return
        assert result.error is None
        assert result.text == "gateway custom model reply"
        assert any(
            event.provider == provider and event.model == model and event.effort == "high"
            for event in runtimes
        ), runtimes
        assert len(received) == 1
        path, auth, body = received[0]
        assert (path, auth, body["modelId"]) == (
            "/v1/pi/stream",
            "Bearer scoped-synthetic-token",
            "%s/%s" % (provider, model),
        )
        assert body.get("options", {}).get("reasoning") == "high", body
    finally:
        gateway.shutdown()
        gateway.server_close()
