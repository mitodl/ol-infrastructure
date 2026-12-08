"""HashiCorp binaries must come from a Renovate-managed pin, never the newest release.

A `hashicorp-release` resource builds the newest HashiCorp release instead, which
bypasses Renovate's review and minimumReleaseAge cooldown. Two checks:

- The Vault and Consul AMI pipelines read their version from the pin file.
- No pipeline anywhere under `ol_concourse.pipelines` uses such a resource, so a
  future HashiCorp product can't reintroduce the pattern.
"""

import importlib
import json
import pkgutil

import pytest
from ol_concourse.lib.models.pipeline import Pipeline

import ol_concourse.pipelines
from ol_concourse.pipelines.infrastructure.consul.pipeline import consul_pipeline
from ol_concourse.pipelines.infrastructure.vault.pipeline import vault_pipeline


@pytest.mark.parametrize(
    ("pipeline", "var"),
    [(vault_pipeline, "VAULT_VERSION"), (consul_pipeline, "CONSUL_VERSION")],
)
def test_ami_build_reads_the_version_pin(pipeline, var):
    """No release resource, and the build job reads the git-checked-out pin."""
    definition = json.loads(pipeline.model_dump_json(exclude_none=True, by_alias=True))

    assert not [r for r in definition["resources"] if r["type"] == "hashicorp-release"]
    assert not [
        t
        for t in definition.get("resource_types", [])
        if t["name"] == "hashicorp-release"
    ]
    (build,) = [j for j in definition["jobs"] if j["name"] == "build-packer-template"]
    (put,) = [
        s
        for step in build["plan"]
        for s in step.get("in_parallel", [])
        if s.get("put") == "packer-build"
    ]
    assert put["params"]["env_vars_from_files"] == {
        var: f"ol-infrastructure-packer/src/bridge/lib/version_pins/{var}"
    }


def _module_level_pipelines():
    for module_info in pkgutil.walk_packages(
        ol_concourse.pipelines.__path__, f"{ol_concourse.pipelines.__name__}."
    ):
        if module_info.name.endswith("__main__"):
            continue
        module = importlib.import_module(module_info.name)
        for attr, value in vars(module).items():
            if isinstance(value, Pipeline):
                yield f"{module_info.name}.{attr}", value


def test_no_pipeline_builds_the_newest_hashicorp_release():
    """No pipeline may use a `hashicorp-release` resource.

    shortcut: only module-level `Pipeline` objects are checked, not pipelines built
    inside functions; extend this if a new pipeline is built that way.
    """
    pipelines = dict(_module_level_pipelines())
    assert pipelines, "found no pipelines to check"
    offenders = [
        name
        for name, pipeline in pipelines.items()
        if any(r.type == "hashicorp-release" for r in pipeline.resources or [])
    ]
    assert not offenders
