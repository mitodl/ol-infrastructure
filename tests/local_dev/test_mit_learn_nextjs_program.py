"""Render the local mit-learn-nextjs program under mocks; pin what matches deployed."""

import functools

from ol_infrastructure.applications.mit_learn_nextjs import definition
from ol_infrastructure.lib.local_dev_program import (
    CA_BUNDLE_CONFIGMAP,
    CA_BUNDLE_DIR,
    CA_BUNDLE_FILE,
    MANAGED_BY_LABEL,
)
from tests.local_dev.program_render import (
    DEPLOYMENT,
    SECRET_TYPE,
    SERVICE,
    literal_env,
    render_program,
)
from tests.local_dev.program_render import one as _one

NAME = "mitlearn-nextjs"
NAMESPACE = "mit-learn"
ANALYTICS_FLAGS = {
    "NEXT_PUBLIC_FEATURE_b2b_analytics_dashboard",  # pragma: allowlist secret
    "NEXT_PUBLIC_FEATURE_b2b_learner_analytics",  # pragma: allowlist secret
}

_render = functools.partial(render_program, "mit-learn-nextjs")


def _env(mocks):
    return literal_env(_one(mocks, DEPLOYMENT, NAME))


def _container(mocks):
    return _one(mocks, DEPLOYMENT, NAME)["spec"]["template"]["spec"]["containers"][0]


def test_the_definitions_environment_is_rendered_with_local_hosts(
    tmp_path, monkeypatch
):
    env = _env(_render(tmp_path, monkeypatch, root_domain="example.test"))
    assert definition.LOCAL_AND_DEPLOYED_ENV.items() <= env.items()
    assert env["NEXT_PUBLIC_ORIGIN"] == "https://learn.example.test"
    assert env["NEXT_PUBLIC_MITOL_API_BASE_URL"] == "https://api.learn.example.test"
    assert env["NEXT_PUBLIC_MITX_ONLINE_BASE_URL"] == (
        "https://api.learn.example.test/mitxonline"
    )
    assert env["NEXT_PUBLIC_LEARN_AI_SUPPORT_ENDPOINT"] == (
        "https://api.learn.example.test/ai/http/support_agent/"
    )
    assert env["NEXT_PUBLIC_MITX_ONLINE_LEGACY_BASE_URL"] == (
        "https://mitxonline.example.test"
    )
    # The local mit-learn's and learn-ai's CSRF cookies.
    assert env["NEXT_PUBLIC_CSRF_COOKIE_NAME"] == "csrftoken"
    assert env["NEXT_PUBLIC_LEARN_AI_CSRF_COOKIE_NAME"] == "learn_ai_csrftoken"


def test_no_deployed_only_value_leaks_into_the_local_env(tmp_path, monkeypatch):
    """Everything is the definition's or one of the program's local values.

    Grow LOCAL_ONLY only with a variable next dev or the local cluster needs.
    """
    local_only = {"PORT", "HOSTNAME", "NODE_EXTRA_CA_CERTS"}
    env = _env(_render(tmp_path, monkeypatch))
    shared = set(
        definition.environment_variables(
            definition.MitLearnNextjsBindings(
                origin="o",
                api_base_url="a",
                mitxonline_legacy_base_url="m",
                csrf_cookie_name="c",
                learn_ai_csrf_cookie_name="l",
            )
        )
    )
    assert set(env) == shared | local_only
    assert env["NODE_EXTRA_CA_CERTS"] == CA_BUNDLE_FILE


def test_contact_us_is_on_only_while_learn_ai_runs(tmp_path, monkeypatch):
    env = _env(_render(tmp_path / "off", monkeypatch))
    assert "NEXT_PUBLIC_FEATURE_contact_us" not in env
    env = _env(
        _render(
            tmp_path / "on",
            monkeypatch,
            environ={"LOCAL_DEV_LEARN_AI_ENABLED": "true"},
        )
    )
    assert env["NEXT_PUBLIC_FEATURE_contact_us"] == "True"


def test_the_analytics_api_is_wired_only_while_it_runs(tmp_path, monkeypatch):
    env = _env(_render(tmp_path / "off", monkeypatch))
    assert env["NEXT_PUBLIC_ANALYTICS_API_BASE_URL"] == ""
    assert not ANALYTICS_FLAGS & set(env)
    env = _env(
        _render(
            tmp_path / "on",
            monkeypatch,
            environ={"LOCAL_DEV_ANALYTICS_API_ENABLED": "true"},
        )
    )
    assert env["NEXT_PUBLIC_ANALYTICS_API_BASE_URL"] == (
        "https://analytics.learn.mit.test"
    )
    assert {name: env[name] for name in ANALYTICS_FLAGS} == dict.fromkeys(
        ANALYTICS_FLAGS, "True"
    )


def test_the_workload_is_the_local_shape_in_mit_learns_namespace(tmp_path, monkeypatch):
    mocks = _render(tmp_path, monkeypatch)
    deployment = _one(mocks, DEPLOYMENT, NAME)
    labels = {"app": NAME} | MANAGED_BY_LABEL
    assert deployment["metadata"]["namespace"] == NAMESPACE
    assert deployment["metadata"]["labels"] == labels
    assert deployment["spec"]["selector"]["matchLabels"] == labels
    service = _one(mocks, SERVICE, NAME)
    assert service["metadata"]["namespace"] == NAMESPACE
    assert service["spec"]["selector"] == labels
    assert service["spec"]["ports"][0]["port"] == 3000
    # No Secret: deployed, the frontend's two secret keys are optional refs.
    assert not [i for t, _, i in mocks.resources if t == SECRET_TYPE]
    # The mocks record transforms rather than run them.
    for typ in (DEPLOYMENT, SERVICE):
        (transform,) = mocks.transforms[typ]
        assert getattr(transform, "func", transform).__name__ == "await_policy"
    pod = deployment["spec"]["template"]["spec"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    (mount,) = pod["containers"][0]["volumeMounts"]
    assert mount["mountPath"] == CA_BUNDLE_DIR
    assert volumes[mount["name"]]["configMap"]["name"] == CA_BUNDLE_CONFIGMAP


def test_the_image_is_the_one_tilt_built_or_the_pinned_published_one(
    tmp_path, monkeypatch
):
    built = _container(
        _render(
            tmp_path / "a",
            monkeypatch,
            environ={
                "TILT_IMAGE_0": "localhost:5001/mitodl/mit-learn-nextjs-app:tilt-1"
            },
        )
    )
    assert built["image"] == "localhost:5001/mitodl/mit-learn-nextjs-app:tilt-1"
    pinned = _container(
        _render(
            tmp_path / "b",
            monkeypatch,
            environ={
                "LOCAL_DEV_PREBUILT_IMAGE_TAGS": (
                    '{"mitodl/mit-learn-nextjs-app": "abc123"}'
                )
            },
        )
    )
    assert pinned["image"] == "mitodl/mit-learn-nextjs-app:abc123"


def test_the_memory_limit_is_stack_config(tmp_path, monkeypatch):
    resources = _container(_render(tmp_path / "a", monkeypatch))["resources"]
    assert resources["limits"] == {"memory": "6Gi"}
    resources = _container(
        _render(tmp_path / "b", monkeypatch, config={"nextjs:memory_limit": "8Gi"})
    )["resources"]
    assert resources["limits"] == {"memory": "8Gi"}
    assert resources["requests"] == {"cpu": "100m", "memory": "512Mi"}
