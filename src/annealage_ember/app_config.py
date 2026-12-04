"""Validate the independent authentication and execution modes."""


def validate_auth(auth: str) -> None:
    if auth not in ("local", "hosted"):
        raise ValueError("auth must be 'local' or 'hosted'")


def validate_config(auth: str, runtime: str) -> None:
    validate_auth(auth)
    if runtime not in ("resident", "job"):
        raise ValueError("runtime must be 'resident' or 'job'")
    if auth == "local" and runtime == "job":
        raise ValueError("job runtime requires hosted auth")
