"""First boot and restart in separate interpreters: app.main binds its database at import."""

import multiprocessing
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app import ids


def _check_boot(url, mode):
    os.environ.update(APP_TENANT="", MOCK_AUTH_ENABLED="false", MOCK_ADMIN_ENABLED="false",
                      MOCK_VRO_SIMULATOR_ENABLED="false",  # its synthetic workflows would change the fixture counts
                      MOCK_SIMULATION_ENABLED="true" if mode == "fresh" else "false")
    os.environ.pop("MOCK_FIXTURE_PROFILE", None)
    if mode == "restart":
        os.environ["MOCK_FIXTURE_PROFILE"] = "small"  # Must not hide persisted design links.
        os.environ.pop("MOCK_SIMULATION_CONFIG", None)
    else:
        os.environ["MOCK_SIMULATION_CONFIG"] = str(Path("app/simulation.json").resolve())
    with patch("app.secrets.get_database_url", return_value=url):
        from app.main import app
        with TestClient(app) as client:
            def get(path, **params):
                response = client.get(path, params=params)
                assert response.is_success, f"{response.request.url}: {response.status_code} {response.text}"
                return response.json()

            health = get("/healthz")
            assert health["fixtureProfile"] == "full"
            assert (health["deployments"], health["resources"], health["requests"]) == (10000, 14997, 10200)
            assert health["simulation"]["status"] == ("running" if mode == "fresh" else "disabled")
            if mode == "restart":
                assert get("/iaas/api/projects/" + ids.project_id(1))["description"] == "preserved"
            history = f"/deployment/api/deployments/{ids.deployment_id(10)}/requests"
            for path, total in (("/deployment/api/deployments", 9999), ("/deployment/api/resources", 14997),
                                (history, 201), ("/catalog/api/items", 406), ("/blueprint/api/blueprints", 205)):
                pages = (total + 199) // 200
                first, second, last, end = [get(path, page=i, size=200) for i in (0, 1, pages - 1, pages)]
                assert (first["totalElements"], first["totalPages"], first["size"]) == (total, pages, 200)
                assert len(first["content"]) == 200 and second["content"] and not end["content"]
                assert len(last["content"]) == total - (pages - 1) * 200
                assert not {x["id"] for x in first["content"]} & {x["id"] for x in second["content"]}
                assert get(path)["size"] == 20
                normalized = get(path, page=-1, size=0)
                assert normalized["size"] == 20 and normalized["number"] == 0
                assert normalized["first"] and not normalized["empty"] and not normalized["last"]
                assert normalized["numberOfElements"] == 20
                assert normalized["pageable"] == {"pageNumber": 0, "pageSize": 20, "offset": 0}
                assert get(path, size=-1)["size"] == 20
                assert end["empty"] and end["last"] and end["numberOfElements"] == 0
                if path != "/blueprint/api/blueprints":
                    assert get(path, size=1000)["size"] == 200
                else:
                    assert get(path, size=1000)["size"] == 1000
            assert get("/deployment/api/deployments", deleted=True)["content"][0]["id"] == ids.deployment_id(5)
            assert get("/deployment/api/deployments", deleted=True)["totalElements"] == 1
            for path, total in (("/iaas/api/tags", 204), ("/iaas/api/projects", 210)):
                first, tail, end = [get(path, **{"$skip": i, "$top": 200}) for i in (0, 200, total)]
                assert first["totalElements"] == total and first["numberOfElements"] == 200
                assert tail["numberOfElements"] == total - 200 and not end["content"]
                assert len({x["id"] for x in first["content"] + tail["content"]}) == total
                assert client.get(path, params={"$top": 501}).status_code == 422
            projects_counted = get("/iaas/api/projects", **{"$top": 200, "$skip": 0, "$count": "true"})
            assert projects_counted["totalElements"] == 210 and not projects_counted["content"]
            assert client.get("/iaas/api/tags", params={"$top": 200, "$skip": 0, "$count": "true"}).status_code == 400
            path = "/vco/api/workflows"
            workflows = get(path)
            first, repeated = [get(path, startIndex=i, maxResult=200) for i in (0, 200)]
            assert workflows["total"] == workflows["count"] == len(workflows["link"]) == 225
            assert first["total"] == repeated["total"] == -1
            assert first["link"] == repeated["link"] and len(first["link"]) == 200
            assert get(workflows["link"][-1]["href"])["id"] == get(workflows["link"][-1]["href"] + "/content")["id"]
            assert client.get(path, params={"queryCount": "true", "startIndex": 0, "maxResult": 200}).status_code == 400
            assert client.get(path, params={"maxResult": 0}).status_code == 422
            for n in (10, 11, 10000):
                dep = get(f"/deployment/api/deployments/{ids.deployment_id(n)}")
                refs = {ref["id"] for ref in dep["resources"]}
                last = dep["lastRequest"]
                assert set(last["resourceIds"]) == refs
                # vRA default sort is createdAt,DESC: the latest request heads the first page.
                page = get(f"/deployment/api/deployments/{dep['id']}/requests", page=0)
                assert page["content"][0]["id"] == last["id"]
                assert get("/iaas/api/projects/" + dep["project"]["id"])["name"] == dep["project"]["name"]
                catalog = get("/catalog/api/items/" + dep["catalogItemId"])
                assert catalog["schema"]["properties"]
                if catalog["type"]["id"] == "com.vmw.vro.workflow":
                    # Workflow catalog items have no cloud template.
                    assert dep["blueprint"]["id"] == ids.INLINE_BLUEPRINT
                else:
                    blueprint = get("/blueprint/api/blueprints/" + dep["blueprint"]["id"])
                for resource_id in refs:
                    resource = get("/deployment/api/resources/" + resource_id)
                    assert resource["deployment"]["id"] == dep["id"]
                    if resource["type"] == "Custom.Workflow":
                        workflow_id = resource["properties"]["workflowId"]
                        assert workflow_id == catalog["externalId"]
                        assert get(f"/vco/api/workflows/{workflow_id}/content")["workflow-item"]
                    else:
                        assert catalog["externalId"] == f"/blueprint/api/blueprints/{blueprint['id']}"
                        assert "Cloud.Machine" in blueprint["content"]


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is required")
class FixtureProfileTests(unittest.TestCase):
    def setUp(self):
        schema = "vcfa_fixture_" + uuid4().hex
        admin = create_engine(os.environ["TEST_DATABASE_URL"])
        self.addCleanup(admin.dispose)
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')

        def drop():
            with admin.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        self.addCleanup(drop)
        self.url = make_url(os.environ["TEST_DATABASE_URL"]).update_query_dict(
            {"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
        self.engine = create_engine(self.url)
        self.addCleanup(self.engine.dispose)
        with patch.dict(os.environ, {"APP_TENANT": ""}), patch("app.secrets.get_database_url", return_value=self.url):
            command.upgrade(Config("alembic.ini"), "head")

    def boot(self, mode):
        proc = multiprocessing.get_context("spawn").Process(target=_check_boot, args=(self.url, mode))
        proc.start()
        try:
            proc.join(180)
            self.assertEqual(proc.exitcode, 0, mode)
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join()
            proc.close()

    def test_default_and_restart(self):
        self.boot("fresh")
        with self.engine.begin() as conn:
            # Check every edge in both directions, including deployment-scoped history.
            for sql in (
                """SELECT count(*) FROM deployments d
                   LEFT JOIN projects p ON p.id=d.payload#>>'{project,id}'
                   LEFT JOIN requests q ON q.id=d.payload#>>'{lastRequest,id}'
                   WHERE p.id IS NULL OR q.payload->>'deploymentId' IS DISTINCT FROM d.id""",
                """SELECT count(*) FROM deployments d CROSS JOIN LATERAL
                   jsonb_array_elements(d.payload->'resources') ref
                   LEFT JOIN resources r ON r.id=ref->>'id'
                   WHERE r.payload#>>'{deployment,id}' IS DISTINCT FROM d.id""",
                """SELECT count(*) FROM resources r LEFT JOIN deployments d ON d.id=r.payload#>>'{deployment,id}'
                   WHERE d.id IS NULL OR d.payload#>>'{project,id}' IS DISTINCT FROM r.payload#>>'{project,id}'
                   OR NOT (d.payload->'resources' @> jsonb_build_array(jsonb_build_object('id',r.id)))""",
                """SELECT count(*) FROM requests q LEFT JOIN deployments d ON d.id=q.payload->>'deploymentId'
                   WHERE d.id IS NULL OR NOT q.payload->'resourceIds' =
                   (SELECT jsonb_agg(ref->'id') FROM jsonb_array_elements(d.payload->'resources') ref)""",
            ):
                self.assertEqual(conn.exec_driver_sql(sql).scalar_one(), 0)
            conn.exec_driver_sql("""UPDATE projects SET payload=jsonb_set(payload,'{description}','"preserved"')
                                    WHERE id=%s""", (ids.project_id(1),))
        self.boot("restart")
