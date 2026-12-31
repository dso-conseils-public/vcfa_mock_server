import base64
import copy
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import os
import random
import re
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import bindparam, create_engine, func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url

from app import ids

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
WORKFLOW_ITEM = ids.catalog_item_id("workflow-xaas")
LINUX_ITEM = ids.catalog_item_id("linux-rhel")


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is required")
class HttpContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.dict(os.environ, {
            "MOCK_SIMULATION_ENABLED": "false", "MOCK_FIXTURE_PROFILE": "small",
        }))
        cls.schema = "vcfa_test_" + uuid4().hex
        cls.admin_engine = create_engine(os.environ["TEST_DATABASE_URL"])
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{cls.schema}"'))
        cls.addClassCleanup(cls.cleanup_database)

        url = make_url(os.environ["TEST_DATABASE_URL"]).update_query_dict(
            {"options": f"-csearch_path={cls.schema}"}
        )
        cls.database_url = url.render_as_string(hide_password=False)
        cls.enterClassContext(patch("app.secrets.get_database_url", return_value=cls.database_url))
        command.upgrade(Config("alembic.ini"), "head")
        cls.database = importlib.import_module("app.database")
        cls.main = importlib.import_module("app.main")
        cls.client = TestClient(cls.main.app)
        cls.addClassCleanup(cls.client.close)

    @classmethod
    def cleanup_database(cls):
        if hasattr(cls, "database"):
            cls.database.engine.dispose()
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{cls.schema}" CASCADE'))
        cls.admin_engine.dispose()

    def update_payload(self, model_name, object_id, updates):
        model = getattr(importlib.import_module("app.admin_db_models"), model_name)
        with self.database.SessionLocal.begin() as session:
            row = session.get(model, object_id)
            row.payload = {**row.payload, **updates}

    def test_version_is_base64(self):
        response = self.client.get("/config.json")
        self.assertEqual(response.status_code, 200)
        version = base64.b64decode(response.json()["applicationVersion"]).decode()
        self.assertIn("Aria Automation", version)

    def test_synthetic_catalog_and_lcm_contract(self):
        catalog = self.client.get("/catalog/api/items").json()["content"]
        self.assertEqual(len(catalog), 6)
        self.assertEqual(sum(item["type"]["name"] == "Workflow" for item in catalog), 1)
        self.assertEqual(self.client.get(f"/catalog/api/items/{WORKFLOW_ITEM}").status_code, 200)
        self.assertEqual(self.client.get("/catalog/api/items/missing").status_code, 404)
        with patch.multiple(
            self.main, MOCK_AUTH_ENABLED=True, MOCK_VRA_USERNAME="user", MOCK_VRA_PASSWORD="password"
        ):
            url = "/lcm/lcops/api/environments"
            self.assertEqual(self.client.get(url).status_code, 401)
            authorization = "Basic " + base64.b64encode(b"user:password").decode()
            response = self.client.get(url, headers={"Authorization": authorization})
            environment = response.json()[0]
            self.assertRegex(environment["environmentId"], UUID_PATTERN)
            certificate = self.client.get(
                f"/lcm/lcops/api/v2/environments/{environment['environmentId']}/products/vra/certificates",
                headers={"Authorization": authorization},
            )
            self.assertEqual(certificate.status_code, 200)
            self.assertIn("expiresOn", certificate.json()["validity"])

    def test_authentication_when_enabled(self):
        with patch.multiple(
            self.main,
            MOCK_AUTH_ENABLED=True,
            MOCK_VRA_USERNAME="user",
            MOCK_VRA_PASSWORD="password",
            MOCK_VRA_REFRESH_TOKEN="refresh",
            MOCK_VRA_BEARER_TOKEN="bearer",
        ):
            self.assertEqual(self.client.get("/iaas/api/projects").status_code, 401)
            self.assertEqual(
                self.client.post(
                    "/csp/gateway/am/api/login",
                    json={"username": "user", "password": "wrong"},
                ).status_code,
                401,
            )
            response = self.client.post(
                "/csp/gateway/am/api/login",
                json={"username": "user", "password": "password"},
            )
            self.assertEqual(response.json(), {"refresh_token": "refresh"})
            response = self.client.post(
                "/iaas/api/login", json={"refreshToken": response.json()["refresh_token"]}
            )
            self.assertEqual(response.json(), {"token": "bearer"})
            self.assertEqual(
                self.client.get(
                    "/iaas/api/projects", headers={"Authorization": "Bearer bearer"}
                ).status_code,
                200,
            )

    def test_vcfa_oauth_refresh_contract(self):
        with patch.multiple(
            self.main, MOCK_AUTH_ENABLED=True, MOCK_VCFA_ORGANIZATION="acme",
            MOCK_VCFA_ROTATION_ENABLED=False, MOCK_VRA_REFRESH_TOKEN="refresh",
            MOCK_VRA_BEARER_TOKEN="bearer",
        ):
            url = "/oauth/tenant/acme/token"
            response = self.client.post(url, data={
                "grant_type": "refresh_token", "refresh_token": "refresh",
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {
                "access_token": "bearer", "token_type": "Bearer",
                "expires_in": 3600, "refresh_token": "refresh",
            })
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(self.client.post(url, json={
                "grant_type": "refresh_token", "refresh_token": "refresh",
            }).status_code, 415)
            for token in ("wrong", "é", ""):
                response = self.client.post(url, data={
                    "grant_type": "refresh_token", "refresh_token": token,
                })
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "invalid_grant")
            self.assertEqual(self.client.post(url, data={
                "grant_type": "client_credentials", "refresh_token": "refresh",
            }).json()["error"], "unsupported_grant_type")
            self.assertEqual(self.client.post(url, content=(
                "grant_type=refresh_token&refresh_token=refresh&refresh_token=other"
            ), headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code, 400)
            self.assertEqual(self.client.post("/oauth/tenant/other/token", data={
                "grant_type": "refresh_token", "refresh_token": "refresh",
            }).status_code, 404)

    @unittest.skipUnless(os.environ.get("TEST_VCFA_PACKAGE") == "true", "Requires OAP and the VCFA package")
    def test_vcfa_package_collects_full_inventory(self):
        from pathlib import Path
        from cryptography.fernet import Fernet
        from sqlalchemy.orm import Session
        from instance.core.collection_runtime import execute_import
        from instance.core.integration_catalog import load_integration_models
        from instance.core.integration_packages import IntegrationInstance, LoadedIntegrationPackage
        from instance.integration_packages.vra.models import VraObjectDB
        from instance.src.db.models import (
            ApiCallStatDB, CollectionRunDB, CollectionStageDB, CollectionStateDB, CollectionWorkDB, IntegrationDB,
        )
        from vcfa import collector, oauth, secrets, storage
        from vcfa.models import VcfaObjectDB
        from vcfa.package import PACKAGE

        models = load_integration_models(Path(collector.__file__).resolve().parents[1])
        model = next(item for item in models if item.id == PACKAGE.id)
        reference = next(item for item in load_integration_models() if item.id == "vra")
        self.assertEqual(model.object_types, reference.object_types)
        expected = json.dumps([item.model_dump() for item in reference.default_imports])
        for name in ("mark_deleted_resources", "vro_attributes", "vro_href_id"):
            expected = expected.replace('"vra_' + name + '"', '"vcfa_' + name + '"')
        expected = expected.replace('"source_verified"', '"mock_only"')
        self.assertEqual([item.model_dump() for item in model.default_imports], json.loads(expected))
        loaded = LoadedIntegrationPackage(model=model, package=PACKAGE)
        request_model = importlib.import_module("app.admin_db_models").AdminRequestDB
        with self.database.SessionLocal.begin() as session:
            request = session.scalar(select(request_model).limit(1))
            request_id, original = request.id, copy.deepcopy(request.payload)
            request.payload = {**original, "catalogItemId": WORKFLOW_ITEM}

        def restore_request():
            with self.database.SessionLocal.begin() as session:
                session.get(request_model, request_id).payload = original

        self.addCleanup(restore_request)
        engine = self.database.engine
        for table in (IntegrationDB, ApiCallStatDB, CollectionRunDB, CollectionStageDB,
                      CollectionStateDB, CollectionWorkDB, VraObjectDB):
            table.__table__.create(engine)
        secrets.clear_key_cache()
        self.addCleanup(secrets.clear_key_cache)
        with patch.dict(os.environ, {
            "APP_TENANT": "vcfa-collection-tests", "OAP_DEPLOYMENT_MODE": "mock",
            "OAP_LOCKED_MOCK_URL": "http://testserver",
        }), patch("vcfa.secrets.open_store") as open_store, patch.multiple(
            self.main, MOCK_AUTH_ENABLED=True, MOCK_VCFA_ORGANIZATION="acme",
            MOCK_VCFA_ROTATION_ENABLED=False, MOCK_VRA_REFRESH_TOKEN="test-refresh",
            MOCK_VRA_BEARER_TOKEN="test-bearer",
        ):
            open_store.return_value.get.return_value = {"key": Fernet.generate_key().decode("ascii")}
            storage.initialize_storage(engine)
            instance = IntegrationInstance(id="vcfa-test", name="VCFA test", server="http://testserver")
            with Session(engine) as session, session.begin():
                session.add(IntegrationDB(integration_type="vcfa", **instance.__dict__))
                session.add(VraObjectDB(
                    integration_id=instance.id, object_type="project", external_id="sentinel", data={"name": "untouched"},
                ))
                session.flush()
                storage.save_credentials(
                    session, integration_id=instance.id, organization="acme", refresh_token="test-refresh",
                )

            def get(url, **kwargs):
                return self.client.get(url, headers=kwargs["headers"], follow_redirects=False)

            def post(url, **kwargs):
                return self.client.post(url, data=kwargs["data"], headers=kwargs["headers"], follow_redirects=False)

            definitions = [item for item in model.default_imports if item.object_type]
            with patch.object(collector.requests, "get", side_effect=get), patch.object(
                oauth.requests, "post", side_effect=post,
            ) as token_requests:
                now = datetime.now(timezone.utc)
                for definition in definitions:
                    with self.subTest(collection=definition.name):
                        print(f"VCFA: {definition.name}", flush=True)
                        execute_import(engine, loaded, instance, definition, now=now)
                for definition in definitions:
                    if definition.update or definition.parent_delta:
                        execute_import(engine, loaded, instance, definition, now=now + timedelta(minutes=15))
                self.assertGreaterEqual(token_requests.call_count, len(definitions))
                self.assertTrue(all(
                    call.args[0] == "http://testserver/oauth/tenant/acme/token"
                    for call in token_requests.call_args_list
                ))
            with Session(engine) as session:
                types = set(session.scalars(select(VcfaObjectDB.object_type).distinct()))
                self.assertEqual(types, {item.id for item in model.object_types})
                self.assertEqual(session.scalar(select(func.count()).select_from(VraObjectDB)), 1)
                self.assertEqual(session.scalar(select(VraObjectDB)).data, {"name": "untouched"})
                runs = session.scalars(select(CollectionRunDB)).all()
                self.assertTrue(all(run.status == "SUCCESS" for run in runs))
                self.assertIn("delta", {run.mode for run in runs})
                self.assertEqual(session.scalar(select(func.count()).select_from(CollectionStageDB)), 0)

    def test_vcfa_refresh_rotation_invalidates_the_predecessor_on_use(self):
        with patch.multiple(
            self.main, MOCK_AUTH_ENABLED=True, MOCK_VCFA_ORGANIZATION="acme",
            MOCK_VCFA_ROTATION_ENABLED=True, _vcfa_rotation=self.main.VcfaTokenRotation("refresh-0"),
        ):
            url = "/oauth/tenant/acme/token"

            def exchange(token):
                return self.client.post(url, data={"grant_type": "refresh_token", "refresh_token": token})

            first = exchange("refresh-0").json()["refresh_token"]
            self.assertNotEqual(first, "refresh-0")
            self.assertEqual(exchange("refresh-0").json()["refresh_token"], first)
            second = exchange(first).json()["refresh_token"]
            self.assertNotEqual(second, first)
            self.assertEqual(exchange("refresh-0").json()["error"], "invalid_grant")
            self.assertEqual(exchange(first).json()["refresh_token"], second)
            self.assertEqual(exchange(second).status_code, 200)
            self.assertEqual(exchange(first).json()["error"], "invalid_grant")

    def test_requests_are_unavailable_for_deleted_deployments(self):
        models = importlib.import_module("app.admin_db_models")
        deployment_id = ids.deployment_id(1)
        path = f"/deployment/api/deployments/{deployment_id}/requests"
        with self.database.SessionLocal.begin() as session:
            row = session.get(models.AdminDeploymentDB, deployment_id)
            original = copy.deepcopy(row.payload)
            row.payload = {**original, "deleted": False}
        try:
            self.assertEqual(self.client.get(path).status_code, 200)
            self.update_payload("AdminDeploymentDB", deployment_id, {"deleted": True})
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.get("/deployment/api/deployments/missing/requests").status_code, 404)
        finally:
            with self.database.SessionLocal.begin() as session:
                session.get(models.AdminDeploymentDB, deployment_id).payload = original

    def test_inventory_lists_details_pagination_and_links(self):
        paths = []
        all_catalog = self.client.get("/catalog/api/items").json()
        first = self.client.get("/catalog/api/items?page=0&size=2").json()
        second = self.client.get("/catalog/api/items?page=1&size=2").json()
        self.assertEqual(first["totalElements"], 6)
        self.assertEqual(first["totalPages"], 3)
        self.assertFalse({x["id"] for x in first["content"]} & {x["id"] for x in second["content"]})
        for summary in all_catalog["content"]:
            self.assertNotIn("schema", summary)
            path = f"/catalog/api/items/{summary['id']}"
            paths.append(path)
            item = self.client.get(path).json()
            self.assertIn("schema", item)
            if item["type"]["id"] == "com.vmw.vro.workflow":
                source_path = f"/vco/api/workflows/{item['externalId']}/content"
            else:
                source_path = item["externalId"]
                self.assertTrue(source_path.startswith("/blueprint/api/blueprints/"))
            paths.append(source_path)
            source = self.client.get(source_path)
            self.assertEqual(source.status_code, 200)
            self.assertEqual(source.json()["id"], item["externalId"].rsplit("/", 1)[-1])

        blueprints = self.client.get("/blueprint/api/blueprints?page=0&size=2").json()
        self.assertEqual(blueprints["totalElements"], 5)  # the vRO workflow item uses "inline-blueprint"
        self.assertNotIn("content", blueprints["content"][0])
        tags = self.client.get("/iaas/api/tags?$top=2&$skip=1").json()
        self.assertEqual(tags["totalElements"], 4)
        self.assertEqual(tags["numberOfElements"], 2)
        self.assertTrue(all({"id", "key", "value"} <= tag.keys() for tag in tags["content"]))
        self.assertEqual(self.client.get("/iaas/api/tags?$count=true").status_code, 400)
        workflows = self.client.get("/vco/api/workflows").json()
        self.assertGreater(workflows["total"], 0)
        self.assertEqual(workflows["count"], len(workflows["link"]))
        link = next(
            link for link in workflows["link"]
            if {"name": "id", "value": self.main.vro.WORKFLOW_ID} in link["attributes"]
        )
        self.assertNotIn("workflow-item", link)
        attrs = {entry["name"]: entry["value"] for entry in link["attributes"]}
        detail = self.client.get(f"/vco/api/workflows/{attrs['id']}/content").json()
        self.assertEqual(attrs["name"], detail["display-name"])
        self.assertEqual(detail["input"]["param"][0]["name"], "serviceName")
        self.assertEqual(detail["output"]["param"][0]["type"], "string")
        self.assertIn("script", detail["workflow-item"][0])
        self.assertEqual(self.client.get("/vco/api/workflows?queryCount=true").status_code, 400)
        self.assertEqual(self.client.get("/blueprint/api/blueprints/missing").status_code, 404)
        self.assertEqual(self.client.get("/vco/api/workflows/missing/content").status_code, 404)
        with patch.object(self.main, "MOCK_AUTH_ENABLED", True):
            for path in [
                "/iaas/api/tags", "/blueprint/api/blueprints", "/catalog/api/items",
                "/vco/api/workflows", *paths,
            ]:
                self.assertEqual(self.client.get(path).status_code, 401, path)

    def test_blueprint_and_catalog_date_sort_is_applied_before_pagination(self):
        for path, attribute, field in (
            ("/blueprint/api/blueprints", "_blueprint_summaries", "updatedAt"),
            ("/blueprint/api/blueprints", "_blueprint_summaries", "createdAt"),
            ("/catalog/api/items", "_catalog_summaries", "lastUpdatedAt"),
            ("/catalog/api/items", "_catalog_summaries", "createdAt"),
        ):
            rows = [
                {"id": f"same-{index:03}", field: "2026-01-01T10:00:00Z"}
                for index in reversed(range(201))
            ]
            rows += [
                {"id": "older", field: "2025-01-01T00:00:00Z"},
                {"id": "newer", field: "2026-01-01T12:00:00+01:00"},
            ]
            with self.subTest(path=path, field=field), patch.object(self.main, attribute, rows):
                first = self.client.get(path, params={"sort": f"{field},DESC", "page": 0, "size": 200})
                second = self.client.get(path, params={"sort": f"{field},DESC", "page": 1, "size": 200})
                self.assertEqual((first.status_code, second.status_code), (200, 200))
                listed = [row["id"] for row in first.json()["content"] + second.json()["content"]]
                self.assertEqual(listed, ["newer", *sorted(row["id"] for row in rows[:201]), "older"])
                self.assertEqual(first.json()["totalElements"], 203)
                self.assertEqual(self.client.get(path, params={"sort": f"{field},ASC"}).json()["content"][0]["id"], "older")
                self.assertEqual(self.client.get(path, params={"sort": "unknown,DESC"}).status_code, 400)
                self.assertEqual(self.client.get(path).json()["content"][0]["id"], rows[0]["id"])
            with self.subTest(path=path, field=field, fixtures=True):
                self.assertEqual(self.client.get(path, params={"sort": f"{field},DESC"}).status_code, 200)

    def test_invalid_auth_switch_is_rejected(self):
        with self.assertRaises(ValueError):
            self.main._as_bool("tru")

    def test_admin_requires_explicit_activation(self):
        body = {"count": 1}
        with patch.object(self.main, "MOCK_ADMIN_ENABLED", False):
            response = self.client.post(
                "/mock/admin/projects/simulate",
                json=body,
            )
            self.assertEqual(response.status_code, 403)
        with patch.multiple(self.main, MOCK_ADMIN_ENABLED=True, MOCK_AUTH_ENABLED=True):
            self.assertEqual(
                self.client.post(
                    "/mock/admin/projects/simulate",
                    json=body,
                ).status_code,
                200,
            )

    def test_admin_can_be_enabled_without_token_or_admin_secret(self):
        env = os.environ.copy()
        env.update({
            "APP_TENANT": "",
            "MOCK_AUTH_ENABLED": "false",
            "MOCK_ADMIN_ENABLED": "true",
            "VCFA_TEST_URL": self.database_url,
        })
        script = """
import os
from unittest.mock import patch
from fastapi.testclient import TestClient

with patch('app.secrets.get_database_url', return_value=os.environ['VCFA_TEST_URL']):
    import app.main as server
    with TestClient(server.app) as client, \\
         patch.object(server.store, 'simulate_create_projects', return_value=['project']), \\
         patch.object(server.store, 'simulate_create', return_value=['deployment']), \\
         patch.object(server.store, 'simulate_update', return_value=['deployment']), \\
         patch.object(server.store, 'reset'):
        endpoints = [
            ('post', '/mock/admin/projects/simulate', {'json': {'count': 1}}),
            ('post', '/mock/admin/seed', {'json': {'count': 1}}),
            ('post', '/mock/admin/simulate', {'json': {'action': 'update', 'count': 1}}),
            ('delete', '/mock/admin/reset', {}),
        ]
        for method, path, kwargs in endpoints:
            assert getattr(client, method)(path, **kwargs).status_code == 200
            operation = client.get('/openapi.json').json()['paths'][path][method]
            assert not any(p['name'].lower() == 'authorization' for p in operation.get('parameters', []))
        server.MOCK_ADMIN_ENABLED = False
        for method, path, kwargs in endpoints:
            assert getattr(client, method)(path, **kwargs).status_code == 403
"""
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_vro_categories_and_configuration_are_linked(self):
        response = self.client.get(
            "/vco/api/categories",
            params={"categoryType": "ConfigurationElementCategory", "isRoot": "true"},
        )
        self.assertEqual(response.status_code, 200)
        roots = response.json()
        self.assertEqual(roots["total"], len(roots["link"]))
        root = {
            entry["name"]: entry["value"] for entry in roots["link"][0]["attributes"]
        }
        self.assertEqual(root["name"], "acme")
        category = self.client.get(f"/vco/api/categories/{root['id']}").json()
        child = next(
            relation for relation in category["relations"]["link"]
            if any(attr["name"] == "name" and attr["value"] == "External Services"
                   for attr in relation["attributes"])
        )
        child_id = next(attr["value"] for attr in child["attributes"] if attr["name"] == "id")
        child_category = self.client.get(f"/vco/api/categories/{child_id}").json()
        self.assertEqual(child_category["path-ids"], [root["id"], child_id])
        compute = next(
            relation for relation in child_category["relations"]["link"]
            if relation["rel"] == "down"
        )
        compute_id = next(attr["value"] for attr in compute["attributes"] if attr["name"] == "id")
        compute_category = self.client.get(f"/vco/api/categories/{compute_id}").json()
        config_link = next(
            relation for relation in compute_category["relations"]["link"]
            if relation["rel"] == "down"
        )
        config_id = next(attr["value"] for attr in config_link["attributes"] if attr["name"] == "id")
        configuration = self.client.get(f"/vco/api/configurations/{config_id}").json()
        self.assertEqual(configuration["category-id"], compute_id)
        self.assertTrue(configuration["attributes"])
        self.assertEqual(self.client.get("/vco/api/categories/unknown").status_code, 404)
        self.assertEqual(self.client.get("/vco/api/configurations/unknown").status_code, 404)
        with patch.object(self.main, "MOCK_AUTH_ENABLED", True):
            self.assertEqual(self.client.get("/vco/api/categories").status_code, 401)

    def test_vro_action_returns_synthetic_json_and_rejects_unknown(self):
        url = "/vco/api/actions/fr.acme.library.resources/getJsonContent/executions"
        body = {"parameters": [
            {"name": name, "type": "string", "scope": "local", "value": {"string": {"value": value}}}
            for name, value in {
                "categoryPath": "acme/Services Externes/DBAAS Postgres/JSON",
                "fileName": "acmeDBpg-postgresEntry_data.json",
            }.items()
        ]}
        response = self.client.post(url, json=body)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "string")
        self.assertTrue(json.loads(data["value"]["string"]["value"]))
        self.assertTrue(data["execution-id"])
        body["parameters"][1]["value"]["string"]["value"] = "unknown.json"
        self.assertEqual(self.client.post(url, json=body).status_code, 404)
        self.assertEqual(self.client.post(url, json={"parameters": []}).status_code, 400)

    def test_vro_changes_evolve_objects_and_are_journaled(self):
        vro, changes = self.main.vro, self.main.vro_changes
        generator = importlib.import_module("app.vro_generator")
        library = next(item for item in vro.list_objects("workflow") if not item["_catalog"])
        category = self.client.get(f"/vco/api/categories/{library['_category-id']}").json()
        self.assertIn(f"/vco/api/workflows/{library['id']}/",
                      [link.get("href") for link in category["relations"]["link"]])
        url = "/mock/admin/vro/changes"
        with patch.object(self.main, "MOCK_ADMIN_ENABLED", False):
            self.assertEqual(self.client.post(url, json={"count": 1}).status_code, 403)
        with patch.object(self.main, "MOCK_ADMIN_ENABLED", True):
            for kind in changes.KINDS:
                body = self.client.post(url, json={"count": 6, "kind": kind}).json()
                self.assertEqual((body["applied"], len(body["changes"])), (6, 6), kind)
            self.assertEqual(self.client.post(url, json={"count": 0}).status_code, 422)
            journal = self.client.get(url, params={"limit": 24}).json()["changes"]
            report = self.client.get("/mock/admin/vro/workflows").json()
        sequences = [entry["sequence"] for entry in journal]
        self.assertEqual(sequences, sorted(sequences, reverse=True))
        self.assertEqual(len(journal), 24)

        uuid, hex32 = re.compile(UUID_PATTERN), re.compile(r"^[0-9a-f]{32}$")
        latest = {}
        for entry in journal:
            latest.setdefault(entry["objectId"], entry)
        details = {
            "workflow": ("/vco/api/workflows/{}/content", "workflow"),
            "action": ("/vco/api/actions/{}", "action-definition"),
            "resource": ("/vco/api/resources/{}", "resource"),
            "category": ("/vco/api/categories/{}", "category"),
        }
        for identity, entry in latest.items():
            path, kind = details[entry["objectKind"]]
            self.assertRegex(identity, hex32 if kind == "category" else uuid, entry)
            response = self.client.get(path.format(identity),
                                       headers={"Accept": "application/vnd.o11n.resource.metadata+json"})
            if entry["operation"] == "suppression":
                self.assertEqual(response.status_code, 404, entry)
                continue
            self.assertEqual(response.status_code, 200, entry)
            if entry["versionAfter"]:
                self.assertEqual(response.json()["version"], entry["versionAfter"], entry)
            if kind == "workflow":
                self.assertEqual(generator.check_workflow(vro.get_object("workflow", identity)), [], entry)

        workflows = vro.list_objects("workflow")
        self.assertEqual(report["total"], len(workflows))
        self.assertEqual(sum(report["levels"].values()), len(workflows))
        with patch.object(self.main.vro_runs, "ENABLED", False):  # the simulator adds its own `sim-*` workflows
            listed = {link["href"] for link in self.client.get("/vco/api/workflows").json()["link"]}
        self.assertEqual(len(listed), len(workflows))
        generated = [vro.list_objects(kind) for kind in ("workflow", "action-definition", "resource", "category")]
        emails = re.findall(r"[\w.+-]+@[\w.-]+", json.dumps(generated))
        self.assertTrue(all(email.endswith("@acme.fr") for email in emails), emails)

        entries = changes.apply_changes(30, "workflow", rng=random.Random(11))
        self.assertTrue(any(entry["structural"] and entry["metricsBefore"] != entry["metricsAfter"]
                            for entry in entries if entry["operation"] == "modification"))

    def test_vro_tick_changes_objects_and_deleted_seed_is_not_recreated(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data.update({"vro_change_interval_seconds": 50, "vro_changes_per_event": 2})
        config = config_module.SimulationConfig.model_validate(data)
        vro, changes = self.main.vro, self.main.vro_changes
        now = datetime.now(timezone.utc)
        with self.database.SessionLocal.begin() as session:
            scheduler = session.get(models.SimulationStateDB, "scheduler")
            if scheduler:
                scheduler.next_event_at = now + timedelta(days=1)
            state = session.get(models.SimulationStateDB, "vro")
            if state is None:
                session.add(models.SimulationStateDB(id="vro", next_event_at=now))
            else:
                state.next_event_at = now
        before = changes.list_changes(1)
        simulation.tick(config, now)
        simulation.tick(config, now + timedelta(seconds=10))
        after = changes.list_changes(3)
        last = before[0]["sequence"] if before else 0
        self.assertEqual([entry["sequence"] for entry in after if entry["sequence"] > last], [last + 2, last + 1])
        with self.database.SessionLocal() as session:
            state = session.get(models.SimulationStateDB, "vro")
            self.assertEqual(state.next_event_at, now + timedelta(seconds=50))

        seeded = next(item for item in vro.list_objects("workflow") if item["_generated"] and not item["_catalog"])
        with self.database.SessionLocal.begin() as session:
            session.get(models.VroObjectDB, seeded["id"]).kind = vro.DELETED
        with self.database.SessionLocal.begin() as session:
            vro.initialize_vro_objects(session, self.main.store.fixture_profile)
        self.assertIsNone(vro.get_object("workflow", seeded["id"]))
        self.assertEqual(self.client.get(f"/vco/api/workflows/{seeded['id']}/content").status_code, 404)

    def test_platform_configuration_matches_oap_contracts(self):
        sources = self.client.get("/catalog/api/admin/sources", params={"$top": 1, "$skip": 0}).json()
        self.assertEqual((sources["totalElements"], len(sources["content"])), (2, 1))
        catalog = {item["id"]: item for item in self.client.get("/catalog/api/items").json()["content"]}
        all_sources = self.client.get("/catalog/api/admin/sources").json()["content"]
        self.assertEqual(sum(source["itemsFound"] for source in all_sources), len(catalog))
        entitlements = self.client.get("/catalog/api/admin/entitlements", params={"projectId": ids.project_id(1)}).json()
        self.assertEqual({item["definition"]["id"] for item in entitlements}, {source["id"] for source in all_sources})
        shared = self.client.get("/catalog/api/admin/entitlements", params={"projectId": ids.project_id(2)}).json()
        self.assertEqual(
            {(item["definition"]["type"], item["definition"]["id"]) for item in shared},
            {("CatalogSourceIdentifier", catalog[LINUX_ITEM]["sourceId"]), ("CatalogItemIdentifier", WORKFLOW_ITEM)},
        )
        self.assertEqual(self.client.get("/catalog/api/admin/entitlements", params={"projectId": "unknown"}).json(), [])
        self.assertEqual(self.client.get("/catalog/api/admin/entitlements").status_code, 400)

        workflow = self.client.get(f"/catalog/api/items/{WORKFLOW_ITEM}").json()
        form = self.client.get(f"/form-service/api/forms/{workflow['formId']}", params={"formFormat": "JSON"}).json()
        self.assertEqual((form["sourceId"], form["providerRef"]), (workflow["id"], workflow["externalId"]))
        self.assertIn("layout", json.loads(form["form"]))
        fetch = "/form-service/api/forms/fetchBySourceAndType"
        params = {"sourceType": "com.vmw.blueprint", "sourceId": LINUX_ITEM, "formType": "requestForm", "formFormat": "JSON"}
        self.assertEqual(self.client.get(fetch, params=params).json()["sourceId"], LINUX_ITEM)
        self.assertEqual(self.client.get(fetch, params={**params, "sourceId": "unknown"}).status_code, 404)

        packages = self.client.get("/vco/api/packages").json()
        name = packages["link"][0]["href"].rstrip("/").rsplit("/", 1)[-1]
        self.assertEqual(packages["total"], len(packages["link"]))
        self.assertEqual(self.client.get(f"/vco/api/packages/{name}").json()["name"], name)
        resources = self.client.get("/vco/api/resources").json()["link"]
        values = {action["fileName"]: action["value"] for action in self.main.vro.list_objects("action")}
        resource_id = next(item["id"] for item in self.main.vro.list_objects("resource") if item["name"] in values)
        self.assertIn(resource_id, [link["href"].rstrip("/").rsplit("/", 1)[-1] for link in resources])
        url = f"/vco/api/resources/{resource_id}"
        metadata = self.client.get(url, headers={"Accept": "application/vnd.o11n.resource.metadata+json"}).json()
        self.assertEqual((metadata["id"], metadata["status"]), (resource_id, 1))
        self.assertEqual(json.loads(self.client.get(url).text), json.loads(values[metadata["name"]]))
        category = self.client.get(f"/vco/api/categories/{metadata['category-id']}").json()
        self.assertIn(resource_id, [link.get("href", "").rstrip("/").rsplit("/", 1)[-1] for link in category["relations"]["link"]])
        tasks = self.client.get("/vco/api/tasks").json()["relations"]["link"]
        self.assertEqual([link["rel"] for link in tasks].count("add"), 1)
        task = next(link for link in tasks if link["rel"] == "down")
        self.assertEqual(self.client.get(task["href"].rstrip("/")).json()["name"], task["name"])
        actions = self.client.get("/vco/api/actions").json()
        action_id = next(item["value"] for item in actions["link"][0]["attributes"] if item["name"] == "id")
        self.assertEqual(self.client.get(f"/vco/api/actions/{action_id}").json()["id"], action_id)
        configurations = self.client.get("/vco/api/configurations").json()
        self.assertEqual(configurations["total"], len(self.main.vro.list_objects("configuration")))

        ranges = self.client.get("/iaas/api/network-ip-ranges").json()["content"]
        detail = self.client.get(f"/iaas/api/network-ip-ranges/{ranges[0]['id']}").json()
        self.assertEqual(detail["numberOfAllocatedIPs"] + detail["numberOfAvailableIPs"], detail["totalNumberOfIPs"])
        policies = self.client.get("/policy/api/policies", params={"computeStats": "true", "size": 2})
        self.assertEqual((policies.json()["totalPages"], len(policies.json()["content"])), (2, 2))
        self.assertNotIn("statistics", self.client.get(f"/policy/api/policies/{policies.json()['content'][0]['id']}").json())
        with patch.object(self.main, "MOCK_AUTH_ENABLED", True):
            self.assertEqual(self.client.get("/vco/api/packages").status_code, 401)
            self.assertEqual(self.client.get("/iaas/api/naming").status_code, 401)

    def test_project_zones_reference_existing_zones(self):
        projects = self.client.get("/iaas/api/projects").json()["content"]
        zones = self.client.get("/iaas/api/zones").json()["content"]
        zone_ids = {zone["id"] for zone in zones}
        project_zone_ids = {
            allocation["zoneId"]
            for project in projects
            for allocation in project.get("zones", [])
        }
        self.assertTrue(project_zone_ids)
        self.assertLessEqual(project_zone_ids, zone_ids)

    def test_identifiers_follow_vra_and_vro_source_formats(self):
        uuid = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        vra = re.compile("|".join((
            uuid, f"{uuid}-{uuid}", "[0-9a-f]{40}", ids.INLINE_BLUEPRINT, "sub_[0-9]{13}",
            "Datacenter:datacenter-[0-9]+", "DistributedVirtualPortgroup:dvportgroup-[0-9]+",
            "VmwareDistributedVirtualSwitch:dvs-[0-9]+", f"/blueprint/api/blueprints/{uuid}",
        )))
        # Business values, user names or topic names whose key ends with "Id" in the real exports.
        not_identifiers = {
            "type", "teamId", "appId", "actionId", "typeId", "providerId", "dcId",
            "eventTopicId", "ownerId", "subscriberId",
        }
        failures = set()

        def walk(value, path):
            if isinstance(value, list):
                for item in value:
                    walk(item, path)
            elif isinstance(value, dict):
                for key, item in value.items():
                    if key in not_identifiers or key.startswith("ACME."):
                        continue
                    if key == "id" or key.endswith(("Id", "Ids")):
                        for single in item if isinstance(item, list) else [item]:
                            if isinstance(single, str) and single and not vra.fullmatch(single):
                                failures.add(f"{path}.{key}={single}")
                    walk(item, f"{path}.{key}")

        for path in (
            "/deployment/api/deployments?expand=resources,lastRequest", "/deployment/api/resources",
            f"/deployment/api/deployments/{ids.deployment_id(1)}/requests", "/catalog/api/items",
            "/catalog/api/admin/sources", "/blueprint/api/blueprints", "/iaas/api/projects",
            "/iaas/api/cloud-accounts", "/iaas/api/regions", "/iaas/api/zones", "/iaas/api/tags",
            "/iaas/api/integrations", "/iaas/api/image-profiles", "/iaas/api/flavor-profiles",
            "/iaas/api/storage-profiles", "/iaas/api/network-profiles", "/iaas/api/networks",
            "/iaas/api/network-domains", "/iaas/api/security-groups", "/iaas/api/network-ip-ranges",
            "/event-broker/api/subscriptions", "/policy/api/policies", "/blueprint/api/blueprint-requests",
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            walk(response.json()["content"], path)
        self.assertEqual(sorted(failures), [])

        def link_ids(path):
            body = self.client.get(path).json()
            return [
                next(attr["value"] for attr in link["attributes"] if attr["name"] == "id")
                for link in body["link"]
            ]

        hex32 = re.compile("[0-9a-f]{32}")
        for path, pattern in (
            ("/vco/api/workflows", UUID_PATTERN), ("/vco/api/actions", UUID_PATTERN),
            ("/vco/api/configurations", UUID_PATTERN), ("/vco/api/categories", hex32.pattern),
        ):
            for value in link_ids(path):
                self.assertRegex(value, f"^(?:{pattern})$", path)
        for path, key in (("/vco/api/packages", "href"), ("/vco/api/tasks", "href")):
            body = self.client.get(path).json()
            links = body.get("link") or body["relations"]["link"]
            for link in links:
                if link["rel"] == "down":
                    self.assertRegex(self.client.get(link[key].rstrip("/")).json()["id"], hex32, path)
        for link in self.client.get("/vco/api/resources").json()["link"]:
            metadata = self.client.get(
                link["href"].rstrip("/"), headers={"Accept": "application/vnd.o11n.resource.metadata+json"}
            ).json()
            self.assertRegex(metadata["id"], UUID_PATTERN)
            self.assertRegex(metadata["category-id"], hex32)

    def test_synthetic_data_uses_anonymous_addresses_and_valid_accounts(self):
        projects = self.client.get("/iaas/api/projects").json()["content"]
        accounts = self.client.get("/iaas/api/cloud-accounts").json()["content"]
        self.assertTrue(projects)
        self.assertTrue(accounts)
        for account in accounts:
            self.assertRegex(
                account["cloudAccountProperties"]["hostName"],
                r"^host-[0-9a-f]{16}\.acme\.fr$",
            )
        deployment_id = self.main.store.simulate_create(count=1)[0]
        deployment = self.main.store.get_deployment(deployment_id)
        resource_ids = {resource["id"] for resource in deployment["resources"]}
        resources = [resource for resource in self.main.store.list_resources()
                     if resource["id"] in resource_ids]
        self.assertTrue(resources)
        self.assertTrue(all(
            resource["properties"]["account"] in {account["name"] for account in accounts}
            for resource in resources
        ))
        data = {
            "projects": projects,
            "deployment": deployment,
            "resources": resources,
            "vro": [self.main.vro.list_objects(kind)
                    for kind in ("category", "configuration", "action")],
        }
        emails = re.findall(r"[\w.+-]+@[\w.-]+", json.dumps(data))
        self.assertTrue(emails)
        self.assertTrue(all(email.endswith("@acme.fr") for email in emails))

    def test_deployments_filter_deleted_and_updated_date(self):
        store = self.main.store
        self.assertGreaterEqual(len(store.deployments), 2)
        items = store.list_deployments()
        self.update_payload("AdminDeploymentDB", items[0]["id"], {
            "deleted": False, "lastUpdatedAt": "2026-01-01T10:00:00Z"
        })
        self.update_payload("AdminDeploymentDB", items[1]["id"], {
            "deleted": True, "lastUpdatedAt": "2026-01-02T10:00:00Z"
        })

        active = self.client.get("/deployment/api/deployments").json()["content"]
        self.assertIn(items[0]["id"], [item["id"] for item in active])
        self.assertNotIn(items[1]["id"], [item["id"] for item in active])

        deleted = self.client.get(
            "/deployment/api/deployments",
            params={"deleted": "true", "lastUpdatedAt": "[2026-01-02T10:00:00Z,]"},
        ).json()["content"]
        self.assertIn(items[1]["id"], [item["id"] for item in deleted])

    def test_deployments_created_and_modified_intervals_select_different_objects(self):
        items = self.main.store.list_deployments()[:2]
        self.assertEqual(len(items), 2)
        try:
            self.update_payload("AdminDeploymentDB", items[0]["id"], {
                "deleted": False, "createdAt": "2026-01-01T10:00:00Z",
                "lastUpdatedAt": "2026-01-02T10:00:00Z",
            })
            self.update_payload("AdminDeploymentDB", items[1]["id"], {
                "deleted": False, "createdAt": "2026-01-02T10:00:00Z",
                "lastUpdatedAt": "2026-01-02T10:00:00Z",
            })
            interval = "[2026-01-02T10:00:00.000Z,2026-01-02T10:00:00.000Z]"
            created = self.client.get("/deployment/api/deployments", params={"createdAt": interval})
            modified = self.client.get("/deployment/api/deployments", params={"lastUpdatedAt": interval})
            self.assertEqual(created.status_code, 200)
            self.assertEqual(modified.status_code, 200)
            created_ids = {row["id"] for row in created.json()["content"]}
            modified_ids = {row["id"] for row in modified.json()["content"]}
            self.assertIn(items[1]["id"], created_ids)
            self.assertNotIn(items[0]["id"], created_ids)
            self.assertTrue({row["id"] for row in items} <= modified_ids)
            combined = self.client.get("/deployment/api/deployments", params={
                "createdAt": interval, "lastUpdatedAt": "[2026-01-03T00:00:00.000Z,]",
            })
            self.assertEqual(combined.status_code, 200)
            self.assertFalse({row["id"] for row in items} & {
                row["id"] for row in combined.json()["content"]
            })
            self.assertEqual(self.client.get(
                "/deployment/api/deployments", params={"createdAt": "invalid"},
            ).status_code, 400)
        finally:
            for item in items:
                self.update_payload("AdminDeploymentDB", item["id"], item)

    def test_lists_use_vra_creation_date_sort(self):
        items = self.main.store.list_deployments(deleted=False)[:4]
        self.assertEqual(len(items), 4)
        dates = ["2026-02-03T10:00:00.000Z", "2026-02-01T10:00:00.000Z", "2026-02-02T10:00:00.000Z"]
        window = {"createdAt": "[2026-02-01T00:00:00.000Z,2026-02-28T00:00:00.000Z]"}

        def ids(**params):
            response = self.client.get("/deployment/api/deployments", params={**window, **params})
            self.assertEqual(response.status_code, 200)
            return [row["id"] for row in response.json()["content"]]

        try:
            for item, created in zip(items, dates):
                self.update_payload("AdminDeploymentDB", item["id"], {"deleted": False, "createdAt": created})
            first, second, third = items[1]["id"], items[2]["id"], items[0]["id"]
            self.assertEqual(ids(), [third, second, first])
            self.assertEqual(ids(sort="createdAt,ASC"), [first, second, third])
            self.assertEqual(ids(sort="createdAt"), [first, second, third])
            # A later creation lands after the pages already read in ascending order.
            self.update_payload("AdminDeploymentDB", items[3]["id"], {
                "deleted": False, "createdAt": "2026-02-04T10:00:00.000Z",
            })
            self.assertEqual(ids(sort="createdAt,ASC"), [first, second, third, items[3]["id"]])
            self.update_payload("AdminDeploymentDB", items[2]["id"], {"createdAt": dates[1]})
            tied = sorted([first, second])
            self.assertEqual(ids(sort="createdAt,ASC")[:2], tied)
            self.assertEqual(ids(sort="createdAt,DESC")[-2:], tied)
            for path in ("/deployment/api/deployments", "/deployment/api/resources",
                         f"/deployment/api/deployments/{first}/requests"):
                self.assertEqual(self.client.get(path, params={"sort": "owner,ASC"}).status_code, 400)
            resources = self.client.get("/deployment/api/resources", params={"sort": "createdAt,ASC"})
            self.assertEqual(resources.status_code, 200)
            created = [row["createdAt"] for row in resources.json()["content"]]
            self.assertEqual(created, sorted(created, key=lambda value: datetime.fromisoformat(
                value.replace("Z", "+00:00"))))
        finally:
            for item in items:
                self.update_payload("AdminDeploymentDB", item["id"], item)

    def test_resource_filter_and_invalid_range(self):
        store = self.main.store
        resource = store.list_resources()[0]
        self.update_payload("AdminResourceDB", resource["id"], {
            "syncStatus": "MISSING", "createdAt": "2026-01-02T10:00:00Z"
        })
        response = self.client.get(
            "/deployment/api/resources",
            params={"syncStatus": "MISSING", "createdAt": "[2026-01-02T10:00:00Z,]"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(resource["id"], [item["id"] for item in response.json()["content"]])
        response = self.client.get(
            "/deployment/api/resources", params={"createdAt": "not-a-range"}
        )
        self.assertEqual(response.status_code, 400)

    def test_explicit_null_deleted_does_not_infer_deleted_from_status(self):
        store = self.main.store
        deployment = store.list_deployments()[0]
        self.update_payload("AdminDeploymentDB", deployment["id"], {
            "deleted": None, "status": "DELETE_SUCCESSFUL",
        })
        try:
            response = self.client.get("/deployment/api/deployments", params={"deleted": "false"})
            self.assertEqual(response.status_code, 200)
            self.assertIn(deployment["id"], [item["id"] for item in response.json()["content"]])
        finally:
            self.update_payload("AdminDeploymentDB", deployment["id"], {
                "deleted": deployment["deleted"], "status": deployment["status"],
            })

    def test_deployment_resource_expansion_returns_properties(self):
        response = self.client.get(
            "/deployment/api/deployments",
            params=[("expand", "project"), ("expand", "resources,lastRequest")],
        )
        self.assertEqual(response.status_code, 200)
        deployments = response.json()["content"]
        self.assertTrue(deployments)
        deployment = next(item for item in deployments if item["resources"])
        self.assertIn("project", deployment)
        self.assertIn("lastRequest", deployment)
        resource = deployment["resources"][0]
        self.assertIn("properties", resource)
        self.assertEqual(
            resource["properties"],
            self.client.get(f"/deployment/api/resources/{resource['id']}").json()["properties"],
        )

        plain = self.client.get("/deployment/api/deployments").json()["content"]
        self.assertTrue(plain)
        self.assertNotIn("resources", plain[0])
        self.assertNotIn("project", plain[0])

    def test_inprogress_request_expansion_matches_vm(self):
        dep_response = self.client.get(
            "/deployment/api/deployments", params={"expand": "inprogressRequests"}
        )
        deployments = dep_response.json()["content"]
        pending = next(item for item in deployments if item["status"] == "CREATE_INPROGRESS")
        requests = pending["inprogressRequests"]
        self.assertEqual(requests["count"], 1)
        request = requests["items"][0]
        self.assertEqual(request["status"], "INPROGRESS")
        response = self.client.get(
            "/deployment/api/resources",
            params=[("expand", "deployment,currentRequest"), ("expand", "inprogressRequests")],
        )
        resources = response.json()["content"]
        vm = next(item for item in resources if item["id"] in request["resourceIds"])
        self.assertEqual(vm["deployment"]["id"], pending["id"])
        self.assertEqual(vm["currentRequest"]["id"], request["id"])
        self.assertEqual(vm["inprogressRequests"]["items"][0]["id"], request["id"])
        plain = self.client.get("/deployment/api/resources").json()["content"]
        self.assertNotIn("deployment", plain[0])
        self.assertNotIn("currentRequest", plain[0])

    def test_expanded_deployment_pagination_and_unsupported_field(self):
        first = self.client.get(
            "/deployment/api/deployments", params={"size": 1, "expand": "resources"}
        ).json()
        second = self.client.get(
            "/deployment/api/deployments", params={"size": 1, "page": 1, "expand": "resources"}
        ).json()
        self.assertGreater(first["totalElements"], 1)
        self.assertEqual(first["totalElements"], second["totalElements"])
        self.assertNotEqual(first["content"][0]["id"], second["content"][0]["id"])
        self.assertIn("properties", second["content"][0]["resources"][0])
        self.assertEqual(
            self.client.get(
                "/deployment/api/deployments", params={"expand": "metadata"}
            ).status_code,
            400,
        )

    def test_expansion_fails_if_referenced_resource_is_missing(self):
        store = self.main.store
        deployment = store.list_deployments(deleted=False)[0]
        resource_id = deployment["resources"][0]["id"]
        model = importlib.import_module("app.admin_db_models").AdminResourceDB
        with self.database.SessionLocal.begin() as session:
            row = session.get(model, resource_id)
            payload = copy.deepcopy(row.payload)
            session.delete(row)
        try:
            response = self.client.get(
                "/deployment/api/deployments", params={"expand": "resources"}
            )
        finally:
            with self.database.SessionLocal.begin() as session:
                session.add(model(id=resource_id, payload=payload))
        self.assertEqual(response.status_code, 500)

    def test_sync_status_accepts_multiple_values(self):
        response = self.client.get(
            "/deployment/api/resources", params={"syncStatus": "MISSING,STALE"}
        )
        self.assertEqual(response.status_code, 200)
        statuses = {item["syncStatus"] for item in response.json()["content"]}
        self.assertEqual(statuses, {"MISSING", "STALE"})
        self.assertEqual(
            self.client.get(
                "/deployment/api/resources", params={"syncStatus": "MISSING,UNKNOWN"}
            ).status_code,
            400,
        )

    def test_failed_write_does_not_change_visible_state(self):
        store = self.main.store
        store.api_snapshot()
        before = copy.deepcopy((store.deployments, store.resources, store.requests))
        with patch.object(store, "save", side_effect=RuntimeError("database unavailable")):
            with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                store.simulate_create()
        self.assertEqual((store.deployments, store.resources, store.requests), before)

    def test_partial_database_write_is_rolled_back(self):
        store = self.main.store
        store.api_snapshot()
        before = copy.deepcopy((store.deployments, store.resources, store.requests))
        original = store._sync_payload_table
        calls = 0

        def fail_after_first_table(session, model, records):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated database failure")
            return original(session, model, records)

        with patch.object(store, "_sync_payload_table", side_effect=fail_after_first_table):
            with self.assertRaisesRegex(RuntimeError, "simulated database failure"):
                store.simulate_create()
        self.assertEqual((store.deployments, store.resources, store.requests), before)
        reloaded = importlib.import_module("app.store").VraStore()
        self.assertEqual(set(reloaded.deployments), set(before[0]))
        self.assertEqual(set(reloaded.resources), set(before[1]))
        self.assertEqual(set(reloaded.requests), set(before[2]))

    def test_parallel_creations_are_persisted(self):
        store = self.main.store
        with ThreadPoolExecutor(max_workers=4) as executor:
            ids = list(executor.map(lambda _: store.simulate_create()[0], range(8)))
        self.assertEqual(len(set(ids)), len(ids))
        reloaded = importlib.import_module("app.store").VraStore()
        self.assertTrue(set(ids).issubset(reloaded.deployments))

    def test_multiple_processes_do_not_overwrite_each_other(self):
        env = os.environ.copy()
        env["VCFA_TEST_URL"] = self.database_url
        script = (
            "import json, os, sys\n"
            "from unittest.mock import patch\n"
            "with patch('app.secrets.get_database_url', return_value=os.environ['VCFA_TEST_URL']):\n"
            "    from app.store import store\n"
            "    print('ready', flush=True)\n"
            "    sys.stdin.readline()\n"
            "    print(json.dumps(store.simulate_create()), flush=True)\n"
        )
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", script],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        try:
            for process in processes:
                self.assertEqual(process.stdout.readline().strip(), "ready")
            for process in processes:
                process.stdin.write("\n")
                process.stdin.flush()
            ids = []
            for process in processes:
                output, _ = process.communicate(timeout=60)
                self.assertEqual(process.returncode, 0)
                ids.extend(json.loads(output.strip()))
            self.assertEqual(len(set(ids)), 2)
            for dep_id in ids:
                self.assertIsNotNone(self.main.store.get_deployment(dep_id))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def test_read_result_cannot_modify_store(self):
        store = self.main.store
        dep_id = store.list_deployments()[0]["id"]
        deployment = store.get_deployment(dep_id)
        original_name = deployment["name"]
        deployment["name"] = "modified locally"
        self.assertEqual(store.get_deployment(dep_id)["name"], original_name)

    def test_updated_vm_matches_deployment_after_reload(self):
        store = self.main.store
        dep_id = store.simulate_create(count=1)[0]
        inputs = store.get_deployment(dep_id)["inputs"]
        cpu = 8 if inputs["cpu"] != 8 else 16
        ram = 16 if inputs["ram"] != 16 else 32
        with (
            patch("app.store.random.sample", side_effect=lambda candidates, count: [
                next(item for item in candidates if item["id"] == dep_id)
            ]),
            patch("app.store.random.choice", side_effect=[cpu, ram]),
        ):
            store.simulate_update()
        reloaded = importlib.import_module("app.store").VraStore()
        deployment = reloaded.deployments[dep_id]
        self.assertEqual(deployment["inputs"]["cpu"], cpu)
        self.assertEqual(deployment["inputs"]["ram"], ram)
        for ref in deployment["resources"]:
            properties = reloaded.resources[ref["id"]]["properties"]
            self.assertEqual(properties["cpu"], cpu)
            self.assertEqual(properties["memory"], ram * 1024)
        self.assertIn(deployment["lastRequest"]["id"], reloaded.requests)

    def test_bulk_seed_creates_linked_paginated_objects(self):
        models = importlib.import_module("app.admin_db_models")
        query = importlib.import_module("app.inventory_query")
        before = query.counts()
        with self.database.SessionLocal() as session:
            existing = set(session.scalars(select(models.AdminDeploymentDB.id)))
        with patch.object(self.main, "MOCK_ADMIN_ENABLED", True):
            self.assertEqual(self.client.post(
                "/mock/admin/bulk-seed",
                json={"deployments": 3, "resources": 2, "requests": 9},
            ).status_code, 422)
            response = self.client.post(
                "/mock/admin/bulk-seed",
                json={"deployments": 3, "resources": 10, "requests": 9},
            )
        self.assertEqual(response.status_code, 200)
        after = query.counts()
        self.assertEqual({key: after[key] - before[key] for key in before}, {
            "deployments": 3, "resources": 10, "requests": 9,
        })
        with self.database.SessionLocal() as session:
            for table, count in after.items():
                estimated = session.execute(
                    text("SELECT reltuples FROM pg_class WHERE oid = to_regclass(:name)"),
                    {"name": table},
                ).scalar_one()
                self.assertEqual(estimated, count)
            deployments = list(session.scalars(
                select(models.AdminDeploymentDB.payload)
                .where(models.AdminDeploymentDB.id.not_in(existing))
            ))
        self.assertEqual(len(deployments), 3)
        for deployment in deployments:
            items = self.client.get(
                f"/deployment/api/deployments/{deployment['id']}/requests",
                params={"size": 2},
            ).json()
            self.assertEqual(items["totalElements"], 3)
            self.assertEqual(items["totalPages"], 2)
            for request in items["content"]:
                self.assertEqual(request["deploymentId"], deployment["id"])
                self.assertEqual(
                    set(request["resourceIds"]), {ref["id"] for ref in deployment["resources"]}
                )
            for ref in deployment["resources"]:
                resource = self.client.get(f"/deployment/api/resources/{ref['id']}").json()
                self.assertEqual(resource["deployment"]["id"], deployment["id"])

    def test_bulk_seed_rolls_back_after_database_flush(self):
        query = importlib.import_module("app.inventory_query")
        store_module = importlib.import_module("app.store")
        before = query.counts()
        original = store_module._build_deployment
        calls = 0

        def fail_after_flush(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 501:
                raise RuntimeError("simulated bulk failure")
            return original(*args, **kwargs)

        with patch.object(store_module, "_build_deployment", side_effect=fail_after_flush):
            with self.assertRaisesRegex(RuntimeError, "simulated bulk failure"):
                self.main.store.bulk_create(501, 501, 501)
        self.assertEqual(query.counts(), before)

    def test_request_indexes_work_with_generic_prepared_plans(self):
        query = importlib.import_module("app.inventory_query")
        model = importlib.import_module("app.admin_db_models").AdminRequestDB
        cases = (
            (query._REQUEST_DEPLOYMENT_ID, "deploymentId", "requests_deployment_id_idx"),
            (query._REQUEST_STATUS, "status", "requests_status_idx"),
        )
        with self.database.SessionLocal.begin() as session:
            connection = session.connection()
            connection.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
            connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
            for expression, field, index_name in cases:
                statement = select(func.count()).select_from(model).where(
                    expression == bindparam("value")
                )
                compiled = statement.compile(
                    dialect=postgresql.dialect(paramstyle="numeric_dollar")
                )
                parameters = [
                    field if compiled.params[name] == field else "test-value"
                    for name in compiled.positiontup
                ]
                types = ", ".join("text" for _ in parameters)
                arguments = ", ".join("'" + value + "'" for value in parameters)
                connection.exec_driver_sql(f"PREPARE mock_plan({types}) AS {compiled}")
                try:
                    plan = connection.exec_driver_sql(
                        f"EXPLAIN (FORMAT JSON) EXECUTE mock_plan({arguments})"
                    ).scalar_one()[0]["Plan"]
                finally:
                    connection.exec_driver_sql("DEALLOCATE mock_plan")

                def nodes(node):
                    return [node] + [item for child in node.get("Plans", []) for item in nodes(child)]

                self.assertTrue(any(
                    node.get("Index Name") == index_name and "Index Cond" in node
                    for node in nodes(plan)
                ), f"Generic plan does not use {index_name} as an index condition")

    def test_deleted_deployment_and_vms_survive_reload(self):
        store = self.main.store
        dep_id = store.simulate_create(count=1)[0]
        with patch("app.store.random.sample", side_effect=lambda candidates, count: [
            next(item for item in candidates if item["id"] == dep_id)
        ]):
            store.simulate_delete()
        reloaded = importlib.import_module("app.store").VraStore()
        deployment = reloaded.deployments[dep_id]
        self.assertTrue(deployment["deleted"])
        self.assertEqual(deployment["status"], "DELETE_SUCCESSFUL")
        for ref in deployment["resources"]:
            resource = reloaded.resources[ref["id"]]
            self.assertTrue(resource["deleted"])
            self.assertEqual(resource["state"], "DELETED")
        self.assertIn(deployment["lastRequest"]["id"], reloaded.requests)

    def test_simulation_workflow_lifecycle_and_deleted_history(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data.update({
            "event_interval_seconds": 10000,
            "pending_seconds": 10,
            "inprogress_seconds": 20,
            "failure_percent": 0,
        })
        for catalog in data["catalogs"]:
            for name in ("create", "update", "delete"):
                catalog[name] = 100 if catalog["id"] == "workflow-xaas" else 0
            if catalog["id"] == "workflow-xaas":
                catalog["day2"][0]["weight"] = 100
                catalog["day2"][1]["weight"] = 0

        def config(kind):
            data["operations"] = {name: 100 if name == kind else 0 for name in ("create", "update", "delete")}
            return config_module.SimulationConfig.model_validate(data)

        def next_event(at):
            with self.database.SessionLocal.begin() as session:
                row = session.get(models.SimulationStateDB, "scheduler")
                if row:
                    row.next_event_at = at

        now = datetime.now(timezone.utc)
        next_event(now)
        simulation.tick(config("create"), now)
        with self.database.SessionLocal() as session:
            operation = session.scalars(select(models.SimulationOperationDB)).one()
            dep_id, request_id = operation.deployment_id, operation.request_id
        response = self.client.get(
            "/deployment/api/deployments", params={"expand": "resources,inprogressRequests"}
        )
        deployment = next(x for x in response.json()["content"] if x["id"] == dep_id)
        self.assertEqual(deployment["status"], "CREATE_INPROGRESS")
        self.assertEqual(deployment["inprogressRequests"]["items"][0]["status"], "PENDING")
        self.assertEqual(deployment["resources"][0]["type"], "Custom.Workflow")

        simulation.tick(config("create"), now + timedelta(seconds=11))
        with self.database.SessionLocal() as session:
            self.assertEqual(session.get(models.AdminRequestDB, request_id).payload["status"], "INPROGRESS")
        simulation.tick(config("create"), now + timedelta(seconds=32))
        with self.database.SessionLocal() as session:
            self.assertEqual(session.get(models.AdminRequestDB, request_id).payload["status"], "SUCCESSFUL")
            deployment = session.get(models.AdminDeploymentDB, dep_id).payload
            resource_id = deployment["resources"][0]["id"]
            self.assertEqual(deployment["status"], "CREATE_SUCCESSFUL")

        next_event(now + timedelta(seconds=33))
        with patch.object(
            simulation, "_candidate",
            side_effect=lambda session, catalog, kind: session.get(models.AdminDeploymentDB, dep_id),
        ):
            simulation.tick(config("update"), now + timedelta(seconds=33))
        simulation.tick(config("update"), now + timedelta(seconds=44))
        simulation.tick(config("update"), now + timedelta(seconds=65))
        with self.database.SessionLocal() as session:
            self.assertEqual(session.get(models.AdminResourceDB, resource_id).payload["properties"]["configuration"]["revision"], 2)

        next_event(now + timedelta(seconds=66))
        with patch.object(
            simulation, "_candidate",
            side_effect=lambda session, catalog, kind: session.get(models.AdminDeploymentDB, dep_id),
        ):
            simulation.tick(config("delete"), now + timedelta(seconds=66))
        simulation.tick(config("delete"), now + timedelta(seconds=77))
        simulation.tick(config("delete"), now + timedelta(seconds=98))
        with self.database.SessionLocal() as session:
            deployment = session.get(models.AdminDeploymentDB, dep_id).payload
            self.assertTrue(deployment["deleted"])
            self.assertTrue(session.get(models.AdminResourceDB, resource_id).payload["deleted"])
            requests = list(session.scalars(select(models.AdminRequestDB.payload).where(
                models.AdminRequestDB.payload["deploymentId"].astext == dep_id
            )))
        self.assertEqual(self.client.get(f"/deployment/api/deployments/{dep_id}/requests").status_code, 404)
        self.assertEqual({request["name"] for request in requests}, {"Create", "Update", "Delete"})
        self.assertTrue(all(request["status"] == "SUCCESSFUL" for request in requests))

    def test_simulation_selects_creation_when_no_update_candidate_exists(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data["operations"] = {"create": 1, "update": 99, "delete": 0}
        data["failure_percent"] = 0
        config = config_module.SimulationConfig.model_validate(data)
        now = datetime.now(timezone.utc)
        with self.database.SessionLocal.begin() as session:
            with patch.object(simulation, "_candidate", return_value=None):
                simulation._start_event(session, config, now)
            session.flush()
            operation = session.scalars(select(models.SimulationOperationDB)).one()
            self.assertEqual(operation.payload["kind"], "create")
            simulation._advance(session, operation, config, now)
            session.flush()
            simulation._advance(session, operation, config, now)

    def test_simulation_vm_failure_and_snapshot(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        for catalog in data["catalogs"]:
            for name in ("create", "update", "delete"):
                catalog[name] = 100 if catalog["id"] == "linux-rhel" else 0
            if catalog["id"] == "linux-rhel":
                catalog["day2"][0]["weight"] = 0
                catalog["day2"][1]["weight"] = 100

        def run(kind, failure_percent):
            data["operations"] = {name: 100 if name == kind else 0 for name in ("create", "update", "delete")}
            data["failure_percent"] = failure_percent
            config = config_module.SimulationConfig.model_validate(data)
            now = datetime.now(timezone.utc)
            with self.database.SessionLocal.begin() as session:
                if kind == "update":
                    with patch.object(simulation, "_candidate", return_value=session.get(models.AdminDeploymentDB, successful_id)):
                        simulation._start_event(session, config, now)
                else:
                    simulation._start_event(session, config, now)
                session.flush()
                operation = session.scalars(select(models.SimulationOperationDB)).one()
                deployment_id = operation.deployment_id
                simulation._advance(session, operation, config, now)
                session.flush()
                simulation._advance(session, operation, config, now)
            return deployment_id

        failed_id = run("create", 100)
        with self.database.SessionLocal() as session:
            failed = session.get(models.AdminDeploymentDB, failed_id).payload
            self.assertEqual(failed["status"], "CREATE_FAILED")
            self.assertEqual(session.get(models.AdminResourceDB, failed["resources"][0]["id"]).payload["state"], "ERROR")
        successful_id = run("create", 0)
        self.assertEqual(run("update", 0), successful_id)
        with self.database.SessionLocal() as session:
            deployment = session.get(models.AdminDeploymentDB, successful_id).payload
            self.assertEqual(deployment["status"], "UPDATE_SUCCESSFUL")
            self.assertTrue(any(ref["type"] == "Cloud.vSphere.Snapshot" for ref in deployment["resources"]))
            self.assertTrue({"Cloud.vSphere.Network", "Cloud.vSphere.Disk"} <= {ref["type"] for ref in deployment["resources"]})
            self.assertTrue(all(session.get(models.AdminResourceDB, ref["id"]) for ref in deployment["resources"]))
            machine = next(ref for ref in deployment["resources"] if ref["type"] == "Cloud.vSphere.Machine")
            self.assertIn("softwareName", session.get(models.AdminResourceDB, machine["id"]).payload["properties"])
        rhel = next(catalog for catalog in data["catalogs"] if catalog["id"] == "linux-rhel")
        rhel["day2"] = [
            {"name": "PowerOn", "effect": "power_on", "weight": 100},
            {"name": "PowerOff", "effect": "power_off", "weight": 0},
        ]
        self.assertEqual(run("update", 0), successful_id)
        with self.database.SessionLocal() as session:
            deployment = session.get(models.AdminDeploymentDB, successful_id).payload
            self.assertEqual(deployment["status"], "UPDATE_FAILED")
            self.assertIn("already ON", deployment["lastRequest"]["details"])
        rhel["day2"][0]["weight"] = 0
        rhel["day2"][1]["weight"] = 100
        self.assertEqual(run("update", 0), successful_id)
        with self.database.SessionLocal() as session:
            deployment = session.get(models.AdminDeploymentDB, successful_id).payload
            machine = next(ref for ref in deployment["resources"] if ref["type"] == "Cloud.vSphere.Machine")
            self.assertEqual(session.get(models.AdminResourceDB, machine["id"]).payload["state"], "OFF")

    def test_simulation_activity_feeds_platform_views(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data["operations"] = {"create": 100, "update": 0, "delete": 0}

        def run(catalog_id, failure_percent):
            for catalog in data["catalogs"]:
                catalog["create"] = 100 if catalog["id"] == catalog_id else 0
            data["failure_percent"] = failure_percent
            config = config_module.SimulationConfig.model_validate(data)
            now = datetime.now(timezone.utc)
            with self.database.SessionLocal.begin() as session:
                simulation._start_event(session, config, now)
                session.flush()
                operation = session.scalars(select(models.SimulationOperationDB)).one()
                request_id = operation.request_id
                simulation._advance(session, operation, config, now)
                session.flush()
                simulation._advance(session, operation, config, now)
            return request_id

        def views():
            return {
                "requests": self.client.get("/blueprint/api/blueprint-requests").json()["totalElements"],
                "events": self.client.get("/iaas/api/event-logs").json()["totalElements"],
                "counter": self.client.get("/iaas/api/naming").json()["content"][0]["templates"][0]["counters"][0]["cpCurrentCounter"],
                "ips": sum(item["numberOfAllocatedIPs"] for item in self.client.get("/iaas/api/network-ip-ranges").json()["content"]),
                "tokens": self.client.get("/vco/api/catalog/System/WorkflowToken").json()["total"],
            }

        before = views()
        run("linux-rhel", 100)
        after = views()
        self.assertEqual(after["requests"], before["requests"] + 1)
        self.assertEqual(after["events"], before["events"] + 1)
        self.assertGreater(after["counter"], before["counter"])
        self.assertGreater(after["ips"], before["ips"])
        latest = self.client.get("/blueprint/api/blueprint-requests", params={"sort": "createdAt,desc"}).json()["content"][0]
        self.assertEqual(latest["status"], "FAILED")
        self.assertEqual(self.client.get("/iaas/api/event-logs").json()["content"][0]["eventLogType"], "ERROR")

        request_id = run("workflow-xaas", 0)
        self.assertEqual(views()["tokens"], after["tokens"] + 1)
        token_id = self.main.platform_routes.activity_query.token_id(request_id)
        token = next(
            {item["name"]: item["value"] for item in link["attributes"]}
            for link in self.client.get("/vco/api/catalog/System/WorkflowToken").json()["link"]
            if token_id in link["href"]
        )
        self.assertEqual((token["state"], token["workflowId"]), ("completed", self.main.vro.WORKFLOW_ID))
        statistics = self.client.get("/vco/api/mgmt/statistics/workflow-execution", params={"limit": 100000}).json()
        self.assertIn(token_id, {item["r"]["id"] for item in statistics["statistics"]})

    def test_simulation_scheduler_runs_with_server_and_resumes_pending_operation(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data.update({
            "enabled": True,
            "poll_seconds": 0.05,
            "pending_seconds": 100,
            "inprogress_seconds": 100,
            "event_interval_seconds": 10000,
            "failure_percent": 0,
            "operations": {"create": 100, "update": 0, "delete": 0},
        })
        config = config_module.SimulationConfig.model_validate(data)
        now = datetime.now(timezone.utc)
        with self.database.SessionLocal.begin() as session:
            row = session.get(models.SimulationStateDB, "scheduler")
            if row:
                row.next_event_at = now
        with patch.object(self.main, "SIMULATION_CONFIG", config), TestClient(self.main.app):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with self.database.SessionLocal() as session:
                    operation = session.scalars(select(models.SimulationOperationDB)).first()
                if operation:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(operation)
            request_id = operation.request_id

        with patch.object(self.main, "SIMULATION_CONFIG", config), TestClient(self.main.app):
            with self.database.SessionLocal() as session:
                self.assertEqual(session.get(models.AdminRequestDB, request_id).payload["status"], "PENDING")
        simulation.tick(config, now + timedelta(seconds=101))
        simulation.tick(config, now + timedelta(seconds=202))
        with self.database.SessionLocal() as session:
            self.assertEqual(session.get(models.AdminRequestDB, request_id).payload["status"], "SUCCESSFUL")

    def test_simulation_error_is_visible_in_health(self):
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data.update({"enabled": True, "poll_seconds": 0.05})
        config = config_module.SimulationConfig.model_validate(data)
        with patch.object(self.main, "SIMULATION_CONFIG", config), \
             patch("app.simulation.tick", side_effect=RuntimeError("test failure")), \
             TestClient(self.main.app) as client:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = client.get("/healthz").json()["simulation"]
                if status["status"] == "error":
                    break
                time.sleep(0.05)
            self.assertEqual(status, {"status": "error", "error": "RuntimeError"})

    def test_simulation_z_event_is_not_duplicated_by_concurrent_workers(self):
        simulation = importlib.import_module("app.simulation")
        models = importlib.import_module("app.admin_db_models")
        config_module = importlib.import_module("app.simulation_config")
        data = config_module.load_config().model_dump()
        data["operations"] = {"create": 100, "update": 0, "delete": 0}
        config = config_module.SimulationConfig.model_validate(data)
        now = datetime.now(timezone.utc)
        with self.database.SessionLocal.begin() as session:
            row = session.get(models.SimulationStateDB, "scheduler")
            if row:
                row.next_event_at = now
            before = session.scalar(select(func.count()).select_from(models.AdminDeploymentDB))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: simulation.tick(config, now), range(4)))
        with self.database.SessionLocal() as session:
            after = session.scalar(select(func.count()).select_from(models.AdminDeploymentDB))
        self.assertEqual(after - before, 1)

    def test_z_reset_survives_reload(self):
        with patch.object(self.main, "MOCK_ADMIN_ENABLED", True):
            response = self.client.delete("/mock/admin/reset")
            self.assertEqual(response.status_code, 200)
        reloaded = importlib.import_module("app.store").VraStore()
        self.assertTrue(reloaded.projects)
        self.assertFalse(reloaded.deployments)
        self.assertFalse(reloaded.resources)
        self.assertFalse(reloaded.requests)
        env = os.environ.copy()
        env["VCFA_TEST_URL"] = self.database_url
        script = (
            "import os\n"
            "from unittest.mock import patch\n"
            "with patch('app.secrets.get_database_url', return_value=os.environ['VCFA_TEST_URL']):\n"
            "    from app.store import store\n"
            "    assert store.projects\n"
            "    assert not store.deployments and not store.resources and not store.requests\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, "Restart did not preserve the reset state")
