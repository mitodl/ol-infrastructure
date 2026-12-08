"""The Vault and Consul AMIs must build the Renovate-managed pin.

A `hashicorp-release` resource builds the newest HashiCorp release instead,
which bypasses Renovate's review and minimumReleaseAge cooldown.
"""

import json

import pytest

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
