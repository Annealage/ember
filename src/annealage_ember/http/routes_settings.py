"""Routes behind the settings window: what this run is using, what is saved,
and the diagnostics beside them.

Registers, against one served directory:

    GET  /settings   every setting's effective value and provenance, what is
                      saved on disk but not in effect, how the window lays the
                      keys out, and the diagnostics block
    PUT  /settings   validate a batch of changes and write each to its own layer

and sets ``app.agent_settings_payload``, the coroutine building the ``GET`` body,
for a product that publishes the window's contents rather than serving them from
this process (hosted Loom's shared projects, whose page reads a projection).

Both routes go through the app's ``identity.BrowserAuth`` (a permitted ``Origin``,
then a tailnet login or the browser token), and refuse with the same
opaque response ``/ws`` returns, so neither tells an unauthenticated caller
which check it failed. ``PUT`` is privilege-relevant beyond the obvious: it can
change the bind address for the next run, so it validates and rejects rather
than merging what it is handed, and refuses outright to write a token or
``bypassPermissions`` (``settings.apply`` owns both refusals).

**Effective and saved are different questions, and this route answers both.**
For a restart-effect key, what is in effect is what this process resolved at
startup: reporting a freshly read file instead would claim a port the server is
not listening on. A settings window that showed only that could not confirm a
write it had just made, so anything now on disk that differs is reported under
``pending``, which is how the window says "9000 saved, this run is still on
8765" rather than silently discarding the write or lying about it. A file edited
by hand while the server runs surfaces the same way.

A load-effect key works the other way round, because each page applies it as it
loads: for a browser asking now, the value on disk is the one in effect, so
those keys report the fresh resolution and never appear in ``pending``.
Reporting the startup value for them would leave every later page applying a
preference the human had already changed.

Diagnostics duplicates the product's ``doctor`` command (Mesh:
``annealage-mesh doctor``) on purpose: a remote user
looking at a phone has no terminal to run it in, which is exactly when knowing
whether the ``claude`` binary was found matters. Both read one collector, so
they cannot drift.
"""

import asyncio
import functools
import sys
import weakref

from .. import diagnostics, product
from .. import settings as settings_module
from . import read_json_body
from .ws import refusal

#: The settings a mounted app neither applies nor saves: the front door it is
#: served under owns the process's one listening socket.
BIND_KEYS = ("host", "port")

# Hosted projects can tune project preferences; binding, model/provider selection
# and credentials stay in trusted service configuration.
HOSTED_FROZEN_KEYS = frozenset(("backend", "model", "omp_base_url", "omp_api_key", "datum_url"))

# Mounted projects share the user file. Serialize read/merge/replace and its
# notification across all apps on the serving loop.
_SAVE_LOCKS = weakref.WeakKeyDictionary()
_SAVE_TASKS = set()


def _save_finished(task):
    _SAVE_TASKS.discard(task)
    if not task.cancelled():
        # Retrieve exceptions even if the disconnected request no longer waits.
        exc = task.exception()
        if exc is not None:
            sys.stderr.write("error: settings save failed: %r\n" % exc)


def _save_lock():
    loop = asyncio.get_running_loop()
    lock = _SAVE_LOCKS.get(loop)
    if lock is None:
        lock = _SAVE_LOCKS[loop] = asyncio.Lock()
    return lock


def _hosted_frozen(name):
    lowered = name.lower()
    return name in HOSTED_FROZEN_KEYS or any(
        part in lowered
        for part in ("provider", "credential", "secret", "api_key", "password", "_token")
    )


def _hosted_visible(name):
    key = settings_module.KEYS_BY_NAME.get(name)
    return not _hosted_frozen(name) and key is not None and settings_module.PROJECT in key.layers


#: Why, as the settings window shows it and a refused write says it.
MOUNTED_BIND_REASON = (
    "this workspace is served by a front door that owns the address and port "
    "for every workspace, so it has no host or port of its own"
)


def register_settings_routes(
    app,
    serve_dir,
    *,
    auth,
    settings=None,
    session_id=None,
    bind=None,
    port=None,
    state_dir=None,
    hosted_mode=False,
    mounted=False,
    browser_runtime_controls=True,
    model_controls=None,
    provider_login=False,
):
    """Register GET/PUT settings routes.

    ``provider_login`` says whether the app serves the provider login routes;
    the window asks for the provider list only when it does.

    Hosted mode filters service-controlled settings and writes only to the
    supplied per-project cache directory. ``model_controls`` is an explicit
    product opt-in to administrator model settings, independent of the
    WebSocket's live runtime controls. It cannot opt into hosted mode.
    Its optional async ``on_save(changes)`` runs after a successful save of
    control keys; ``status()`` reports current application state. Their JSON
    results are returned as ``model_apply``, distinct from persistence.
    """
    state_dir = state_dir or serve_dir
    if settings is None:
        settings = settings_module.resolve(state_dir)
    controls = model_controls if not hosted_mode else None
    control_keys = set()
    if controls:
        for row in (*controls["groups"].values(), *controls["agents"]):
            control_keys.update((row["model"], row["effort"]))
        if controls.get("profile"):
            control_keys.add(controls["profile"]["key"])
        for name in control_keys:
            key = settings_module.KEYS_BY_NAME.get(name)
            if key is None or key.effect != "restart" or name == "backend":
                raise ValueError("model controls require restart-only model/effort keys")
            if settings_module.USER not in key.layers:
                raise ValueError("administrator model controls require user-writable keys")
    hidden_runtime_keys = (
        {"backend", "model", "effort"} - control_keys if not browser_runtime_controls else set()
    )
    control_startup = None
    if controls:
        control_startup = (
            controls.get("startup") or settings_module.resolve(None, flags=settings.flags).to_wire()
        )

    async def _payload():
        """The response body both routes return, built off the event loop.

        ``diagnostics.collect`` runs ``git --version`` and ``claude
        --version`` and reads the lock file, so it goes through the executor
        like every other blocking call in this package. Re-resolving the
        settings reads two small TOML files and goes with it.
        """
        loop = asyncio.get_running_loop()
        session = getattr(app, "agent_session", None)
        collect = functools.partial(
            diagnostics.collect,
            serve_dir,
            session_id=session_id,
            bind=bind,
            port=port,
            backend=None if hosted_mode else settings["backend"],
            omp_base_url=None if hosted_mode else settings["omp_base_url"],
            omp_api_key=None if hosted_mode else settings["omp_api_key"],
            backend_logs=None if hosted_mode else getattr(session, "backend_logs", None),
        )
        facts = {}
        if not hosted_mode:
            facts = await loop.run_in_executor(None, collect)
        wire = settings.to_wire()
        if control_startup is not None:
            for name in control_keys:
                wire[name] = dict(control_startup[name])
        if hosted_mode:
            wire = {name: entry for name, entry in wire.items() if _hosted_visible(name)}
        if hidden_runtime_keys:
            wire = {name: entry for name, entry in wire.items() if name not in hidden_runtime_keys}
        if mounted:
            for name in BIND_KEYS:
                if name in wire:
                    wire[name].update(editable=False, in_effect=False, reason=MOUNTED_BIND_REASON)
        installed = product.current()
        body = {
            "ok": True,
            "settings": wire,
            "sections": [
                {
                    "title": section["title"],
                    "keys": [
                        name
                        for name in section["keys"]
                        if (not hosted_mode or _hosted_visible(name))
                        and name not in hidden_runtime_keys
                    ],
                }
                for section in settings_module.sections()
                if any(
                    (not hosted_mode or _hosted_visible(name)) and name not in hidden_runtime_keys
                    for name in section["keys"]
                )
            ],
            "product": {
                "title": installed.title,
                "version": installed.version,
                "state_dirname": installed.state_dirname,
            },
            "diagnostics": {} if hosted_mode else facts,
            "provider_login": bool(provider_login) and not hosted_mode,
        }
        if controls:
            runtime_info = getattr(app, "agent_runtime_info", {})
            catalogue = controls.get("model_catalog")
            models = await loop.run_in_executor(None, catalogue) if catalogue else None
            body["model_controls"] = {
                "groups": controls["groups"],
                "agents": controls["agents"],
                "models": list(models if models is not None else runtime_info.get("models") or [])
                if not catalogue or models is not None
                else [],
                "models_error": bool(catalogue and models is None),
                "runtime": runtime_info.get("resolved_runtime"),
                "session_id": runtime_info.get("id"),
            }
            if controls.get("profile"):
                body["model_controls"]["profile"] = controls["profile"]
            if controls.get("efforts") is not None:
                body["model_controls"]["efforts"] = controls["efforts"]
            status = controls.get("status")
            if status:
                try:
                    body["model_apply"] = await status()
                except Exception as exc:
                    body["model_apply"] = {"status": "error", "error": str(exc)}

        # What is on disk now, which after a write is not what this run started
        # with. A hand-edited file that no longer parses must not take the whole
        # window down with it, since the window is where someone would go to
        # find out what is wrong, so the failure is reported as a field rather
        # than raised.
        try:
            saved = await loop.run_in_executor(
                None, functools.partial(settings_module.resolve, state_dir, flags=settings.flags)
            )
            saved_controls = None
            if controls:
                saved_controls = await loop.run_in_executor(
                    None, functools.partial(settings_module.resolve, None, flags=settings.flags)
                )
        except settings_module.SettingsError as exc:
            body["pending"] = {}
            body["saved_error"] = str(exc)
            return body

        # "In effect" means something different per key, and conflating the two
        # is what would make this route lie. A restart-effect key is in effect
        # as this process resolved it at startup, whatever the file says now. A
        # load-effect key is applied by each page as it loads, so for a page
        # asking right now the value on disk *is* the one in effect, and
        # reporting the startup value would leave the browser applying a stale
        # preference forever.
        pending = {}
        for name, entry in wire.items():
            if entry.get("in_effect") is False:
                continue
            source = saved_controls if name in control_keys else saved
            if entry["effect"] == "load":
                entry["value"] = source[name]
                entry["from"] = source.provenance(name)
            elif source[name] != entry["value"] or (
                name in control_keys and source.provenance(name) != entry["from"]
            ):
                pending[name] = {"value": source[name], "from": source.provenance(name)}
        body["pending"] = pending
        return body

    # The same read for a product that publishes the window's contents itself, with no request to
    # authenticate: a hosted product whose page reads its projections, not this process.
    app.agent_settings_payload = _payload

    @app.get("/settings")
    async def get_settings(req):
        if auth.authenticate(req, "project.read" if hosted_mode else None) is None:
            return refusal()
        return await _payload(), 200

    @app.put("/settings")
    async def put_settings(req):
        if auth.authenticate(req, "project.write" if hosted_mode else None) is None:
            return refusal()

        data, error = await read_json_body(req)
        if error is not None:
            return error
        if not isinstance(data, dict):
            return {"ok": False, "error": "body must be a JSON object"}, 400
        unknown = sorted(set(data) - {"changes"})
        if unknown:
            return {"ok": False, "error": "unknown body field: %s" % ", ".join(unknown)}, 400
        changes = data.get("changes")
        if not isinstance(changes, dict):
            return {
                "ok": False,
                "error": 'body must be {"changes": {...}} '
                "with an object of setting names to values",
            }, 400
        if not changes:
            return {"ok": False, "error": "changes is empty; nothing to write"}, 400
        if not browser_runtime_controls:
            restricted = sorted(name for name in changes if name in hidden_runtime_keys)
            if restricted:
                return {
                    "ok": False,
                    "error": "backend, model and effort are configured by the operator, "
                    "not in the browser: %s" % ", ".join(restricted),
                }, 400
        if hosted_mode:
            refused = sorted(
                name
                for name in changes
                if name in BIND_KEYS
                or _hosted_frozen(name)
                or (
                    name in settings_module.KEYS_BY_NAME
                    and settings_module.PROJECT not in settings_module.KEYS_BY_NAME[name].layers
                )
            )
            if refused:
                return {
                    "ok": False,
                    "error": "service configuration cannot be set here: %s" % ", ".join(refused),
                }, 400
        else:
            refused = sorted(name for name in BIND_KEYS if name in changes) if mounted else ()
        if refused:
            return {
                "ok": False,
                "error": "%s cannot be set here: %s" % (" and ".join(refused), MOUNTED_BIND_REASON),
            }, 400

        async def persist_and_notify():
            loop = asyncio.get_running_loop()
            apply_result = None
            # This task owns the lock through the executor write and callback,
            # even if the requesting client disconnects while either runs.
            async with _save_lock():
                try:
                    _resolved, written = await loop.run_in_executor(
                        None,
                        functools.partial(
                            settings_module.apply,
                            state_dir,
                            changes,
                            flags=settings.flags,
                            layer="project" if hosted_mode else None,
                            layer_overrides=dict.fromkeys(control_keys, settings_module.USER),
                        ),
                    )
                except settings_module.SettingsError as exc:
                    return None, None, ({"ok": False, "error": str(exc)}, 400)
                except OSError as exc:
                    sys.stderr.write("error: could not write settings: %s\n" % exc)
                    return (
                        None,
                        None,
                        (
                            {"ok": False, "error": "could not write the settings file: %s" % exc},
                            500,
                        ),
                    )
                callback = controls.get("on_save") if controls else None
                if callback and control_keys.intersection(changes):
                    try:
                        apply_result = await callback(dict(changes))
                    except Exception as exc:
                        apply_result = {"status": "error", "error": str(exc)}
            return written, apply_result, None

        task = asyncio.create_task(persist_and_notify())
        _SAVE_TASKS.add(task)
        task.add_done_callback(_save_finished)
        written, apply_result, error = await asyncio.shield(task)
        if error is not None:
            return error

        body = await _payload()
        body["written"] = written
        if apply_result is not None:
            body["model_apply"] = apply_result
        return body, 200
