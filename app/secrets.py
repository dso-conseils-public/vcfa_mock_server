"""Read application credentials from environment variables only.

No external secret store: the deployment provides DATABASE_URL and the
MOCK_VRA_* credentials as environment variables (Kubernetes Secrets or
local .env).
"""

import os


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    return url


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def get_auth_credentials() -> dict[str, str]:
    return {
        "username": _required("MOCK_VRA_USERNAME"),
        "password": _required("MOCK_VRA_PASSWORD"),
        "refresh_token": _required("MOCK_VRA_REFRESH_TOKEN"),
        "bearer_token": _required("MOCK_VRA_BEARER_TOKEN"),
    }
