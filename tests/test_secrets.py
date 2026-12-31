import os
import unittest
from unittest.mock import patch

from app import secrets


class SecretTests(unittest.TestCase):
    def test_database_url_comes_from_environment(self):
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql+psycopg://user:pass@db/mock"}):
            self.assertEqual(secrets.get_database_url(), "postgresql+psycopg://user:pass@db/mock")

    def test_database_url_is_required(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                secrets.get_database_url()

    def test_auth_requires_all_credentials(self):
        env = {
            "MOCK_VRA_USERNAME": "user",
            "MOCK_VRA_PASSWORD": "password",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError):
                secrets.get_auth_credentials()
        env.update(MOCK_VRA_REFRESH_TOKEN="refresh", MOCK_VRA_BEARER_TOKEN="bearer")
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                secrets.get_auth_credentials(),
                {"username": "user", "password": "password",
                 "refresh_token": "refresh", "bearer_token": "bearer"},
            )


if __name__ == "__main__":
    unittest.main()
