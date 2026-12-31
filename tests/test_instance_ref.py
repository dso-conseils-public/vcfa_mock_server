"""MOCK_INSTANCE_REF: plusieurs mocks côte à côte, chacun avec ses identifiants et ses noms."""

import json
import os
import subprocess
import sys
import unittest

import httpx

from support import mock_server

# Lu à l'import de app.ids : chaque cas tourne dans un interpréteur neuf.
PROBE = """
import json
from app import ids, vro
from app.fixture_profile import FIXTURE_DESIGNS
print(json.dumps({"org": ids.ORG_ID, "project": ids.project_id(1), "label": ids.label("ACME-Project-01"),
                  "seed": ids.random_seed(42), "design": FIXTURE_DESIGNS[0].name,
                  "workflow": vro.library_workflows()[0][1]}))
"""
DEFAULT_ORG_ID = "b28c204c-80f1-5143-8727-eca7b6c1d607"


def probe(ref=None):
    env = {key: value for key, value in os.environ.items() if key != "MOCK_INSTANCE_REF"}
    # app.vro crée le moteur SQLAlchemy à l'import, sans se connecter.
    env["DATABASE_URL"] = "postgresql+psycopg://probe@127.0.0.1:1/probe"
    if ref is not None:
        env["MOCK_INSTANCE_REF"] = ref
    return subprocess.run([sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, timeout=60)


class InstanceRefTests(unittest.TestCase):
    def test_without_reference_identifiers_are_unchanged(self):
        result = probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        values = json.loads(result.stdout)
        self.assertEqual(values["org"], DEFAULT_ORG_ID)
        self.assertEqual((values["label"], values["seed"], values["design"]),
                         ("ACME-Project-01", 42, "Fixture linux 001"))

    def test_each_reference_gets_its_own_identifiers_names_and_seed(self):
        first, second = (json.loads(probe(ref).stdout) for ref in ("VRA1", "VRA2"))
        for key in ("org", "project", "seed", "workflow"):
            self.assertNotEqual(first[key], second[key], key)
        self.assertNotEqual(first["org"], DEFAULT_ORG_ID)
        for ref, values in (("VRA1", first), ("VRA2", second)):
            for key in ("label", "design", "workflow"):
                self.assertTrue(values[key].startswith(ref + "-"), values[key])

    def test_invalid_reference_stops_the_mock(self):
        for ref in ("bad ref", "-VRA1", "A" * 17):
            result = probe(ref)
            self.assertNotEqual(result.returncode, 0, ref)
            self.assertIn("MOCK_INSTANCE_REF", result.stderr)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is required")
class InstanceRefHttpTests(unittest.TestCase):
    def test_org_id_and_project_names_follow_the_reference(self):
        expected = json.loads(probe("VRA1").stdout)
        with mock_server(MOCK_INSTANCE_REF="VRA1") as base:
            orgs = httpx.get(base + "/csp/gateway/am/api/loggedin/user/orgs").json()
            projects = httpx.get(base + "/iaas/api/projects").json()["content"]
        self.assertEqual(orgs["refLinks"], [f"/csp/gateway/am/api/orgs/{expected['org']}"])
        self.assertTrue(projects)
        self.assertTrue(all(project["name"].startswith("VRA1-") for project in projects))


if __name__ == "__main__":
    unittest.main()
