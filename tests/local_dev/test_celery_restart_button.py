"""The "Restart Celery" button restarts an app's Celery pods and nothing else.

tiltlib.star's celery_restart_button deletes the pods CELERY_POD_SELECTOR
matches in the app's namespace. The label comes from the shared service
component, and `kubectl delete pod -l` succeeds when it matches nothing, so a
rename there would leave a button that does nothing, with no error.
"""

import re
from pathlib import Path

import pytest

from tests.local_dev.program_render import DEPLOYMENT, render_program

REPO = Path(__file__).parents[2]
APPS = sorted(
    p.parent.parent.name for p in (REPO / "local-dev/apps").glob("*/pulumi/Pulumi.yaml")
)
IMAGE = "registry.test/app:tilt-1"


def _assigned(path: Path, name: str) -> str:
    (value,) = re.findall(rf"^{name} = ['\"](.+)['\"]$", path.read_text(), re.MULTILINE)
    return value


@pytest.mark.parametrize("app", APPS)
def test_the_button_selects_the_deployments_beside_the_webapp_that_run_the_app_image(
    app, tmp_path, monkeypatch
):
    tiltfile = REPO / "local-dev/apps" / app / "Tiltfile"
    key, value = _assigned(
        REPO / "local-dev/tiltlib.star", "CELERY_POD_SELECTOR"
    ).split("=")
    mocks = render_program(app, tmp_path, monkeypatch, environ={"TILT_IMAGE_0": IMAGE})
    deployments = [inputs for typ, _, inputs in mocks.resources if typ == DEPLOYMENT]
    templates = {d["metadata"]["name"]: d["spec"]["template"] for d in deployments}
    selected = {
        name
        for name, template in templates.items()
        if template["metadata"]["labels"].get(key) == value
    }
    # The button looks for the pods in the namespace named after the app.
    assert {
        d["metadata"]["namespace"]
        for d in deployments
        if d["metadata"]["name"] in selected
    } <= {app}
    beside_the_webapp = {
        name
        for name, template in templates.items()
        if name != _assigned(tiltfile, "DEPLOY_NAME")
        and any(c["image"] == IMAGE for c in template["spec"]["containers"])
    }
    assert selected == beside_the_webapp
    assert ("celery_restart_button(" in tiltfile.read_text()) == bool(selected)
