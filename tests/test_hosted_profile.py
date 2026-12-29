import os
import subprocess

import pytest
import yaml

from annealage_ember.hosted_profile import (
    AUTH_FILE_ENV,
    GATEWAY_TOKEN_FILE_ENV,
    GATEWAY_URL_ENV,
    MODELS_FILE_ENV,
    USAGE_DIR_ENV,
    WORKSPACE_PLAN_ENV,
    HostedProfileError,
    hosted_profile,
    validate_workspace_models,
)


@pytest.fixture
def mounts(tmp_path):
    mount = tmp_path / "omp-auth"
    mount.mkdir()
    (mount / "agent.db").write_bytes(b"credentials")
    usage = tmp_path / "usage"
    usage.mkdir()
    env = {AUTH_FILE_ENV: str(mount / "agent.db"), USAGE_DIR_ENV: str(usage)}
    return mount, usage, env


def test_profile_links_only_the_mounted_auth_file_and_names_the_usage_dir(tmp_path, mounts):
    mount, usage, env = mounts
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with hosted_profile(env, mount=mount, parent=scratch) as profile:
        assert [p.name for p in profile.agent_dir.iterdir()] == ["agent.db"]
        assert (profile.agent_dir / "agent.db").is_symlink()
        assert (profile.agent_dir / "agent.db").read_bytes() == b"credentials"
        assert profile.session_dir == usage.resolve()
        assert profile.agent_dir.parent == scratch
    assert not profile.agent_dir.exists()
    assert (mount / "agent.db").read_bytes() == b"credentials"  # the target survives cleanup


def test_profile_is_cleaned_when_the_body_raises(tmp_path, mounts):
    mount, _, env = mounts
    with pytest.raises(RuntimeError):
        with hosted_profile(env, mount=mount, parent=tmp_path) as profile:
            raise RuntimeError("boom")
    assert not profile.agent_dir.exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda mount, usage, env: env.pop(AUTH_FILE_ENV),
        lambda mount, usage, env: env.update({AUTH_FILE_ENV: ""}),
        lambda mount, usage, env: env.update({AUTH_FILE_ENV: "agent.db"}),
        lambda mount, usage, env: env.update({AUTH_FILE_ENV: str(mount / "missing" / "agent.db")}),
        lambda mount, usage, env: env.update({AUTH_FILE_ENV: str(mount / "other.db")}),
        lambda mount, usage, env: env.pop(USAGE_DIR_ENV),
        lambda mount, usage, env: env.update({USAGE_DIR_ENV: "usage"}),
        lambda mount, usage, env: env.update({USAGE_DIR_ENV: str(usage / "absent")}),
    ],
)
def test_missing_or_malformed_mounts_are_refused(tmp_path, mounts, change):
    mount, usage, env = mounts
    change(mount, usage, env)
    with pytest.raises(HostedProfileError):
        with hosted_profile(env, mount=mount, parent=tmp_path):
            pass


def test_an_auth_file_outside_the_mount_is_refused_even_through_a_symlink(tmp_path, mounts):
    mount, _, env = mounts
    elsewhere = tmp_path / "operator"
    elsewhere.mkdir()
    (elsewhere / "agent.db").write_bytes(b"operator")
    direct = {**env, AUTH_FILE_ENV: str(elsewhere / "agent.db")}
    with pytest.raises(HostedProfileError, match="outside"):
        with hosted_profile(direct, mount=mount, parent=tmp_path):
            pass
    (mount / "sub").mkdir()
    (mount / "sub" / "agent.db").symlink_to(elsewhere / "agent.db")
    linked = {**env, AUTH_FILE_ENV: str(mount / "sub" / "agent.db")}
    with pytest.raises(HostedProfileError, match="outside"):
        with hosted_profile(linked, mount=mount, parent=tmp_path):
            pass


@pytest.mark.parametrize(
    "name",
    ["ANNEALAGE_INFERENCE_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "PI_CODING_AGENT_DIR"],
)
def test_ambient_credentials_are_refused_not_ignored(tmp_path, mounts, name):
    mount, _, env = mounts
    with pytest.raises(HostedProfileError, match=name):
        with hosted_profile({**env, name: "x"}, mount=mount, parent=tmp_path):
            pass


def test_defaults_read_the_process_environment(tmp_path, mounts, monkeypatch):
    mount, usage, env = mounts
    from annealage_ember.hosted_profile import AMBIENT_CREDENTIAL_ENV

    for name in AMBIENT_CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with hosted_profile(mount=mount, parent=tmp_path) as profile:
        assert profile.session_dir == usage.resolve()


def test_a_mounted_models_file_is_linked_beside_the_auth_file(tmp_path, mounts):
    mount, usage, env = mounts
    (mount / "models.yml").write_text("providers: {}\n")
    with hosted_profile(
        {**env, MODELS_FILE_ENV: str(mount / "models.yml")}, mount=mount, parent=tmp_path
    ) as profile:
        assert sorted(p.name for p in profile.agent_dir.iterdir()) == ["agent.db", "models.yml"]
        assert (profile.agent_dir / "models.yml").read_text() == "providers: {}\n"
    assert (mount / "models.yml").exists()


def test_resident_profile_follows_projected_models_updates(tmp_path, mounts):
    mount, _, env = mounts
    config = tmp_path / "config"
    config.mkdir()
    for revision in ("first", "second"):
        (config / revision).mkdir()
        (config / revision / "models.yml").write_text(revision)
    (config / "..data").symlink_to("first")
    (config / "models.yml").symlink_to("..data/models.yml")
    env = {**env, MODELS_FILE_ENV: str(config / "models.yml")}
    with hosted_profile(env, mount=mount, models_mount=config, parent=tmp_path) as profile:
        models = profile.agent_dir / "models.yml"
        assert models.read_text() == "first"
        (config / "next").symlink_to("second")
        (config / "next").replace(config / "..data")
        (config / "first/models.yml").unlink()
        (config / "first").rmdir()
        assert models.read_text() == "second"
    assert not profile.agent_dir.exists()
    assert (config / "models.yml").read_text() == "second"


def test_a_models_file_in_a_sibling_mount_needs_that_mount_named(tmp_path, mounts):
    mount, usage, env = mounts
    sibling = tmp_path / "omp-config"
    sibling.mkdir()
    (sibling / "models.yml").write_text("x")
    env = {**env, MODELS_FILE_ENV: str(sibling / "models.yml")}
    with pytest.raises(HostedProfileError):
        with hosted_profile(env, mount=mount, parent=tmp_path):
            pass
    with hosted_profile(env, mount=mount, models_mount=sibling, parent=tmp_path) as profile:
        assert (profile.agent_dir / "models.yml").is_symlink()


@pytest.mark.parametrize("where", ["relative", "misnamed", "missing", "outside", "escape"])
def test_a_bad_models_file_is_refused(tmp_path, mounts, where):
    mount, usage, env = mounts
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "models.yml").write_text("x")
    (mount / "other.yml").write_text("x")
    (mount / "link.yml").mkdir()
    (mount / "link.yml" / "models.yml").symlink_to(elsewhere / "models.yml")
    value = {
        "relative": "models.yml",
        "misnamed": str(mount / "other.yml"),
        "missing": str(mount / "models.yml"),
        "outside": str(elsewhere / "models.yml"),
        "escape": str(mount / "link.yml" / "models.yml"),
    }[where]
    with pytest.raises(HostedProfileError):
        with hosted_profile({**env, MODELS_FILE_ENV: value}, mount=mount, parent=tmp_path):
            pass


@pytest.fixture
def workspace(mounts, monkeypatch):
    monkeypatch.setattr(os, "environ", {})
    mount, _, env = mounts
    env[WORKSPACE_PLAN_ENV] = "normal"
    return mount, env


@pytest.mark.parametrize("plan", ["normal", "pro"])
def test_workspace_uses_only_native_auth(workspace, plan):
    mount, env = workspace
    (mount / "models.yml").write_text("providers: {}")
    with hosted_profile({**env, WORKSPACE_PLAN_ENV: plan}, mount=mount) as profile:
        assert [p.name for p in profile.agent_dir.iterdir()] == ["agent.db"]
        assert (profile.agent_dir / "agent.db").resolve() == mount / "agent.db"


@pytest.mark.parametrize(
    "key",
    [
        WORKSPACE_PLAN_ENV,
        MODELS_FILE_ENV,
        GATEWAY_URL_ENV,
        GATEWAY_TOKEN_FILE_ENV,
        "ANTHROPIC_BASE_URL",
        "FOUNDRY_BASE_URL",
        "OPENAI_BASE_URL",
        "PI_PROXY_OPENAI_CODEX",
        "OMP_AUTH_BROKER_URL",
        "OPENAI_CODEX_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "OMP_PROFILE",
    ],
)
@pytest.mark.parametrize("in_process", [True, False])
def test_workspace_rejects_invalid_plan_or_overrides(workspace, key, in_process):
    mount, env = workspace
    target = os.environ if in_process else env
    target[key] = "" if key in (MODELS_FILE_ENV, GATEWAY_URL_ENV, GATEWAY_TOKEN_FILE_ENV) else "bad"
    with pytest.raises(HostedProfileError), hosted_profile(env, mount=mount):
        pytest.fail("workspace restriction bypassed")


def test_explicit_mapping_cannot_hide_process_workspace_plan(workspace):
    mount, env = workspace
    os.environ[WORKSPACE_PLAN_ENV] = env.pop(WORKSPACE_PLAN_ENV)
    env["GEMINI_BASE_URL"] = "https://other.invalid"
    with pytest.raises(HostedProfileError, match="endpoint"), hosted_profile(env, mount=mount):
        pytest.fail("workspace restriction bypassed")


@pytest.mark.parametrize(
    "models",
    [
        [],
        ["custom/local"],
        ["openai/gpt-5", "openai-codex/gpt-5"],
        ["google/"],
        ["google/../model"],
        ["anthropic/model?endpoint=evil"],
        ["anthropic/model:high"],
        [None],
    ],
)
def test_workspace_models_require_one_native_provider(models):
    with pytest.raises(HostedProfileError, match="workspace model"):
        validate_workspace_models(iter(models))


@pytest.fixture
def gateway(tmp_path, mounts, monkeypatch):
    from annealage_ember.hosted_profile import AMBIENT_CREDENTIAL_ENV, GATEWAY_AMBIENT_ENV

    for name in (*AMBIENT_CREDENTIAL_ENV, *GATEWAY_AMBIENT_ENV):
        monkeypatch.delenv(name, raising=False)
    mount, usage, _ = mounts
    token = tmp_path / "gateway token's file"
    token.write_text("scoped-token\n")
    return (
        mount,
        usage,
        token,
        {
            GATEWAY_URL_ENV: "http://provider-gateway:4000",
            GATEWAY_TOKEN_FILE_ENV: str(token),
            USAGE_DIR_ENV: str(usage),
        },
    )


def test_gateway_merges_models_and_reads_token_at_command_execution(tmp_path, gateway):
    mount, usage, token, env = gateway
    models = mount / "models.yml"
    models.write_text(
        "defaultModel: titan/local\n"
        "providers:\n"
        "  titan:\n    baseUrl: http://titan:8080\n    auth: none\n"
        "  anthropic:\n    apiKey: old-secret\n"
    )
    with hosted_profile(
        {**env, MODELS_FILE_ENV: str(models)}, mount=mount, parent=tmp_path
    ) as profile:
        assert profile.session_dir == usage.resolve()
        assert [p.name for p in profile.agent_dir.iterdir()] == ["models.yml"]
        config = yaml.safe_load((profile.agent_dir / "models.yml").read_text())
        assert config["defaultModel"] == "titan/local"
        assert config["providers"]["titan"] == {"baseUrl": "http://titan:8080", "auth": "none"}
        for name in ("anthropic", "openai-codex"):
            provider = config["providers"][name]
            assert provider["transport"] == "pi-native"
            assert provider["baseUrl"] == env[GATEWAY_URL_ENV]
            assert provider["apiKey"].startswith("!cat ")
            token.write_text("rotated-token")
            result = subprocess.run(
                provider["apiKey"][1:], shell=True, check=True, capture_output=True, text=True
            )
            assert result.stdout == "rotated-token"
        assert "old-secret" not in (profile.agent_dir / "models.yml").read_text()
        assert "rotated-token" not in (profile.agent_dir / "models.yml").read_text()
    assert not profile.agent_dir.exists()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "gateway:4000",
        "ftp://gateway",
        "http://",
        "http://user:pass@gateway",
        "http://gateway:99999",
        "http://gateway/?x=1",
        "http://gateway/#frag",
        "http://bad host",
    ],
)
def test_gateway_rejects_invalid_url(tmp_path, gateway, url):
    mount, _, _, env = gateway
    with pytest.raises(HostedProfileError, match=GATEWAY_URL_ENV):
        with hosted_profile({**env, GATEWAY_URL_ENV: url}, mount=mount, parent=tmp_path):
            pass


@pytest.mark.parametrize(
    "failure",
    ["missing_url", "missing_token", "relative", "absent", "empty", "directory", "legacy"],
)
def test_gateway_fails_closed(tmp_path, gateway, failure):
    mount, usage, token, env = gateway
    if failure == "missing_url":
        del env[GATEWAY_URL_ENV]
    elif failure == "missing_token":
        del env[GATEWAY_TOKEN_FILE_ENV]
    elif failure == "relative":
        env[GATEWAY_TOKEN_FILE_ENV] = "token"
    elif failure == "absent":
        env[GATEWAY_TOKEN_FILE_ENV] = str(tmp_path / "absent")
    elif failure == "empty":
        token.write_text(" \n")
    elif failure == "directory":
        env[GATEWAY_TOKEN_FILE_ENV] = str(tmp_path)
    else:
        env[AUTH_FILE_ENV] = str(mount / "agent.db")
    with pytest.raises(HostedProfileError):
        with hosted_profile(env, mount=mount, parent=tmp_path):
            pass


def test_gateway_rejects_unreadable_token(tmp_path, gateway, monkeypatch):
    mount, _, token, env = gateway
    original = type(token).read_bytes

    def read_bytes(path):
        if path == token:
            raise PermissionError("denied")
        return original(path)

    monkeypatch.setattr(type(token), "read_bytes", read_bytes)
    with pytest.raises(HostedProfileError, match=GATEWAY_TOKEN_FILE_ENV):
        with hosted_profile(env, mount=mount, parent=tmp_path):
            pass


@pytest.mark.parametrize("content", ["providers: [", "providers: []", "- not-a-mapping"])
def test_gateway_rejects_bad_models(tmp_path, gateway, content):
    mount, _, _, env = gateway
    models = mount / "models.yml"
    models.write_text(content)
    with pytest.raises(HostedProfileError, match=MODELS_FILE_ENV):
        with hosted_profile({**env, MODELS_FILE_ENV: str(models)}, mount=mount, parent=tmp_path):
            pass


def test_gateway_refuses_subprocess_inherited_credentials(tmp_path, gateway, monkeypatch):
    mount, _, _, env = gateway
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-secret")
    # An explicit profile mapping does not replace the environment inherited by omp.
    assert "OPENAI_API_KEY" not in env and os.environ["OPENAI_API_KEY"]
    with pytest.raises(HostedProfileError, match="OPENAI_API_KEY"):
        with hosted_profile(env, mount=mount, parent=tmp_path):
            pass


@pytest.mark.parametrize(
    "name",
    [
        "OMP_PROFILE",
        "PI_PROFILE",
        "OMP_AUTH_BROKER_URL",
        "OMP_AUTH_BROKER_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_PROFILE",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "OPENAI_CODEX_OAUTH_TOKEN",
        "GITLAB_TOKEN",
        "CLOUDFLARE_API_TOKEN",
    ],
)
@pytest.mark.parametrize("in_process", [True, False])
def test_gateway_rejects_omp_provider_and_profile_sources(
    tmp_path, gateway, monkeypatch, name, in_process
):
    mount, _, _, env = gateway
    if in_process:
        monkeypatch.setenv(name, "configured")
    else:
        env[name] = "configured"
    with pytest.raises(HostedProfileError, match=name):
        with hosted_profile(env, mount=mount, parent=tmp_path):
            pass
