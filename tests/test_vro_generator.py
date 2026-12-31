import copy
import random
import unittest

from app import vro_generator as generator

CONTEXT = generator.Context(
    workflows=[("4f1a8b8e-0c1d-4d6a-9f50-0a1b2c3d4e5f", "Sous-workflow réseau")],
    actions=[("fr.acme.library.vm", "getVmName"), ("fr.acme.library.network", "allocateIp")],
    configurations=[("6b2f8a3c-1d4e-4f5a-8b6c-7d8e9f0a1b2c", "Paramètres", "endpoint", "string")],
)


class VroGeneratorTests(unittest.TestCase):
    def test_workflows_are_valid_at_every_level_and_cover_all_item_types(self):
        types = set()
        for level in generator.LEVELS:
            for seed in range(25):
                wf = generator.new_workflow(random.Random(seed), f"wf-{seed}", CONTEXT, level=level,
                                            catalog=seed % 3 == 0)
                self.assertEqual(generator.check_workflow(wf), [], (level, seed))
                metrics = generator.workflow_metrics(wf)
                self.assertEqual(metrics["level"], level, (level, seed))
                types.update(metrics["types"])
        self.assertEqual(
            types, {"task", "end", "condition", "custom-condition", "switch", "foreach", "link", "multiple"}
        )

    def test_catalog_workflow_keeps_the_form_parameters(self):
        rng = random.Random(4)
        wf = generator.new_workflow(rng, "wf-catalog", CONTEXT, level="simple", catalog=True)
        for _ in range(150):
            wf, _info = generator.mutate_workflow(rng, wf, CONTEXT)
        self.assertLessEqual({"serviceName", "tier"}, {param["name"] for param in wf["input"]["param"]})
        self.assertIn("result", [param["name"] for param in wf["output"]["param"]])

    def test_mutations_keep_workflows_valid_and_change_shape(self):
        rng = random.Random(7)
        wf = generator.new_workflow(rng, "wf-mutated", CONTEXT, level="moyen")
        original = copy.deepcopy(wf)
        operations, structural = set(), 0
        for index in range(300):
            before, snapshot = wf, copy.deepcopy(wf)
            wf, info = generator.mutate_workflow(rng, wf, CONTEXT)
            self.assertEqual(before, snapshot, "the input workflow must not be modified in place")
            self.assertEqual(generator.check_workflow(wf), [], (index, info))
            self.assertNotEqual(wf["version"], before["version"])
            operations.add(info["operation"])
            structural += info["structural"]
        self.assertGreater(structural, 50)
        self.assertGreater(len(operations), 5)
        self.assertNotEqual(generator.workflow_metrics(wf)["types"], generator.workflow_metrics(original)["types"])
        self.assertLessEqual(len(wf["workflow-item"]), generator.MAX_ITEMS)

    def test_generation_is_deterministic(self):
        first = generator.new_workflow(random.Random("seed"), "wf", CONTEXT)
        self.assertEqual(first, generator.new_workflow(random.Random("seed"), "wf", CONTEXT))
        action = generator.new_action(random.Random("seed"), "a", "fr.acme.module", "doIt")
        self.assertEqual(action, generator.new_action(random.Random("seed"), "a", "fr.acme.module", "doIt"))

    def test_actions_and_resources_evolve(self):
        rng = random.Random(3)
        action = generator.new_action(rng, "a", "fr.acme.module", "doIt", level="complexe")
        self.assertEqual(action["fqn"], "fr.acme.module/doIt")
        for _ in range(100):
            before = action
            action, info = generator.mutate_action(rng, action)
            self.assertNotEqual(action["version"], before["version"], info)
        bodies = {
            "image/png": b"\x89PNG\r\n\x1a\n", "image/gif": b"GIF89a", "text/xml": b"<?xml",
        }
        for mime, header in bodies.items():
            resource = generator.new_resource(rng, f"r-{mime}", "c", mime=mime)
            self.assertTrue(generator.resource_body(resource).startswith(header), mime)
            changed, _info = generator.mutate_resource(rng, resource)
            self.assertEqual(changed["mime-type"], mime)
            self.assertTrue(generator.resource_body(changed).startswith(header), mime)
        csv = generator.new_resource(rng, "r-csv", "c", mime="text/csv")
        self.assertGreater(generator.resource_body(csv).count(b"\n"), 1)


if __name__ == "__main__":
    unittest.main()
