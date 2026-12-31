"""OAP-MANDATE contre le mock : configuration puis exécution d'actions et de workflows vRO, de bout en bout.

Le mock tourne dans son interpréteur (``support.mock_server``, schéma PostgreSQL jetable) et Mandate dans le sien
(``TEST_MANDATE_PYTHON``, mode ``mock`` verrouillé sur le mock) : les deux ne communiquent qu'en HTTP, comme sous
Kubernetes. Sans mock joignable, Mandate doit signaler une erreur de connexion.
"""

import os
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List

import httpx

from support import free_port, mock_server, wait_until_ready

MANDATE_ROOT = Path(os.environ.get("TEST_MANDATE_ROOT", Path(__file__).resolve().parents[2] / "oap-mandate"))
MANDATE_PYTHON = os.environ.get("TEST_MANDATE_PYTHON", "")
REQUIRED = unittest.skipUnless(
    os.environ.get("TEST_DATABASE_URL") and MANDATE_PYTHON, "TEST_DATABASE_URL et TEST_MANDATE_PYTHON sont requis")
ADMIN = {"username": "test-admin", "password": "test-password"}
FINAL_STATES = {"completed", "failed", "canceled"}

# Lance Mandate comme le conteneur (``instance.main:app``) avec un fichier de réglages à part ; il s'arrête
# quand son entrée standard reçoit une ligne.
_CHILD = (
    "import sys,threading,uvicorn; from pathlib import Path; "
    "import instance.core.config as c; c.OVERRIDE_FILE=Path(sys.argv[1]); "
    "from instance.main import app; "
    "s=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=int(sys.argv[2]),log_level='error')); "
    "threading.Thread(target=lambda: (sys.stdin.readline(),setattr(s,'should_exit',True)),daemon=True).start(); "
    "s.run()"
)
_SETTINGS = "vcfa:\n  org: vcfa\nsession:\n  cookie_secure: false\nexecutions:\n  poll_min_seconds: 1\n"


@contextmanager
def mandate(target: str) -> Iterator[httpx.Client]:
    """Client HTTP d'un Mandate en mode mock dont le seul serveur vRO autorisé est ``target``."""
    with tempfile.TemporaryDirectory(prefix="mandate-integration-") as directory:
        override = Path(directory) / "settings.yaml"
        override.write_text(_SETTINGS, encoding="utf-8")
        port = free_port()
        env = {
            **os.environ,
            "MANDATE_DEPLOYMENT_MODE": "mock", "MANDATE_LOCKED_MOCK_URL": target, "MANDATE_VCFA_URL": target,
            "MANDATE_VCFA_REFRESH_TOKEN": "synthetic-token", "MANDATE_ADMIN_USERNAME": ADMIN["username"],
            "MANDATE_ADMIN_PASSWORD": ADMIN["password"], "MANDATE_ADMIN_PASSWORD_HASH": "",
            "MANDATE_SESSION_SECRET": "test-session-secret",
        }
        with (Path(directory) / "mandate.log").open("w+", encoding="utf-8") as log:
            process = subprocess.Popen(
                [MANDATE_PYTHON, "-c", _CHILD, str(override), str(port)], cwd=str(MANDATE_ROOT), env=env,
                stdin=subprocess.PIPE, stdout=log, stderr=log, text=True)
            try:
                url = f"http://127.0.0.1:{port}"
                try:
                    wait_until_ready(url + "/healthz", lambda: process.poll() is None, timeout=60)
                except (RuntimeError, TimeoutError) as error:
                    log.flush()
                    log.seek(0)
                    raise AssertionError(f"Mandate n'a pas démarré : {error}\n{log.read()}") from error
                with httpx.Client(base_url=url, timeout=30) as client:
                    yield client
            finally:
                try:
                    if process.poll() is None:
                        process.stdin.write("\n")
                        process.stdin.flush()
                    process.wait(timeout=15)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
                    process.wait(timeout=15)
                process.stdin.close()


def call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    if response.status_code >= 400:
        raise AssertionError(f"{method} {path} -> {response.status_code} : {response.text}")
    if not response.content:
        return None
    # L'export de configuration est du YAML, tout le reste du JSON.
    return response.json() if "json" in response.headers.get("content-type", "") else response.text


@REQUIRED
class MandateWithMockTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        server = mock_server()
        cls.mock_url = server.__enter__()
        cls.addClassCleanup(server.__exit__, None, None, None)
        gateway = mandate(cls.mock_url)
        cls.client = gateway.__enter__()
        cls.addClassCleanup(gateway.__exit__, None, None, None)
        call(cls.client, "POST", "/api/session/login", json=ADMIN)

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        return call(self.client, method, path, **kwargs)

    def create_line(self, kind: str, search: str, name: str) -> Dict[str, Any]:
        """Découvre l'élément vRO, l'introspecte et enregistre la ligne d'exécution correspondante."""
        if kind == "action":
            found: List[Dict[str, Any]] = self.call("GET", "/api/admin/vro/actions", params={"q": search})["items"]
        else:
            found = self.call("GET", "/api/admin/vro/workflows", params={"q": search})
        self.assertEqual(len(found), 1, found)
        draft = self.call("POST", "/api/admin/vro/introspect", json={"kind": kind, "reference": found[0]["id"]})
        line = draft["line"]
        line["name"] = name
        return self.call("POST", "/api/admin/lines", json=line)

    def wait_for(self, execution_id: str) -> Dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            execution = self.call("GET", f"/api/executions/{execution_id}")
            if execution["state"] in FINAL_STATES:
                return execution
            time.sleep(1)
        self.fail(f"l'exécution {execution_id} n'est pas terminée : {execution}")

    def test_mandate_reaches_the_mock_it_is_locked_to(self) -> None:
        result = self.call("POST", "/api/admin/vcfa/test")
        self.assertTrue(result["ok"], result)
        self.assertEqual([step["name"] for step in result["steps"]], ["configuration", "authentification", "api /about"])
        vcfa = self.call("GET", "/api/admin/status")["vcfa"]
        # Tout vRO est sous /vco/api, sur le seul serveur autorisé en mode mock.
        self.assertEqual(vcfa["url"], self.mock_url)
        self.assertEqual(vcfa["api_url"], self.mock_url + "/vco/api")

    def test_action_is_configured_and_executed(self) -> None:
        line = self.create_line("action", "listePerimetre", "Liste du périmètre")
        self.assertEqual(line["kind"], "action")
        self.assertEqual([field["name"] for field in line["inputs"]], ["perimetre", "filtre"])
        self.assertEqual(self.call("GET", f"/api/lines/{line['id']}")["name"], "Liste du périmètre")

        execution = self.call("POST", f"/api/lines/{line['id']}/execute", json={"inputs": {"perimetre": "equipe-a"}})
        self.assertEqual(execution["state"], "completed", execution)
        self.assertIsNone(execution["error"])
        self.assertEqual(execution["inputs"], {"perimetre": "equipe-a"})
        (output,) = execution["outputs"]
        self.assertEqual((output["name"], output["type"]), ("result", "Array/Properties"))
        self.assertEqual([item["value"] for item in output["value"]], [f"vm-{n}" for n in range(103, 125, 3)])
        self.assertEqual(output["value"][0], {"value": "vm-103", "label": "sim-vm-03"})
        self.assertEqual(execution["logs"][0]["message"], "Début de fr.acme.simulateur/listePerimetre")
        self.assertEqual(self.call("GET", f"/api/executions/{execution['id']}")["state"], "completed")

    def test_workflow_with_dependent_inputs_is_configured_and_executed(self) -> None:
        line = self.create_line("workflow", "sim-entrees-cascade", "Workflow à entrées dépendantes")
        actions = self.call("GET", "/api/admin/vro/actions", params={"q": "listePerimetre"})["items"]
        inputs = {field["name"]: field for field in line["inputs"]}
        self.assertEqual(inputs["perimetre"]["source"]["kind"], "free")
        # La liste de « vm » vient d'une action vRO alimentée par la valeur de « perimetre ».
        self.assertEqual(inputs["vm"]["source"]["kind"], "action")
        self.assertEqual(inputs["vm"]["source"]["action_id"], actions[0]["id"])
        self.assertEqual(inputs["vm"]["source"]["action_params"], {"perimetre": "$perimetre"})

        options_url = f"/api/lines/{line['id']}/inputs/vm/options"
        waiting = self.call("POST", options_url, json={"values": {}})
        self.assertEqual((waiting["items"], waiting["waiting_for"]), ([], ["perimetre"]))
        options = self.call("POST", options_url, json={"values": {"perimetre": "equipe-a"}})
        self.assertEqual(options["waiting_for"], [])
        self.assertEqual(options["items"][0], {"value": "vm-103", "label": "sim-vm-03"})
        self.assertEqual(len(options["items"]), 8)
        filtered = self.call("POST", options_url, json={"values": {"perimetre": "equipe-a"}, "query": "vm-06"})
        self.assertEqual([item["value"] for item in filtered["items"]], ["vm-106"])

        started = self.call("POST", f"/api/lines/{line['id']}/execute",
                            json={"inputs": {"perimetre": "equipe-a", "vm": "vm-103"}})
        self.assertEqual(started["state"], "running")
        execution = self.wait_for(started["id"])
        self.assertEqual(execution["state"], "completed", execution)
        self.assertIsNone(execution["error"])
        self.assertEqual(execution["outputs"], [
            {"name": "resultat", "type": "Properties", "value": {"perimetre": "equipe-a", "vm": "vm-103"}}])
        messages = [entry["message"] for entry in execution["logs"]]
        self.assertEqual((messages[0], messages[-1]), ("Début de sim-entrees-cascade", "Fin de sim-entrees-cascade"))
        self.assertEqual({entry["origin"] for entry in execution["logs"]}, {"workflow"})

    def test_workflow_with_an_inventory_object_input(self) -> None:
        line = self.create_line("workflow", "sim-entree-objet-inventaire", "Workflow à objet d'inventaire")
        (field,) = line["inputs"]
        self.assertEqual((field["source"]["kind"], field["source"]["catalog_type"]), ("catalog", "VC:VirtualMachine"))

        found = self.call("GET", "/api/admin/vro/catalog", params={"type": "VC:VirtualMachine", "q": "sim-vm-03"})
        options = self.call("POST", f"/api/lines/{line['id']}/inputs/vm/options",
                            json={"values": {}, "query": "sim-vm-03"})
        self.assertEqual([item["label"] for item in found], ["sim-vm-03"])
        self.assertEqual(options["items"], found)
        machine = options["items"][0]["value"]
        self.assertEqual((machine["type"], machine["displayValue"]), ("VC:VirtualMachine", "sim-vm-03"))

        started = self.call("POST", f"/api/lines/{line['id']}/execute", json={"inputs": {"vm": machine}})
        execution = self.wait_for(started["id"])
        self.assertEqual(execution["state"], "completed", execution)
        (output,) = execution["outputs"]
        self.assertEqual(output["type"], "VC:VirtualMachine")
        self.assertEqual(output["value"]["id"], machine["id"])

    def test_configuration_is_exported_and_imported(self) -> None:
        line = self.create_line("action", "listePerimetre", "Liste exportée")
        before = self.call("GET", f"/api/lines/{line['id']}")
        exported = self.call("GET", "/api/admin/config/export")
        self.assertIn("Liste exportée", exported)
        self.call("DELETE", f"/api/admin/lines/{line['id']}")
        self.assertNotIn(line["id"], [item["id"] for item in self.call("GET", "/api/admin/lines")])

        self.call("POST", "/api/admin/config/import", json={"content": exported, "mode": "merge"})
        restored = self.call("GET", f"/api/lines/{line['id']}")
        self.assertEqual((restored["name"], restored["inputs"]), (before["name"], before["inputs"]))
        execution = self.call("POST", f"/api/lines/{line['id']}/execute", json={"inputs": {"perimetre": "equipe-b"}})
        self.assertEqual(execution["state"], "completed", execution)
        self.assertEqual(execution["outputs"][0]["value"][0]["value"], "vm-101")

    def test_failed_workflow_reports_the_vro_error(self) -> None:
        line = self.create_line("workflow", "sim-echec-script", "Workflow en échec")
        started = self.call("POST", f"/api/lines/{line['id']}/execute", json={"inputs": {}})
        execution = self.wait_for(started["id"])
        self.assertEqual(execution["state"], "failed", execution)
        self.assertEqual(execution["error"]["code"], "vro_workflow_failed")
        self.assertEqual(execution["error"]["message"], "Erreur de script simulée")
        self.assertEqual(execution["logs"][-1]["severity"], "error")

    def test_running_workflow_is_canceled(self) -> None:
        line = self.create_line("workflow", "sim-annulable", "Workflow annulable")
        started = self.call("POST", f"/api/lines/{line['id']}/execute", json={"inputs": {}})
        self.assertEqual(started["state"], "running")
        canceled = self.call("POST", f"/api/executions/{started['id']}/cancel")
        self.assertEqual(canceled["state"], "canceled", canceled)
        self.assertEqual(canceled["logs"][-1]["message"], "Exécution annulée")
        self.assertEqual(self.wait_for(started["id"])["state"], "canceled")
        again = self.client.post(f"/api/executions/{started['id']}/cancel")
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "not_running"))


@REQUIRED
class MandateWithoutMockTest(unittest.TestCase):
    def test_connection_error_when_the_mock_is_not_running(self) -> None:
        # Aucun mock n'écoute : c'est le cas d'un déploiement mock sans le mock d'OAP.
        with mandate(f"http://127.0.0.1:{free_port()}") as client:
            call(client, "POST", "/api/session/login", json=ADMIN)
            result = call(client, "POST", "/api/admin/vcfa/test")
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["steps"][-1]["error"]["code"], "vcfa_unreachable")


if __name__ == "__main__":
    unittest.main()
