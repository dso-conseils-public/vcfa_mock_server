import os

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection


def verify_tenant_identity(connection: Connection, initialize: bool = False) -> None:
    tenant = os.environ.get("APP_TENANT")
    if not tenant:
        return
    if connection.dialect.name != "postgresql":
        raise RuntimeError("Tenant identity requires PostgreSQL")
    if connection.execute(text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("Tenant identity requires the public PostgreSQL schema")

    connection.execute(text("SELECT pg_advisory_xact_lock(734927081)"))
    if not inspect(connection).has_table("tenant_identity", schema="public"):
        if not initialize:
            raise RuntimeError("Database tenant identity is missing; explicit initialization is required")
        has_objects = connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\' "
                "AND n.nspname <> 'information_schema' "
                "AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S'))"
            )
        ).scalar_one()
        if has_objects:
            raise RuntimeError("Cannot initialize tenant identity in a non-empty database")
        connection.execute(
            text(
                "CREATE TABLE public.tenant_identity ("
                "id SMALLINT PRIMARY KEY CHECK (id = 1), "
                "tenant TEXT NOT NULL, application TEXT NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO public.tenant_identity (id, tenant, application) "
                "VALUES (1, :tenant, :application)"
            ),
            {"tenant": tenant, "application": "vcfa_mock_server"},
        )

    identities = connection.execute(
        text("SELECT tenant, application FROM public.tenant_identity")
    ).all()
    if len(identities) != 1 or identities[0] != (tenant, "vcfa_mock_server"):
        raise RuntimeError("Database tenant identity does not match APP_TENANT and application")
