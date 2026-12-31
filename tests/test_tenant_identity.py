import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.tenant_identity import verify_tenant_identity


def test_database_url_comes_from_environment(monkeypatch):
    from app import secrets

    url_value = "postgresql+psycopg://mock:a%20b%3Ac@db.example:5433/mock_data?sslmode=verify-full"
    monkeypatch.setenv("DATABASE_URL", url_value)
    url = make_url(secrets.get_database_url())
    assert (url.host, url.port, url.username, url.password, url.database) == (
        "db.example", 5433, "mock", "a b:c", "mock_data",
    )
    assert url.query == {"sslmode": "verify-full"}


@pytest.fixture
def database():
    admin_url = os.environ.get("TEST_TENANT_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_TENANT_DATABASE_URL is required for isolated PostgreSQL tests")
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    name = "tenant_test_" + uuid4().hex
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    engine = create_engine(make_url(admin_url).set(database=name))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE "{name}"')
        admin.dispose()


def test_identity_requires_initialization_and_rejects_mismatches(database, monkeypatch):
    monkeypatch.setenv("APP_TENANT", "poc")
    with pytest.raises(RuntimeError, match="identity is missing"):
        with database.begin() as connection:
            verify_tenant_identity(connection)
    with database.begin() as connection:
        verify_tenant_identity(connection, initialize=True)
    with database.begin() as connection:
        verify_tenant_identity(connection)
    monkeypatch.setenv("APP_TENANT", "other")
    with pytest.raises(RuntimeError, match="does not match"):
        with database.begin() as connection:
            verify_tenant_identity(connection, initialize=True)
    monkeypatch.setenv("APP_TENANT", "poc")
    with database.begin() as connection:
        connection.execute(text("UPDATE public.tenant_identity SET application = 'oap'"))
    with pytest.raises(RuntimeError, match="does not match"):
        with database.begin() as connection:
            verify_tenant_identity(connection)


def test_existing_database_is_not_adopted(database, monkeypatch):
    monkeypatch.setenv("APP_TENANT", "poc")
    with database.begin() as connection:
        connection.execute(text("CREATE TABLE public.existing_data (id INTEGER)"))
    with pytest.raises(RuntimeError, match="non-empty database"):
        with database.begin() as connection:
            verify_tenant_identity(connection, initialize=True)
    with database.connect() as connection:
        assert not inspect(connection).has_table("tenant_identity", schema="public")
        assert inspect(connection).has_table("existing_data", schema="public")


def test_concurrent_initialization_is_serialized(database, monkeypatch):
    monkeypatch.setenv("APP_TENANT", "poc")

    def initialize():
        with database.begin() as connection:
            verify_tenant_identity(connection, initialize=True)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: initialize(), range(2)))
    with database.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM public.tenant_identity")).scalar_one() == 1


def test_migration_and_startup_refuse_wrong_tenant(database, monkeypatch):
    monkeypatch.setenv("APP_TENANT", "poc")
    monkeypatch.setenv("APP_TENANT_INIT", "true")
    monkeypatch.setenv("DATABASE_URL", database.url.render_as_string(hide_password=False))
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    with database.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    spec = importlib.util.spec_from_file_location(
        "app._tenant_database_startup_test",
        Path(__file__).resolve().parents[1] / "app" / "database.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.engine.dispose()

    monkeypatch.setenv("APP_TENANT", "other")
    with pytest.raises(RuntimeError, match="does not match"):
        command.upgrade(config, "head")
    with pytest.raises(RuntimeError, match="does not match"):
        command.downgrade(config, "base")
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(RuntimeError, match="does not match"):
        spec.loader.exec_module(module)
    with database.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == revision
