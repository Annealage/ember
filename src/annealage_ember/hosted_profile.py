"""Build a temporary omp profile for a hosted run.

Workspace workers set ``ANNEALAGE_WORKSPACE_PLAN`` and use only the mounted
``ANNEALAGE_OMP_AUTH_FILE`` with stock providers and ``ANNEALAGE_USAGE_DIR``.
Legacy workers mount ``ANNEALAGE_OMP_AUTH_FILE``. Gateway workers instead set
``ANNEALAGE_OMP_GATEWAY_URL`` and ``ANNEALAGE_OMP_GATEWAY_TOKEN_FILE``.
Both use ``ANNEALAGE_USAGE_DIR`` and may supply ``ANNEALAGE_OMP_MODELS_FILE``.
The models file must be operator-owned and mounted read-only. Gateway
providers retain model definitions and capability overrides, while their
endpoints, credentials, headers and remote compaction overrides are removed.
Other provider entries are trusted and are not restricted by Ember.
The resulting paths are passed as ``omp_agent_dir`` and ``omp_session_dir``
to Ember's session or headless interfaces.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Optional, Union
from urllib.parse import urlsplit

import yaml

#: Environment variable naming the mounted omp auth file.
AUTH_FILE_ENV = "ANNEALAGE_OMP_AUTH_FILE"
#: Environment variable naming the directory omp keeps its session JSONL in.
USAGE_DIR_ENV = "ANNEALAGE_USAGE_DIR"
#: Environment variable naming the optional mounted omp ``models.yml``.
MODELS_FILE_ENV = "ANNEALAGE_OMP_MODELS_FILE"
GATEWAY_URL_ENV = "ANNEALAGE_OMP_GATEWAY_URL"
GATEWAY_TOKEN_FILE_ENV = "ANNEALAGE_OMP_GATEWAY_TOKEN_FILE"
WORKSPACE_PLAN_ENV = "ANNEALAGE_WORKSPACE_PLAN"
_WORKSPACE_PROVIDERS = {"anthropic", "openai", "openai-codex", "google", "google-ai-ultra"}
_WORKSPACE_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")
_ENDPOINT_OVERRIDES = (
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "CODEX_BASE_URL",
    "GOOGLE_BASE_URL",
    "GEMINI_BASE_URL",
    "PI_PROXY",
    "CLAUDE_CODE_USE_FOUNDRY",
    "FOUNDRY_BASE_URL",
)
#: omp reads its provider config from this file in its agent directory.
MODELS_FILE_NAME = "models.yml"
#: omp's auth store is this file in its agent directory.
AUTH_FILE_NAME = "agent.db"
#: Where the platform mounts omp's auth directory; the auth file must resolve inside it.
AUTH_MOUNT = Path("/annealage/omp-auth")
MODELS_MOUNT = Path("/annealage/omp-auth-models")
#: Credential environment variables omp would pick up; none may be present in a hosted worker.
#: ``ANNEALAGE_INFERENCE_TOKEN`` is the retired proxy token.
AMBIENT_CREDENTIAL_ENV = (
    "ANNEALAGE_INFERENCE_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "XAI_API_KEY",
    "MISTRAL_API_KEY",
    "CEREBRAS_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "PI_CODING_AGENT_DIR",
)

# omp 18.22.2 provider catalogue and auth policies, plus credential-chain
# selectors and named profiles. Applied to gateway and workspace workers.
GATEWAY_AMBIENT_ENV = tuple(
    """
    OMP_PROFILE PI_PROFILE OMP_AUTH_BROKER_URL OMP_AUTH_BROKER_TOKEN
    OPENAI_CODEX_OAUTH_TOKEN ANTHROPIC_FOUNDRY_API_KEY GOOGLE_CLOUD_API_KEY
    GOOGLE_APPLICATION_CREDENTIALS XAI_OAUTH_TOKEN COPILOT_GITHUB_TOKEN CURSOR_ACCESS_TOKEN
    AWS_BEARER_TOKEN_BEDROCK AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
    AWS_PROFILE AWS_DEFAULT_PROFILE AWS_CONFIG_FILE AWS_SHARED_CREDENTIALS_FILE
    AWS_SDK_LOAD_CONFIG AWS_EC2_METADATA_SERVICE_ENDPOINT AWS_EC2_METADATA_SERVICE_ENDPOINT_MODE
    AWS_CONTAINER_CREDENTIALS_RELATIVE_URI AWS_CONTAINER_CREDENTIALS_FULL_URI
    AWS_CONTAINER_AUTHORIZATION_TOKEN AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE
    AWS_WEB_IDENTITY_TOKEN_FILE AWS_ROLE_ARN
    ABLITERATION_API_KEY ABLIT_KEY AIAND_API_KEY ALIBABA_TOKEN_PLAN_API_KEY
    BAILIAN_TOKEN_PLAN_API_KEY BASETEN_API_KEY CHUTES_API_KEY COMMAND_CODE_API_KEY
    COMMANDCODE_API_KEY CORAL_API_KEY CORALBRICKS_API_KEY DEEPINFRA_API_KEY
    DEEPSEEK_API_KEY SILICONFLOW_API_KEY SILICONFLOW_CN_API_KEY FIREWORKS_API_KEY
    TOGETHER_API_KEY MODULAR_API_KEY TYPESAFE_API_KEY COREWEAVE_API_KEY WANDB_API_KEY
    NVIDIA_API_KEY DEVIN_API_KEY GMI_API_KEY HUGGINGFACE_HUB_TOKEN HF_TOKEN
    INCEPTION_API_KEY KIRO_API_KEY MOONSHOT_API_KEY KIMI_API_KEY STEPFUN_API_KEY
    HELMCODE_API_KEY MODEL_API_KEY META_API_KEY NANO_GPT_API_KEY NOVITA_API_KEY
    VENICE_API_KEY AI_GATEWAY_API_KEY VERCEL_AI_GATEWAY_API_KEY
    CLOUDFLARE_AI_GATEWAY_API_KEY CLOUDFLARE_API_TOKEN CLOUDFLARE_AUTH_TOKEN
    LIQUID_API_KEY NACE_API_KEY SNOWFLAKE_PAT LITELLM_API_KEY BIFROST_API_KEY
    MODAL_PROXY_TOKEN KILO_API_KEY ZAI_API_KEY ZENMUX_API_KEY ZHIPU_API_KEY
    UMANS_AI_CODING_PLAN_API_KEY QIANFAN_API_KEY QWEN_OAUTH_TOKEN QWEN_PORTAL_API_KEY
    SYNTHETIC_API_KEY MINIMAX_CODE_API_KEY MINIMAX_CODE_CN_API_KEY MINIMAX_API_KEY
    ALIBABA_CODING_PLAN_API_KEY SAKANA_API_KEY FUGU_API_KEY SAMBANOVA_API_KEY
    SCW_SECRET_KEY SCW_API_KEY OTARI_API_KEY AIMLAPI_API_KEY GITLAB_TOKEN
    OPENCODE_API_KEY CLINE_API_KEY FIREPASS_API_KEY WAFER_SERVERLESS_API_KEY
    XIAOMI_API_KEY XIAOMI_TOKEN_PLAN_AMS_API_KEY XIAOMI_TOKEN_PLAN_CN_API_KEY
    XIAOMI_TOKEN_PLAN_SGP_API_KEY OLLAMA_CLOUD_API_KEY OLLAMA_API_KEY LM_STUDIO_API_KEY
    LLAMA_CPP_API_KEY VLLM_API_KEY YOLO_AUTO_API_KEY CHARM_HYPER_API_KEY HYPER_API_KEY
    SINGULARITYAPI_DEV_API_KEY SINGULARITYAPI_TECH_API_KEY
""".split()
)


class HostedProfileError(ValueError):
    """The worker's environment or mounts do not give a hosted run its one credential source."""


@dataclass(frozen=True)
class HostedProfile:
    """What a run passes to omp: its throwaway agent directory and the session directory."""

    agent_dir: Path
    session_dir: Path


def refuse_ambient_credentials(env: Optional[Mapping[str, str]] = None) -> None:
    """Raise when ``env`` (default ``os.environ``) holds a credential variable omp would use."""
    present = [
        name for name in AMBIENT_CREDENTIAL_ENV if (os.environ if env is None else env).get(name)
    ]
    if present:
        raise HostedProfileError(
            "a hosted worker must not carry credentials in its environment: " + ", ".join(present)
        )


def validate_workspace_models(models: Iterable[str]) -> None:
    """Require one or more stock provider/model IDs from the same workspace login."""
    provider = None
    for model in models:
        if not isinstance(model, str) or len(model) > 256:
            raise HostedProfileError("Invalid workspace model")
        name, _, identifier = model.partition("/")
        if (
            name not in _WORKSPACE_PROVIDERS
            or not _WORKSPACE_MODEL_ID.fullmatch(identifier)
            or (provider is not None and provider != name)
        ):
            raise HostedProfileError("Invalid workspace model")
        provider = name
    if provider is None:
        raise HostedProfileError("Missing workspace model")


def _refuse_provider_credentials(env: Mapping[str, str]) -> None:
    refuse_ambient_credentials(env)
    present = [name for name in GATEWAY_AMBIENT_ENV if env.get(name)]
    if present:
        raise HostedProfileError(
            "a hosted worker must not carry credential or profile variables: " + ", ".join(present)
        )


def validate_workspace_environment(env: Optional[Mapping[str, str]] = None) -> None:
    """Check workspace restrictions even for a disconnected worker without an auth mount."""
    source = os.environ if env is None else env
    if WORKSPACE_PLAN_ENV not in source and WORKSPACE_PLAN_ENV not in os.environ:
        return
    plan = source.get(WORKSPACE_PLAN_ENV, os.environ.get(WORKSPACE_PLAN_ENV))
    if plan not in ("normal", "pro") or os.environ.get(WORKSPACE_PLAN_ENV, plan) != plan:
        raise HostedProfileError("Invalid workspace plan")
    # An explicit profile mapping does not replace the environment inherited by omp.
    for values in (source,) if source is os.environ else (source, os.environ):
        _refuse_provider_credentials(values)
        if (
            any(key in values for key in (MODELS_FILE_ENV, GATEWAY_URL_ENV, GATEWAY_TOKEN_FILE_ENV))
            or any(values.get(key) for key in _ENDPOINT_OVERRIDES)
            or any(key.startswith("PI_PROXY_") and value for key, value in values.items())
        ):
            raise HostedProfileError("Workspace inference forbids endpoint overrides")


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def auth_file_from_env(
    env: Optional[Mapping[str, str]] = None, *, mount: Union[str, Path] = AUTH_MOUNT
) -> Path:
    """The mounted auth file named by ``ANNEALAGE_OMP_AUTH_FILE``, resolved; ``HostedProfileError`` unless it is
    set, absolute, an existing regular file, and (symlinks resolved) inside ``mount``."""
    value = (os.environ if env is None else env).get(AUTH_FILE_ENV, "").strip()
    if not value:
        raise HostedProfileError(
            f"{AUTH_FILE_ENV} is not set; a hosted run has no other credential source"
        )
    path = Path(value)
    if not path.is_absolute():
        raise HostedProfileError(f"{AUTH_FILE_ENV} must be an absolute path")
    if path.name != AUTH_FILE_NAME:
        raise HostedProfileError(f"{AUTH_FILE_ENV} must name {AUTH_FILE_NAME}")
    root = Path(mount).resolve()
    resolved = path.resolve()
    if not _inside(resolved, root):
        raise HostedProfileError(f"{AUTH_FILE_ENV} is outside the omp auth mount {root}")
    if not resolved.is_file():
        raise HostedProfileError(f"{AUTH_FILE_ENV} is not an existing file")
    return resolved


def models_file_from_env(
    env: Optional[Mapping[str, str]] = None,
    *,
    mount: Union[str, Path] = AUTH_MOUNT,
    models_mount: Union[str, Path, None] = None,
) -> Optional[Path]:
    """The mounted ``models.yml`` named by ``ANNEALAGE_OMP_MODELS_FILE``, resolved, or None when unset;
    ``HostedProfileError`` unless it is absolute, named ``models.yml``, an existing regular file and (symlinks
    resolved) inside ``models_mount`` or ``mount``."""
    value = (os.environ if env is None else env).get(MODELS_FILE_ENV, "").strip()
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise HostedProfileError(f"{MODELS_FILE_ENV} must be an absolute path")
    if path.name != MODELS_FILE_NAME:
        raise HostedProfileError(f"{MODELS_FILE_ENV} must name {MODELS_FILE_NAME}")
    resolved = path.resolve()
    roots = [Path(mount).resolve()] + ([Path(models_mount).resolve()] if models_mount else [])
    if not any(_inside(resolved, root) for root in roots):
        raise HostedProfileError(
            f"{MODELS_FILE_ENV} is outside the mounts " + ", ".join(map(str, roots))
        )
    if not resolved.is_file():
        raise HostedProfileError(f"{MODELS_FILE_ENV} is not an existing file")
    return resolved


def usage_dir_from_env(env: Optional[Mapping[str, str]] = None) -> Path:
    """The existing directory named by ``ANNEALAGE_USAGE_DIR``, for omp's ``--session-dir``."""
    value = (os.environ if env is None else env).get(USAGE_DIR_ENV, "").strip()
    if not value:
        raise HostedProfileError(f"{USAGE_DIR_ENV} is not set")
    path = Path(value)
    if not path.is_absolute():
        raise HostedProfileError(f"{USAGE_DIR_ENV} must be an absolute path")
    if not path.is_dir():
        raise HostedProfileError(f"{USAGE_DIR_ENV} is not an existing directory")
    return path.resolve()


def _gateway_config(env: Mapping[str, str]) -> tuple[str, Path]:
    """Validate the gateway inputs without putting the token in the profile."""
    if env.get(AUTH_FILE_ENV, "").strip():
        raise HostedProfileError(f"{AUTH_FILE_ENV} cannot be used with the gateway")
    value = env.get(GATEWAY_URL_ENV, "").strip()
    try:
        url = urlsplit(value)
        valid = (
            value
            and not any(c.isspace() for c in value)
            and url.scheme in ("http", "https")
            and url.hostname
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
            and url.port != 0
        )
    except ValueError:
        valid = False
    if not valid:
        raise HostedProfileError(f"{GATEWAY_URL_ENV} must be an absolute HTTP(S) URL")
    token_value = env.get(GATEWAY_TOKEN_FILE_ENV, "").strip()
    token = Path(token_value)
    if not token_value or not token.is_absolute():
        raise HostedProfileError(f"{GATEWAY_TOKEN_FILE_ENV} must be an absolute file path")
    try:
        contents = token.read_bytes() if token.is_file() else b""
    except (OSError, ValueError) as exc:
        raise HostedProfileError(f"{GATEWAY_TOKEN_FILE_ENV} is not readable") from exc
    if not contents.strip():
        raise HostedProfileError(f"{GATEWAY_TOKEN_FILE_ENV} must name a non-empty file")
    return value, token


def _gateway_models(models: Optional[Path], url: str, token: Path) -> dict:
    try:
        data = yaml.safe_load(models.read_text(encoding="utf-8")) if models else {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise HostedProfileError(f"{MODELS_FILE_ENV} cannot be read as YAML") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("providers", {}), dict):
        raise HostedProfileError(f"{MODELS_FILE_ENV} must contain a providers mapping")
    providers = data.setdefault("providers", {})
    for name in ("anthropic", "openai-codex"):
        source = providers.get(name)
        if source is None:
            source = {}
        if not isinstance(source, dict):
            raise HostedProfileError(f"{MODELS_FILE_ENV}: provider {name} must be a mapping")
        provider = {
            key: source[key] for key in ("api", "compat", "disableStrictTools") if key in source
        }
        if "models" in source:
            if not isinstance(source["models"], list) or any(
                not isinstance(model, dict) for model in source["models"]
            ):
                raise HostedProfileError(
                    f"{MODELS_FILE_ENV}: provider {name} models must be a list"
                )
            provider["models"] = [
                {
                    key: value
                    for key, value in model.items()
                    if key not in ("baseUrl", "headers", "remoteCompaction")
                }
                for model in source["models"]
            ]
        if "modelOverrides" in source:
            overrides = source["modelOverrides"]
            if not isinstance(overrides, dict) or any(
                not isinstance(override, dict) for override in overrides.values()
            ):
                raise HostedProfileError(
                    f"{MODELS_FILE_ENV}: provider {name} modelOverrides must be a mapping"
                )
            provider["modelOverrides"] = {
                model: {
                    key: value
                    for key, value in override.items()
                    if key not in ("headers", "remoteCompaction")
                }
                for model, override in overrides.items()
            }
        provider.update(
            {
                "transport": "pi-native",
                "baseUrl": url,
                "apiKey": f"!cat {shlex.quote(str(token))}",
            }
        )
        providers[name] = provider
    return data


@contextlib.contextmanager
def hosted_profile(
    env: Optional[Mapping[str, str]] = None,
    *,
    mount: Union[str, Path] = AUTH_MOUNT,
    models_mount: Union[str, Path, None] = None,
    parent: Optional[Path] = None,
    prefix: str = "omp-agent-",
) -> Iterator[HostedProfile]:
    """Yield a temporary agent directory and the usage directory; remove it on exit.

    Workspace workers accept only the native auth mount. Otherwise ``models_mount``
    allows an optional models file in a sibling mount, and either gateway input
    selects gateway mode, which requires both.
    """
    source = os.environ if env is None else env
    workspace = WORKSPACE_PLAN_ENV in source or WORKSPACE_PLAN_ENV in os.environ
    gateway = GATEWAY_URL_ENV in source or GATEWAY_TOKEN_FILE_ENV in source
    if workspace:
        validate_workspace_environment(source)
    elif gateway:
        _refuse_provider_credentials(source)
        if source is not os.environ:
            _refuse_provider_credentials(os.environ)
    else:
        refuse_ambient_credentials(source)
    if gateway:
        url, token = _gateway_config(source)
        auth = None
    else:
        auth = auth_file_from_env(source, mount=mount)
    models = models_file_from_env(source, mount=mount, models_mount=models_mount)
    session_dir = usage_dir_from_env(source)
    merged = _gateway_models(models, url, token) if gateway else None
    with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as directory:
        agent_dir = Path(directory)
        if auth is not None:
            (agent_dir / AUTH_FILE_NAME).symlink_to(auth)
        if gateway:
            (agent_dir / MODELS_FILE_NAME).write_text(yaml.safe_dump(merged), encoding="utf-8")
        elif models is not None:
            # Kubernetes replaces the revision behind the mounted name. Only
            # follow that stable name at the root of the trusted models mount.
            if models_mount is not None:
                mounted = Path(models_mount).resolve() / MODELS_FILE_NAME
                if Path(source[MODELS_FILE_ENV].strip()) == mounted:
                    models = mounted
            (agent_dir / MODELS_FILE_NAME).symlink_to(models)
        yield HostedProfile(agent_dir=agent_dir, session_dir=session_dir)
