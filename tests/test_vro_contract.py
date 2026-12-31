"""Le mock sert l'API vRO comme les swaggers : mêmes chemins et mêmes méthodes, GET et POST sur la même URL."""

import json
import multiprocessing
import os
import re
import time
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import httpx

from app import vro_api
from support import mock_server

BASE = vro_api.BASE_PATH
DATABASE = unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is required")
GENERIC_404 = '{"detail":"Not Found"}'

# Opérations que OAP-MANDATE appelle : elles doivent être simulées (et non répondre 501).
MANDATE_OPERATIONS = [
    ("GET", "/about"), ("GET", "/workflows"), ("GET", "/workflows/{id}"), ("GET", "/workflows/{id}/content"),
    ("GET", "/categories"), ("GET", "/categories/{id}"), ("GET", "/forms/{id}"), ("GET", "/actions"),
    ("GET", "/actions/{categoryName}/{actionName}"), ("GET", "/actions/{actionId}"),
    ("GET", "/catalog/{namespace}/{type}"),
    ("POST", "/workflows/{workflowId}/executions"),
    ("GET", "/workflows/{workflowId}/executions/{executionId}"),
    ("GET", "/workflows/{workflowId}/executions/{executionId}/logs"),
    ("GET", "/workflows/{workflowId}/executions/{executionId}/syslogs"),
    ("DELETE", "/workflows/{workflowId}/executions/{executionId}/state"),
    ("POST", "/actions/{actionId}/executions"), ("POST", "/actions/{categoryName}/{actionName}/executions"),
    ("GET", "/actions/{executionId}/logs"), ("GET", "/actions/runs/{executionId}"),
    ("DELETE", "/actions/runs/{executionId}"),
]


def _string(name: str, value: str) -> Dict[str, Any]:
    return {"name": name, "type": "string", "value": {"string": {"value": value}}}


def _number(name: str, value: float) -> Dict[str, Any]:
    return {"name": name, "type": "number", "value": {"number": {"value": value}}}


def _attributes(link: Dict[str, Any]) -> Dict[str, Any]:
    return {item["name"]: item["value"] for item in link["attributes"]}


def _concrete(path: str) -> str:
    """Chemin du swagger avec des valeurs concrètes (``**`` couvre plusieurs segments)."""
    return re.sub(r"{[^}]+}", "x", path).replace("/**", "/a/b")


def _served(openapi: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Opérations de l'OpenAPI du mock sous ``/vco/api``, par (méthode, chemin du swagger)."""
    return {
        (method.upper(), path[len(BASE):]): node
        for path, item in openapi["paths"].items() if path.startswith(BASE + "/")
        for method, node in item.items() if method.upper() in vro_api.METHODS
    }


@DATABASE
class VroApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        server = mock_server()
        cls.base = server.__enter__()
        cls.addClassCleanup(server.__exit__, None, None, None)
        cls.http = httpx.Client(base_url=cls.base, timeout=30)
        cls.addClassCleanup(cls.http.close)
        cls.openapi = cls.http.get("/openapi.json").json()
        cls.served = _served(cls.openapi)

    def workflow_id(self, name: str) -> str:
        response = self.http.get(f"{BASE}/workflows", params={"conditions": f"name~{name}"})
        self.assertEqual(response.status_code, 200, response.text)
        return _attributes(response.json()["link"][0])["id"]

    def action_id(self, name: str) -> str:
        response = self.http.get(f"{BASE}/actions/fr.acme.simulateur/{name}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["id"]

    def start(self, workflow_id: str, parameters: Optional[List[Dict[str, Any]]] = None) -> str:
        url = f"{BASE}/workflows/{workflow_id}/executions"
        response = self.http.post(url, json={"parameters": parameters or []})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.content, b"")
        location = response.headers["Location"]
        execution_id = location.rstrip("/").rsplit("/", 1)[1]
        self.assertEqual(location, f"{self.base}{url}/{execution_id}/")
        # Le Location (avec son / final) se lit tel quel : pas de redirection.
        self.assertEqual(self.http.get(location).status_code, 200)
        return execution_id

    def wait_for(self, workflow_id: str, execution_id: str, *states: str) -> str:
        url = f"{BASE}/workflows/{workflow_id}/executions/{execution_id}/state"
        deadline = time.monotonic() + 10
        state = None
        while time.monotonic() < deadline:
            state = self.http.get(url).json()["state"]
            if state in states:
                return state
            time.sleep(0.05)
        self.fail(f"état {state!r} après 10 s, attendu {states}")

    # ------------------------------------------------------------------ contrat

    def test_openapi_matches_the_swagger_contract(self) -> None:
        contract = {item.key: item for item in vro_api.operations()}
        self.assertEqual(set(self.served), set(contract))
        for key, node in self.served.items():
            with self.subTest(operation=key):
                expected = contract[key]
                self.assertEqual(node["operationId"], expected.id)
                self.assertEqual({(item["name"], item["in"]) for item in node["parameters"]},
                                 {(item["name"], item["in"]) for item in expected.parameters})

    def test_vro_is_served_under_one_base_path(self) -> None:
        stray = [path for path in self.openapi["paths"] if "/vco" in path and not path.startswith(BASE + "/")]
        self.assertEqual(stray, [])

    def test_every_operation_of_the_swagger_is_routed(self) -> None:
        for item in vro_api.operations():
            with self.subTest(operation=item.key):
                response = self.http.request(item.method, BASE + _concrete(item.path),
                                             json={} if item.body else None)
                if self.served[item.key]["x-mock-simulated"]:
                    self.assertNotIn(response.status_code, (405, 501))
                    self.assertNotEqual(response.text, GENERIC_404)
                else:
                    self.assertEqual(response.status_code, 501)
                    self.assertEqual(response.json()["status"], 501)

    def test_operations_used_by_mandate_are_simulated(self) -> None:
        for key in MANDATE_OPERATIONS:
            with self.subTest(operation=key):
                self.assertTrue(self.served[key]["x-mock-simulated"])

    def test_paths_and_methods_outside_the_swagger_are_refused(self) -> None:
        for method, path, status in (
            ("GET", "/workflows/abc/inconnu", 404), ("GET", "/inconnu", 404),
            ("PUT", "/about", 405), ("DELETE", "/workflows/abc/executions", 405),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.http.request(method, BASE + path).status_code, status)

    def test_trailing_slash_is_served_like_the_path_without_it(self) -> None:
        for path in ("/about/", "/workflows/", "/actions/fr.acme.simulateur/listePerimetre/"):
            with self.subTest(path=path):
                response = self.http.get(BASE + path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), self.http.get(BASE + path.rstrip("/")).json())
        self.assertEqual(self.http.get(BASE + "/workflows/abc/inconnu/").status_code, 404)

    # ------------------------------------------------------------------ exécutions de workflow

    def test_workflow_execution_lifecycle(self) -> None:
        workflow_id = self.workflow_id("sim-succes-rapide")
        executions = f"{BASE}/workflows/{workflow_id}/executions"
        execution_id = self.start(workflow_id, [_string("message", "bonjour")])
        self.assertEqual(self.wait_for(workflow_id, execution_id, "completed"), "completed")

        detail = self.http.get(f"{executions}/{execution_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual((body["id"], body["state"], body["href"]),
                         (execution_id, "completed", f"{executions}/{execution_id}/"))
        self.assertEqual(body["outputParameters"],
                         [{"name": "resultat", "type": "string", "value": {"string": {"value": "bonjour"}}}])
        self.assertTrue(body["start-date"] and body["end-date"])

        # La liste est sur l'URL même du POST de démarrage.
        links = self.http.get(executions).json()["relations"]["link"]
        self.assertIn(f"{executions}/{execution_id}/", [link["href"] for link in links])

        logs = self.http.get(f"{executions}/{execution_id}/logs").json()["logs"]
        self.assertEqual(logs[0]["short-description"], "Début de sim-succes-rapide")
        self.assertEqual(logs[-1]["short-description"], "Fin de sim-succes-rapide")
        self.assertFalse([entry for entry in logs if "origin" in entry or "time-stamp-val" in entry])
        syslogs = self.http.get(f"{executions}/{execution_id}/syslogs").json()["logs"]
        self.assertEqual([entry["short-description"] for entry in syslogs], [entry["short-description"] for entry in logs])
        self.assertTrue(all(entry["origin"] == "server" and entry["time-stamp-val"] for entry in syslogs))
        last = self.http.get(f"{executions}/{execution_id}/logs", params={"maxResult": 1}).json()["logs"]
        self.assertEqual(last, logs[-1:])

        self.assertEqual(self.http.delete(f"{executions}/{execution_id}").status_code, 204)
        self.assertEqual(self.http.get(f"{executions}/{execution_id}").status_code, 404)

    def test_failed_execution_reports_the_script_error(self) -> None:
        workflow_id = self.workflow_id("sim-echec-script")
        executions = f"{BASE}/workflows/{workflow_id}/executions"
        execution_id = self.start(workflow_id)
        self.assertEqual(self.wait_for(workflow_id, execution_id, "failed"), "failed")
        body = self.http.get(f"{executions}/{execution_id}").json()
        self.assertEqual(body["content-exception"], "Erreur de script simulée")
        logs = self.http.get(f"{executions}/{execution_id}/logs").json()["logs"]
        self.assertEqual(logs[-1]["severity"], "error")
        failed = self.http.get(executions, params={"conditions": "state=failed"}).json()["relations"]["link"]
        self.assertIn(f"{executions}/{execution_id}/", [link["href"] for link in failed])
        done = self.http.get(executions, params={"conditions": "state=completed"}).json()["relations"]["link"]
        self.assertNotIn(f"{executions}/{execution_id}/", [link["href"] for link in done])

    def test_running_execution_can_be_canceled(self) -> None:
        workflow_id = self.workflow_id("sim-annulable")
        executions = f"{BASE}/workflows/{workflow_id}/executions"
        execution_id = self.start(workflow_id)
        self.assertEqual(self.http.get(f"{executions}/{execution_id}/state").json(), {"state": "running"})
        self.assertEqual(self.http.delete(f"{executions}/{execution_id}/state").status_code, 204)
        self.assertEqual(self.http.get(f"{executions}/{execution_id}/state").json(), {"state": "canceled"})
        body = self.http.get(f"{executions}/{execution_id}").json()
        self.assertEqual(body["state"], "canceled")
        self.assertIn("end-date", body)
        logs = self.http.get(f"{executions}/{execution_id}/logs").json()["logs"]
        self.assertEqual(logs[-1]["short-description"], "Exécution annulée")

    def test_workflow_inputs_are_validated_and_returned(self) -> None:
        workflow_id = self.workflow_id("sim-entrees-cascade")
        parameters = [_string("perimetre", "equipe-a"), _string("vm", "vm-101")]
        execution_id = self.start(workflow_id, parameters)
        self.wait_for(workflow_id, execution_id, "completed")
        body = self.http.get(f"{BASE}/workflows/{workflow_id}/executions/{execution_id}").json()
        self.assertEqual(body["inputParameters"], parameters)
        output = body["outputParameters"][0]
        self.assertEqual((output["name"], output["type"]), ("resultat", "Properties"))
        self.assertIn("vm-101", json.dumps(output))
        rejected = self.http.post(f"{BASE}/workflows/{workflow_id}/executions",
                                  json={"parameters": [_string("inconnu", "x")]})
        self.assertEqual(rejected.status_code, 400, rejected.text)

    def test_unknown_workflow_and_execution_are_not_found(self) -> None:
        workflow_id = self.workflow_id("sim-succes-rapide")
        for method, path in (
            ("GET", "/workflows/inconnu/executions"), ("POST", "/workflows/inconnu/executions"),
            ("GET", f"/workflows/{workflow_id}/executions/inconnu"),
            ("GET", f"/workflows/{workflow_id}/executions/inconnu/state"),
            ("DELETE", f"/workflows/{workflow_id}/executions/inconnu"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.http.request(method, BASE + path).status_code, 404)

    def test_started_execution_is_listed_in_the_workflow_token_catalog(self) -> None:
        workflow_id = self.workflow_id("sim-succes-rapide")
        execution_id = self.start(workflow_id, [_string("message", "catalogue")])
        catalog = self.http.get(f"{BASE}/catalog/System/WorkflowToken", params={"sortOrders": "-startDate"}).json()
        href = f"{BASE}/workflows/{workflow_id}/executions/{execution_id}/"
        link = next(link for link in catalog["link"] if link["href"] == href)
        self.assertEqual(_attributes(link)["id"], execution_id)
        self.assertEqual(self.http.get(link["href"]).status_code, 200)

    # ------------------------------------------------------------------ actions

    def test_action_is_listed_read_and_run_by_name_and_by_id(self) -> None:
        listing = self.http.get(f"{BASE}/actions").json()
        self.assertIn("fr.acme.simulateur/listePerimetre", [_attributes(link)["fqn"] for link in listing["link"]])
        action_id = self.action_id("listePerimetre")
        self.assertEqual(self.http.get(f"{BASE}/actions/{action_id}").json()["id"], action_id)
        body = {"parameters": [_string("perimetre", "equipe-a")]}
        for url in (f"{BASE}/actions/fr.acme.simulateur/listePerimetre/executions",
                    f"{BASE}/actions/{action_id}/executions"):
            with self.subTest(url=url):
                response = self.http.post(url, json=body)
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertEqual(result["type"], "Array/Properties")
                self.assertTrue(result["value"]["array"]["elements"])

    def test_asynchronous_action_run_can_be_read_logged_and_canceled(self) -> None:
        action_id = self.action_id("lente")
        started = self.http.post(f"{BASE}/actions/{action_id}/executions",
                                 json={"parameters": [_number("secondes", 30)], "async-execution": True})
        self.assertEqual(started.status_code, 200, started.text)
        run_id = started.json()["execution-id"]
        self.assertEqual(started.json()["state"], "running")
        self.assertEqual(self.http.get(f"{BASE}/actions/runs/{run_id}").json(),
                         {"execution-id": run_id, "state": "running"})
        logs = self.http.get(f"{BASE}/actions/{run_id}/logs", params={"maxResult": 1}).json()["logs"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["origin"], "server")
        canceled = self.http.delete(f"{BASE}/actions/runs/{run_id}")
        self.assertEqual((canceled.status_code, canceled.json()["state"]), (200, "canceled"))
        self.assertEqual(self.http.get(f"{BASE}/actions/runs/{run_id}").json()["state"], "canceled")
        everything = self.http.get(f"{BASE}/actions/{run_id}/logs").json()["logs"]
        self.assertEqual(everything[-1]["short-description"], "Exécution annulée")

    def test_unknown_action_and_run_are_not_found(self) -> None:
        for method, path in (
            ("GET", "/actions/runs/inconnu"), ("DELETE", "/actions/runs/inconnu"),
            ("GET", "/actions/inconnu/logs"), ("GET", "/actions/fr.acme.simulateur/inconnue"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.http.request(method, BASE + path).status_code, 404)


def _token(workflow_id: str, execution_id: str, state: str, failure: Optional[str] = None) -> Dict[str, Any]:
    values = {
        "id": execution_id, "name": "Fixture workflow", "state": state, "businessState": "Service ready",
        "workflowId": workflow_id, "startedBy": "user@acme.fr", "startDate": "2026-01-16T22:29:00.000Z",
        "endDate": "2026-01-16T22:38:00.000Z", "contentException": failure, "currentItemDisplayName": None,
    }
    return {"href": f"{BASE}/workflows/{workflow_id}/executions/{execution_id}/", "rel": "down",
            "attributes": [{"name": name, "value": value} for name, value in values.items()]}


def _check_fixture_executions(url: str) -> None:
    """Dans un processus à part : ``app.database`` se lie à la base dès l'import."""
    os.environ["APP_TENANT"] = ""
    with patch("app.secrets.get_database_url", return_value=url):
        from app import vro_workflows
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    workflow_id, done, failed = "w-1", "e-done", "e-failed"
    tokens = [_token(workflow_id, done, "completed"), _token(workflow_id, failed, "failed", "Boom")]
    api = vro_api.VroApi()
    vro_workflows.register(api, lambda: tokens)
    app = FastAPI()
    app.include_router(api.build())
    api.install(app)
    client = TestClient(app)
    executions = f"{BASE}/workflows/{workflow_id}/executions"

    listing = client.get(executions).json()["relations"]
    assert listing["total"] == 2, listing
    assert {link["href"] for link in listing["link"]} == {f"{executions}/{done}/", f"{executions}/{failed}/"}, listing
    assert all(client.get(link["href"]).status_code == 200 for link in listing["link"]), listing
    detail = client.get(f"{executions}/{failed}").json()
    assert (detail["state"], detail["content-exception"], detail["href"]) == (
        "failed", "Boom", f"{executions}/{failed}/"), detail
    assert client.get(f"{executions}/{done}/state").json() == {"state": "completed"}
    logs = client.get(f"{executions}/{failed}/logs").json()["logs"]
    assert [entry["severity"] for entry in logs] == ["info", "error"], logs
    assert not [entry for entry in logs if "origin" in entry], logs
    syslogs = client.get(f"{executions}/{failed}/syslogs").json()["logs"]
    assert all(entry["origin"] == "server" for entry in syslogs), syslogs
    only = client.get(executions, params={"conditions": "state=failed"}).json()["relations"]["link"]
    assert [link["href"] for link in only] == [f"{executions}/{failed}/"], only
    assert client.get(f"{BASE}/workflows/autre/executions/{failed}").status_code == 404
    # Le profil est immuable : une exécution supprimée est masquée, les autres restent lisibles.
    assert client.delete(f"{executions}/{done}").status_code == 204
    assert client.get(f"{executions}/{done}").status_code == 404
    assert client.get(f"{executions}/{failed}").status_code == 200


@DATABASE
class FixtureExecutionsTest(unittest.TestCase):
    def test_fixture_executions_are_read_on_the_swagger_urls(self) -> None:
        process = multiprocessing.get_context("spawn").Process(
            target=_check_fixture_executions, args=(os.environ["TEST_DATABASE_URL"],))
        process.start()
        process.join(120)
        if process.is_alive():
            process.terminate()
            self.fail("le contrôle des exécutions de fixtures ne se termine pas")
        self.assertEqual(process.exitcode, 0)


if __name__ == "__main__":
    unittest.main()
