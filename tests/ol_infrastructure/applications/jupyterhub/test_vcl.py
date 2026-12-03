"""Guard the edge's static-request rule against the bucket's key scheme.

The falco suite in ``tests/vcl/jupyterhub/`` runs the VCL. These check what it
cannot: that the pattern in the VCL selects the files the image build publishes,
under the keys it publishes them at.
"""

import re

import pytest

from ol_concourse.pipelines.container_images.scripts.publish_jupyter_static import (
    object_key,
)
from ol_infrastructure.applications.jupyterhub.vcl import (
    APISIX_BACKEND,
    STATIC_BUCKET_BACKEND,
    STATIC_REQUEST_PATTERN,
    jupyterhub_snippets,
)
from ol_infrastructure.lib.fastly import fastly_backend_identifier

LAB = "jupyterlab-4.4.5.data/data/share/jupyter/lab/static"
EXTENSIONS = "jupyterlab_widgets-3.0.15.data/data/share/jupyter/labextensions"


def bucket_key(url_path: str) -> str | None:
    """Return the object key the edge asks the bucket for, or None if it passes."""
    match = re.search(STATIC_REQUEST_PATTERN, url_path)
    return match.group(1) if match else None


@pytest.mark.parametrize(
    "wheel_path",
    [
        f"{LAB}/4105.5144c29f0bbce103fec4.js",
        f"{LAB}/main.0123456789abcdef.js",
        f"{LAB}/1cb1c39ea642f26a4dfe.woff",
        f"{LAB}/third-party-licenses.5144c29f0bbce103fec4.json",
        f"{LAB}/style_index_js-0123456789abcdef0123.css",
        "notebook/static/notebook_core.b4f6d2e7a1c3905f8e21.js",
        "notebook/static/4105.5144c29f0bbce103fec4.js.map",
        f"{EXTENSIONS}/@jupyter-widgets/jupyterlab-manager/static/835.0a1b2c3d4e5f6a7b8c9d.js",
        f"{EXTENSIONS}/jupyterlab_pygments/static/remoteEntry.0123456789abcdef0123.js",
    ],
)
def test_every_published_file_is_asked_for_at_its_key(wheel_path):
    key = object_key(wheel_path)
    assert key is not None
    assert bucket_key(f"/user/0f3a9c1e/{key}") == key


@pytest.mark.parametrize(
    "wheel_path",
    [
        f"{LAB}/index.html",
        f"{LAB}/package.json",
        f"{LAB}/main.0123456789abcde.js",  # 15 characters
        f"{LAB}/main.0123456789ABCDEF.js",
        "notebook/static/favicon.ico",
        f"{EXTENSIONS}/@jupyter-widgets/jupyterlab-manager/package.json",
    ],
)
def test_a_file_the_build_skips_is_not_asked_for(wheel_path):
    assert object_key(wheel_path) is None
    relative = wheel_path.replace(LAB, "static/lab").replace(
        EXTENSIONS, "lab/extensions"
    )
    relative = relative.replace("notebook/static", "static/notebook")
    assert bucket_key(f"/user/0f3a9c1e/{relative}") is None


@pytest.mark.parametrize(
    "url_path",
    [
        # jupyter_server/static is never published, hashed name or not
        "/user/u1/static/style/bootstrap.0123456789abcdef.css",
        "/user/u1/static/0123456789abcdef.js",
        "/hub/static/js/home.0123456789abcdef.js",
        "/static/lab/4105.5144c29f0bbce103fec4.js",
        "/user/u1/extra/static/lab/4105.5144c29f0bbce103fec4.js",
        "/user//static/lab/4105.5144c29f0bbce103fec4.js",
        "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js/",
        "/user/u1/api/contents/4105.5144c29f0bbce103fec4.js",
        "/prefix/user/u1/static/lab/4105.5144c29f0bbce103fec4.js",
    ],
)
def test_other_paths_never_reach_the_bucket(url_path):
    assert bucket_key(url_path) is None


def test_the_key_does_not_depend_on_the_learner():
    path = "static/notebook/notebook_core.b4f6d2e7a1c3905f8e21.js"
    assert bucket_key(f"/user/alice/{path}") == bucket_key(f"/user/bob/{path}") == path


def test_pattern_survives_a_vcl_string():
    """A VCL "..." string reads % as a hex escape and keeps backslashes as written."""
    assert "%" not in STATIC_REQUEST_PATTERN
    assert "\\" not in STATIC_REQUEST_PATTERN
    assert '"' not in STATIC_REQUEST_PATTERN


@pytest.mark.parametrize("backend", [APISIX_BACKEND, STATIC_BUCKET_BACKEND])
def test_backend_names_are_the_identifiers_the_vcl_uses(backend):
    assert fastly_backend_identifier(backend) == f"F_{backend}"
    assert any(f"F_{backend}" in snippet.content for snippet in jupyterhub_snippets())


def test_only_the_bucket_branch_reaches_a_cache_lookup():
    """Every other exit from vcl_recv is a pass, an upgrade or an error."""
    recv = next(s for s in jupyterhub_snippets() if s.type == "recv").content
    assert recv.count("return (lookup);") == 1
    before_lookup = recv[: recv.index("return (lookup);")]
    backend_set = before_lookup[before_lookup.rindex("set req.backend") :]
    assert backend_set.startswith(f"set req.backend = F_{STATIC_BUCKET_BACKEND};")
    assert recv.rstrip().endswith("return (pass);")
