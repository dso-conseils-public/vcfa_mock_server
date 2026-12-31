"""Mock lancé dans un interpréteur à part (``app.main`` lie sa base de données à l'import), joignable en HTTP."""

import multiprocessing
import os
import socket
import time
from contextlib import contextmanager
from typing import Dict, Iterator
from unittest.mock import patch
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

DEFAULTS = {"APP_TENANT": "", "MOCK_AUTH_ENABLED": "false", "MOCK_ADMIN_ENABLED": "false",
            "MOCK_SIMULATION_ENABLED": "false", "MOCK_FIXTURE_PROFILE": "small"}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until_ready(url: str, is_alive, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive():
            raise RuntimeError(f"Le processus qui sert {url} s'est arrêté avant d'être prêt")
        try:
            if httpx.get(url, timeout=2).is_success:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    raise TimeoutError(f"{url} ne répond pas après {timeout:g} s")


def _serve(url: str, port: int, env: Dict[str, str]) -> None:
    os.environ.update(env)
    import uvicorn

    with patch("app.secrets.get_database_url", return_value=url):
        from app.main import app
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


@contextmanager
def mock_server(**env: str) -> Iterator[str]:
    """URL d'un mock neuf (schéma PostgreSQL jetable, profil ``small``, authentification et simulation coupées)."""
    schema = "vcfa_server_" + uuid4().hex
    admin = create_engine(os.environ["TEST_DATABASE_URL"])
    with admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    process = None
    try:
        url = make_url(os.environ["TEST_DATABASE_URL"]).update_query_dict(
            {"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
        with patch.dict(os.environ, {"APP_TENANT": ""}), patch("app.secrets.get_database_url", return_value=url):
            command.upgrade(Config("alembic.ini"), "head")
        port = free_port()
        process = multiprocessing.get_context("spawn").Process(
            target=_serve, args=(url, port, {**DEFAULTS, **env}), daemon=True)
        process.start()
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base + "/healthz", process.is_alive)
        yield base
    finally:
        if process is not None:
            process.terminate()
            process.join(15)
            if not process.is_alive():
                process.close()
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()
