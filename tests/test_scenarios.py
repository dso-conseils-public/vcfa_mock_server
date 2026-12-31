import unittest

from app.scenarios import build_scenarios


class ScenarioTests(unittest.TestCase):
    def test_scenarios_are_reproducible_and_linked(self):
        project = {"id": "project-1", "name": "Project"}
        data = build_scenarios(project, "org-1")
        self.assertEqual(data, build_scenarios(project, "org-1"))
        deployments = {item["id"]: item for item in data["deployments"]}
        resources = {item["id"]: item for item in data["resources"]}
        self.assertEqual({item["type"] for item in resources.values()}, {"Cloud.vSphere.Machine"})
        self.assertIn("MISSING", {item["syncStatus"] for item in resources.values()})
        self.assertTrue(any(item["deleted"] for item in deployments.values()))
        self.assertTrue(any(len(item["resources"]) > 1 for item in deployments.values()))
        for request in data["requests"]:
            self.assertIn(request["deploymentId"], deployments)
            for resource_id in request["resourceIds"]:
                self.assertIn(resource_id, resources)
                self.assertEqual(
                    resources[resource_id]["deployment"]["id"], request["deploymentId"]
                )
