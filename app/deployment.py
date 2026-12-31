"""Apply migrations before the mock starts, without importing fixtures."""

import argparse
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.secrets import get_auth_credentials, get_database_url


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("mock.deployment")
    if not os.environ.get("APP_TENANT"):
        raise ValueError("APP_TENANT is required by the deployment initializer")
    engine = None
    try:
        logger.info("Validating mock authentication and database configuration")
        get_auth_credentials()
        engine = create_engine(get_database_url(), connect_args={"connect_timeout": 5})
        deadline = time.monotonic() + args.timeout
        while True:
            try:
                with engine.connect() as connection:
                    connection.execute(text("SELECT 1"))
                break
            except OperationalError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Mock database did not become available before the deadline") from None
                logger.info("Waiting for the mock PostgreSQL database")
                time.sleep(3)
        logger.info("Applying mock migrations")
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root, check=False,
            timeout=args.timeout, env={
                **os.environ, "PGCONNECT_TIMEOUT": "5",
                "PGOPTIONS": os.environ.get("PGOPTIONS", "") + f" -c statement_timeout={args.timeout * 1000}",
            },
        )
        if result.returncode:
            raise RuntimeError(f"Mock migrations failed (exit {result.returncode}); startup blocked")
        logger.info("Mock initialization complete")
    except (SQLAlchemyError, RuntimeError, subprocess.TimeoutExpired) as error:
        logger.error("Initialization failed (%s); inspect the preceding stage", type(error).__name__)
        raise SystemExit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    main()
