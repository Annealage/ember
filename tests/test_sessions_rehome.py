"""``sessions.rehome``: a project directory moved to a new name keeps its
conversations. The recorded project key is what makes a session known to a
directory, so a move without it leaves ``-c`` and a resume finding nothing."""

import hashlib
import json
import os
import shutil

import pytest

from annealage_ember import sessions


def _project_with_session(root, name="before"):
    old = root / name
    sid = sessions.create_session(old)
    omp = sessions.state_dir(old) / "omp"
    omp.mkdir()
    file = omp / "2026-10-19_abc.jsonl"
    header = {"type": "session", "version": 3, "id": "abc", "cwd": str(old.resolve())}
    body = b'{"type":"message","text":"hello \xc3\xa9 world"}\n'
    file.write_bytes(
        b'{"type":"title","v":1,"pad":"   "}\n'
        + json.dumps(header, separators=(",", ":")).encode()
        + b"\n"
        + body
    )
    sessions.set_omp_session_file(old, sid, str(file))
    sessions.record_last_session(old, sid)
    return old, sid, body


def test_a_moved_project_finds_its_sessions_and_its_omp_conversation_again(tmp_path):
    old, sid, body = _project_with_session(tmp_path)
    new = tmp_path / "after"
    os.rename(old, new)
    assert sessions.get_session_info(new, sid) is None  # the guard works: not this directory's
    assert sessions.resolve_continue(new) is None

    assert sessions.rehome(old, new) == {"sessions": 1, "omp_files": 1}

    info = sessions.get_session_info(new, sid)
    assert info is not None and sessions.resolve_continue(new) == sid
    moved = new.resolve() / ".toy" / "omp" / "2026-10-19_abc.jsonl"
    assert info.omp_session_file == str(moved)
    lines = moved.read_bytes().split(b"\n")
    assert json.loads(lines[1])["cwd"] == str(new.resolve())
    assert lines[0] == b'{"type":"title","v":1,"pad":"   "}'  # not the line omp rewrites in place
    assert lines[2] + b"\n" == body  # the conversation itself is copied as it was

    # Nothing left to change, and the move can be undone.
    assert sessions.rehome(old, new) == {"sessions": 0, "omp_files": 0}
    os.rename(new, old)
    assert sessions.rehome(new, old) == {"sessions": 1, "omp_files": 1}
    assert sessions.get_session_info(old, sid) is not None


def test_a_session_recorded_against_another_directory_is_left_alone(tmp_path):
    old, sid, _body = _project_with_session(tmp_path)
    other = sessions.create_session(old, "20260101T000000Z-other")
    meta = sessions.meta_path(old, other)
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["project_key"] = sessions.project_key_for_directory(tmp_path / "elsewhere")
    meta.write_text(json.dumps(data), encoding="utf-8")
    new = tmp_path / "after"
    os.rename(old, new)

    assert sessions.rehome(old, new)["sessions"] == 1
    assert json.loads(sessions.meta_path(new, other).read_text(encoding="utf-8")) == data


def _hosted_import(tmp_path):
    old_state = tmp_path / "legacy" / "scratch" / "state"
    old_cwd = tmp_path / "legacy" / "scratch" / "project" / "design"
    old_native = tmp_path / "legacy" / "usage"
    old_cwd.mkdir(parents=True)
    old_native.mkdir(parents=True)
    sid = sessions.create_session(old_state)
    native = old_native / "source.jsonl"
    native.write_bytes(
        json.dumps({"type": "session", "version": 3, "id": "native", "cwd": str(old_cwd)}).encode()
        + b'\n{"type":"message","message":{"role":"user","content":"remember"}}\n'
    )
    sessions.set_omp_session_file(old_state, sid, str(native))
    events = sessions.events_path(old_state, sid)
    events.write_bytes(b'{"seq":1,"event":{"kind":"input_sent","client_id":"ambiguous"}}\n')
    pending = sessions.state_dir(old_state) / "pending"
    pending.mkdir()
    (pending / "opaque-marker").write_bytes(b"pending evidence")
    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copytree(sessions.state_dir(old_state), sessions.state_dir(stage))
    staged_native = sessions.state_dir(stage) / "omp"
    staged_native.mkdir()
    staged_file = staged_native / "renamed.jsonl"
    shutil.copyfile(native, staged_file)
    final = tmp_path / "projects" / "project" / "design"
    final_native = sessions.state_dir(final) / "omp"
    binding = {
        "staged_state_root": stage,
        "final_state_root": final,
        "old_state_root": old_state,
        "old_cwd": old_cwd,
        "final_cwd": final,
        "old_native_dir": old_native,
        "staged_native_dir": staged_native,
        "final_native_dir": final_native,
        "old_native_file": native,
        "staged_native_file": staged_file,
        "final_native_file": final_native / "renamed.jsonl",
        "native_sha256": hashlib.sha256(native.read_bytes()).hexdigest(),
    }
    return sid, native, events, stage, final, staged_file, binding


def test_hosted_import_rebinds_independent_source_and_final_roots(tmp_path):
    sid, source, events, stage, final, native, binding = _hosted_import(tmp_path)
    source_bytes = source.read_bytes()
    event_bytes = events.read_bytes()
    sessions.rehome_import_session(sid, **binding)
    meta = json.loads(sessions.meta_path(stage, sid).read_text())
    assert meta["project_key"] == sessions.project_key_for_directory(final)
    assert meta["omp_session_file"] == str(binding["final_native_file"])
    assert json.loads(native.read_bytes().splitlines()[0])["cwd"] == str(final)
    assert native.read_bytes().splitlines()[1:] == source_bytes.splitlines()[1:]
    assert source.read_bytes() == source_bytes
    assert sessions.events_path(stage, sid).read_bytes() == event_bytes
    assert (
        sessions.state_dir(stage) / "pending" / "opaque-marker"
    ).read_bytes() == b"pending evidence"
    final.parent.mkdir(parents=True)
    os.rename(stage, final)
    assert sessions.get_session_info(final, sid).omp_session_file == str(
        binding["final_native_file"]
    )
    assert binding["final_native_file"].is_file()


@pytest.mark.parametrize(
    "change",
    [
        {"old_state_root": "/wrong/state"},
        {"old_cwd": "/wrong/project"},
        {"old_cwd": "/annealage/recovered"},
        {"native_sha256": "0" * 64},
        {"old_native_file": "/wrong/usage/source.jsonl"},
        {"staged_native_file": "/wrong/stage/source.jsonl"},
        {"final_native_file": "/wrong/final/source.jsonl"},
        {"native_sha256": None},
    ],
)
def test_hosted_import_refuses_mismatched_evidence_without_changing_files(tmp_path, change):
    sid, source, _events, stage, _final, native, binding = _hosted_import(tmp_path)
    before_meta = sessions.meta_path(stage, sid).read_bytes()
    before_native = native.read_bytes()
    before_source = source.read_bytes()
    binding.update(change)
    with pytest.raises(ValueError):
        sessions.rehome_import_session(sid, **binding)
    assert sessions.meta_path(stage, sid).read_bytes() == before_meta
    assert native.read_bytes() == before_native
    assert source.read_bytes() == before_source


@pytest.mark.parametrize("overlap", ["state", "native"])
def test_hosted_import_refuses_to_mutate_source_paths(tmp_path, overlap):
    sid, source, _events, _stage, _final, _native, binding = _hosted_import(tmp_path)
    source_meta = sessions.meta_path(binding["old_state_root"], sid)
    before_meta, before_native = source_meta.read_bytes(), source.read_bytes()
    if overlap == "state":
        binding["staged_state_root"] = binding["old_state_root"]
    else:
        binding["staged_native_dir"] = binding["old_native_dir"]
        binding["staged_native_file"] = binding["old_native_file"]
    with pytest.raises(ValueError, match="source"):
        sessions.rehome_import_session(sid, **binding)
    assert source_meta.read_bytes() == before_meta
    assert source.read_bytes() == before_native


@pytest.mark.asyncio
async def test_hosted_import_keeps_pending_and_ambiguous_input_recovery(tmp_path):
    from annealage_ember.session.base import UserTurn
    from annealage_ember.session.events import EventLog
    from annealage_ember.session.inbox import Inbox

    sid, _source, _events, stage, final, _native, binding = _hosted_import(tmp_path)
    event_path = sessions.events_path(stage, sid)
    event_path.unlink()
    log = EventLog(str(event_path))
    inbox = Inbox(log, sessions.state_dir(stage) / "pending", sid)
    try:
        for client_id in ("queued", "uncertain"):
            await inbox.accept(
                UserTurn(turn=1, blocks=[{"type": "text", "text": client_id}], client_id=client_id)
            )
        await inbox.sent("uncertain")
    finally:
        await inbox.close()
        log.close()
    sessions.rehome_import_session(sid, **binding)
    final.parent.mkdir(parents=True)
    os.rename(stage, final)
    log = EventLog(str(sessions.events_path(final, sid)))
    inbox = Inbox(log, sessions.state_dir(final) / "pending", sid)
    try:
        queued = await inbox.recover()
        assert [event["client_id"] for event in queued] == ["queued"]
        assert (await inbox.lookup("uncertain"))[1] == "delivery_uncertain"
    finally:
        await inbox.close()
        log.close()


def test_hosted_import_rehomes_session_without_native_file(tmp_path):
    old = tmp_path / "old"
    sid = sessions.create_session(old)
    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copytree(sessions.state_dir(old), sessions.state_dir(stage))
    final = tmp_path / "final"
    sessions.rehome_import_session(
        sid,
        staged_state_root=stage,
        final_state_root=final,
        old_state_root=old,
    )
    meta = json.loads(sessions.meta_path(stage, sid).read_text())
    assert meta["project_key"] == sessions.project_key_for_directory(final)
    assert "omp_session_file" not in meta
