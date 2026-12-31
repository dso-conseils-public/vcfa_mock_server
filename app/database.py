from __future__ import annotations

import os

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from .secrets import get_database_url
from .tenant_identity import verify_tenant_identity


engine = create_engine(get_database_url(), pool_pre_ping=True)
if os.environ.get("APP_TENANT"):
    try:
        with engine.begin() as connection:
            verify_tenant_identity(connection)
    except Exception:
        engine.dispose()
        raise
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def check_connection() -> None:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
