"""Hosted front-door transport and project isolation over a Unix socket."""

import asyncio
import contextlib
import json
import os
import socket
import time
from types import SimpleNamespace
from urllib.parse import urljoin

import pytest
from conftest import DEFAULT_PORT, TEST_HOST, create_toy_app, make_test_client

from annealage_ember import settings
from annealage_ember.frontdoor import FrontDoor, mount_prefix

pytestmark = pytest.mark.asyncio


class Verifier:
    def __init__(self, project, audience):
        self.project = project
        self.audience = audience

    def verify(self, token, operation, *, viewer):
        if token != "%s-%s" % (self.project, self.audience):
            raise ValueError("wrong project or audience")
        return SimpleNamespace(
            sub="person",
            wsp="workspace",
            prj=self.project,
            ops=("project.read", "project.write"),
            exp=time.time() + 60,
            view="full",
        )


def front_door():
    return FrontDoor(
        None, token=None, agent_token=None, host=TEST_HOST, port=DEFAULT_PORT, hosted=True
    )


def project_app(front, path, project):
    path.mkdir()
    return create_toy_app(
        path,
        host=TEST_HOST,
        port=DEFAULT_PORT,
        login=front.login,
        url_prefix=mount_prefix(project),
        auth="hosted",
        runtime="resident",
        hosted_verifier=Verifier(project, "http"),
        hosted_ws_verifier=Verifier(project, "ws"),
        hosted_viewer_route=lambda app, req: True,
        settings=settings.resolve(path),
    )


async def request(path, target, token=None, *, websocket=False):
    reader, writer = await asyncio.open_unix_connection(path)
    headers = [
        "GET %s HTTP/1.1" % target,
        "Host: 127.0.0.1:%d" % DEFAULT_PORT,
        "Origin: http://127.0.0.1:%d" % DEFAULT_PORT,
    ]
    if token is not None:
        headers.append("Authorization: Bearer " + token)
    if websocket:
        headers.extend(
            (
                "Upgrade: websocket",
                "Connection: Upgrade",
                "Sec-WebSocket-Version: 13",
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
            )
        )
    else:
        headers.append("Connection: close")
    writer.write(("\r\n".join(headers) + "\r\n\r\n").encode())
    await writer.drain()
    response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    frame = await asyncio.wait_for(reader.read(512), 5) if b" 101 " in response else b""
    writer.close()
    await writer.wait_closed()
    return response.split(b"\r\n", 1)[0], frame


async def stop(task):
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_hosted_projects_and_websocket_over_unix_socket(tmp_path):
    path = tmp_path / "listener.sock"
    front = front_door()
    a = project_app(front, tmp_path / "a", "a")
    front.mount("a", a)
    ready = asyncio.Event()
    task = asyncio.create_task(front.serve(on_ready=ready.set, unix_socket=path))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert (await request(path, "/p/a/whoami", "a-http"))[0].startswith(b"HTTP/1.0 200")
        assert (await request(path, "/p/a/whoami", "b-http"))[0].startswith(b"HTTP/1.0 403")
        for route in ("/", "/apps", "/login", "/whoami", "/agent/static/chat.js", "/metrics"):
            assert (await request(path, route))[0].startswith(b"HTTP/1.0 404")
        b = project_app(front, tmp_path / "b", "b")
        front.mount("b", b)
        await front.start_app("b")
        assert (await request(path, "/p/b/whoami", "b-http"))[0].startswith(b"HTTP/1.0 200")
        assert (await request(path, "/p/b/whoami", "a-http"))[0].startswith(b"HTTP/1.0 403")
        status, hello = await request(path, "/p/b/ws", "b-ws", websocket=True)
        assert b" 101 " in status and b'"hello"' in hello
        assert b" 403 " in (await request(path, "/p/b/ws", "b-http", websocket=True))[0]
        await front.unmount("b")
        assert b" 404 " in (await request(path, "/p/b/whoami", "b-http"))[0]
    finally:
        await stop(task)
    assert not path.exists()

    restarted = front_door()
    ready = asyncio.Event()
    task = asyncio.create_task(restarted.serve(on_ready=ready.set, unix_socket=path))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert b" 404 " in (await request(path, "/apps"))[0]
    finally:
        await stop(task)
    assert not path.exists()


async def test_hosted_urls_resolve_under_external_project_prefix(tmp_path):
    front = front_door()
    front.mount("a", project_app(front, tmp_path / "a", "a"))
    client = make_test_client(front.app)
    headers = {
        "Authorization": "Bearer a-http",
        "Origin": "http://127.0.0.1:%d" % DEFAULT_PORT,
    }
    response = await client.post(
        "/p/a/upload", headers=headers, body=b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00pixels"
    )
    assert response.status_code == 200
    asset = json.loads(response.body)["url"]
    external = "https://host/w/workspace/p/a/"
    assert urljoin(external, asset).startswith(external + "asset/")
    assert (await client.get("/p/a/" + asset, headers=headers)).status_code == 200

    bare = await client.get("/p/a?key=value", headers=headers)
    assert (
        urljoin(external[:-1] + "?key=value", bare.headers["Location"]) == external + "?key=value"
    )
    await front.unmount("a", moved_to="b")
    for path, original in (
        ("/p/a?key=value", external[:-1] + "?key=value"),
        ("/p/a/?key=value", external + "?key=value"),
    ):
        response = await client.get(path, headers=headers)
        assert urljoin(original, response.headers["Location"]) == (
            "https://host/w/workspace/p/b/?key=value"
        )


async def test_unix_socket_refuses_existing_path_and_preserves_it(tmp_path):
    path = tmp_path / "listener.sock"
    existing = socket.socket(socket.AF_UNIX)
    existing.bind(str(path))
    try:
        original = os.lstat(path).st_ino
        with pytest.raises(OSError):
            await front_door().serve(unix_socket=path)
        assert os.lstat(path).st_ino == original
    finally:
        existing.close()
        path.unlink()


async def test_unix_socket_shutdown_preserves_replacement_inode(tmp_path):
    path = tmp_path / "listener.sock"
    front = front_door()
    ready = asyncio.Event()
    task = asyncio.create_task(front.serve(on_ready=ready.set, unix_socket=path))
    replacement = socket.socket(socket.AF_UNIX)
    try:
        await asyncio.wait_for(ready.wait(), 5)
        path.unlink()
        replacement.bind(str(path))
        inode = os.lstat(path).st_ino
        await stop(task)
        assert os.lstat(path).st_ino == inode
    finally:
        if not task.done():
            await stop(task)
        replacement.close()
        path.unlink(missing_ok=True)
