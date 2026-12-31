from app.models import Deployment, Project, ResourceProperties


def test_project_identifiers_are_exposed_as_anonymous_properties():
    project = Project.model_validate({
        "id": "project",
        "teamId": "user-1",
        "name": "Project",
        "appId": "service-1",
        "orgId": "org",
        "customProperties": {"ACME.team": "user-1", "ACME.app": "service-1"},
    })
    assert project.customProperties == {
        "ACME.userId": "user-1",
        "ACME.serviceId": "service-1",
    }


def test_site_aliases_are_consistent_in_deployments_and_resources():
    deployment = Deployment.model_validate({
        "id": "deployment",
        "name": "Deployment",
        "orgId": "org",
        "inputs": {"informations": {"site": "A"}},
    })
    assert deployment.inputs.informations["site"] == "siteA"
    assert ResourceProperties.model_validate({"site": "B"}).model_dump(mode="json")["site"] == "siteB"


def test_workflow_inputs_do_not_acquire_vm_defaults_on_reload():
    payload = {
        "id": "deployment",
        "name": "Workflow",
        "orgId": "org",
        "inputs": {"serviceName": "service", "configuration": {"tier": "standard"}},
    }
    first = Deployment.model_validate(payload).model_dump(mode="json")
    second = Deployment.model_validate(first).model_dump(mode="json")
    assert second["inputs"] == payload["inputs"]
