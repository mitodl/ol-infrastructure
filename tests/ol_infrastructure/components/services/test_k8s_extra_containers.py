"""Tests for OLApplicationK8s-related configuration helpers.

This module verifies:
1. GranianConfig.static_path_mounts produces correct granian args
2. OLApplicationK8sCeleryBeatConfig.application_name is propagated correctly
3. Default values and simple overrides on OLApplicationK8s*Config data models
   behave as expected
4. validate_no_duplicate_metrics_port catches all three duplication paths:
   - extra_container_ports with name='metrics' or same port number
   - extra_sidecar_containers with name='metrics' or same port number
   - application_port == metrics_port

Note:
    Most of these tests operate at the configuration/model level and do not
    instantiate OLApplicationK8s or assert on full Kubernetes pod specs (e.g.,
    sidecars, init containers, volumes, or pod_security_context), nor do they
    assert on autoscaling resources such as HPAs or KEDA ScaledObjects. The
    exceptions are test_default_container_annotation_set_to_app_container, which
    instantiates OLApplicationK8s under Pulumi mocks to verify the Deployment's
    pod template annotations, and the container_security_context tests at the
    end of the module, which assert on the rendered container specs.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

import pulumi

# Python 3.14+ compatibility
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())


class K8sMocks(pulumi.runtime.Mocks):
    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        return [args.name + "_id", args.inputs]

    def call(self, args: pulumi.runtime.MockCallArgs):  # noqa: ARG002
        return {}


pulumi.runtime.set_mocks(K8sMocks())

import pulumi_kubernetes as kubernetes  # noqa: E402
import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from bridge.lib.magic_numbers import (  # noqa: E402
    DEFAULT_NGINX_PORT,
    DEFAULT_WSGI_PORT,
)
from ol_infrastructure.components.services.k8s import (  # noqa: E402
    GranianConfig,
    OLApplicationK8s,
    OLApplicationK8sCeleryBeatConfig,
    OLApplicationK8sCeleryRedisConfig,
    OLApplicationK8sCeleryWorkerConfig,
    OLApplicationK8sConfig,
    OLApplicationK8sKedaWebappScalingConfig,
    default_probe_configs,
)

# ─── Helpers ──────────────────────────────────────────────────────────────────


def _base_config(**overrides) -> OLApplicationK8sConfig:
    """Return a minimal OLApplicationK8sConfig suitable for testing."""
    defaults: dict[str, Any] = {
        "application_name": "myapp",
        "application_namespace": "myapp-ns",
        "application_image_repository": "registry.example.com/myapp",
        "application_docker_tag": "latest",
        "application_security_group_id": pulumi.Output.from_input("sg-test"),
        "application_security_group_name": pulumi.Output.from_input("myapp-sg"),
        "application_service_account_name": "myapp-sa",
        "application_lb_service_name": "myapp-service",
        "application_lb_service_port_name": "http",
        "application_config": {},
        "env_from_secret_names": ["myapp-secret"],
        "vault_k8s_resource_auth_name": "myapp-vault-auth",
        "project_root": "/tmp/myapp",  # noqa: S108
        "import_nginx_config": False,
        "k8s_global_labels": {
            "ol.mit.edu/application": "myapp",
            "ol.mit.edu/environment": "qa",
        },
        "celery_redis_config": OLApplicationK8sCeleryRedisConfig(
            host=pulumi.Output.from_input("redis.example.com"),
            password="hunter2",  # pragma: allowlist secret
        ),
    }
    defaults.update(overrides)
    return OLApplicationK8sConfig(**defaults)


# ─── GranianConfig.static_path_mounts ─────────────────────────────────────────


def test_granian_config_no_static_path_mounts():
    gc = GranianConfig(application_module="myapp.wsgi:application")
    args = gc.build_args()
    assert "--static-path-mount" not in args


def test_granian_config_single_static_path_mount():
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_mounts=["/staticfiles"],
    )
    args = gc.build_args()
    idx = args.index("--static-path-mount")
    assert args[idx + 1] == "/staticfiles"
    assert args.count("--static-path-mount") == 1


def test_granian_config_multiple_static_path_mounts_without_routes_raises():
    """Granian requires one --static-path-route per mount once there's more than
    one, or it raises ConfigurationError('static_path') at container startup
    rather than sharing a default route. Catch it at synth time instead.
    """
    with pytest.raises(ValidationError):
        GranianConfig(
            application_module="myapp.wsgi:application",
            static_path_mounts=["/static", "/media"],
        )


def test_granian_config_static_path_mounts_before_log_level():
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_mounts=["/static"],
    )
    args = gc.build_args()
    mount_idx = args.index("--static-path-mount")
    log_idx = args.index("--log-level")
    assert mount_idx < log_idx


# ─── GranianConfig.static_path_routes ─────────────────────────────────────────


def test_granian_config_no_static_path_routes():
    gc = GranianConfig(application_module="myapp.wsgi:application")
    assert "--static-path-route" not in gc.build_args()


def test_granian_config_multiple_static_path_mounts_with_routes():
    """Two mounts serving two genuinely distinct routes -- the shape gap 1 in
    docs/plans/remove-nginx-sidecar.md needed for mit_learn's /media/* --
    not a priority-ordered fallback within one route (Granian has none, see
    the static_path_routes field docstring).
    """
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_mounts=["/src/staticfiles", "/src/django_media"],
        static_path_routes=["/static", "/media"],
    )
    args = gc.build_args()
    assert args.count("--static-path-mount") == 2
    assert args.count("--static-path-route") == 2
    mount_indices = [i for i, a in enumerate(args) if a == "--static-path-mount"]
    route_indices = [i for i, a in enumerate(args) if a == "--static-path-route"]
    mounts = [args[i + 1] for i in mount_indices]
    routes = [args[i + 1] for i in route_indices]
    assert mounts == ["/src/staticfiles", "/src/django_media"]
    assert routes == ["/static", "/media"]


def test_granian_config_static_path_routes_length_mismatch_raises():
    with pytest.raises(ValidationError):
        GranianConfig(
            application_module="myapp.wsgi:application",
            static_path_mounts=["/src/staticfiles", "/src/django_media"],
            static_path_routes=["/static"],
        )


def test_granian_config_static_path_routes_before_log_level():
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_mounts=["/a", "/b"],
        static_path_routes=["/static", "/media"],
    )
    args = gc.build_args()
    assert args.index("--static-path-route") < args.index("--log-level")


# ─── GranianConfig.static_path_expires ────────────────────────────────────────


def test_granian_config_no_static_path_expires():
    """Omitted by default, so Granian keeps its own 86400 default."""
    gc = GranianConfig(application_module="myapp.wsgi:application")
    assert "--static-path-expires" not in gc.build_args()


def test_granian_config_static_path_expires_emitted():
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_mounts=["/staticfiles"],
        static_path_expires=315360000,
    )
    args = gc.build_args()
    idx = args.index("--static-path-expires")
    assert args[idx + 1] == "315360000"


def test_granian_config_static_path_expires_accepts_zero():
    """Zero is meaningful upstream -- it disables the Cache-Control header."""
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_expires=0,
    )
    args = gc.build_args()
    idx = args.index("--static-path-expires")
    assert args[idx + 1] == "0"


def test_granian_config_static_path_expires_rejects_negative():
    with pytest.raises(ValidationError):
        GranianConfig(
            application_module="myapp.wsgi:application",
            static_path_expires=-1,
        )


def test_granian_config_static_path_expires_before_log_level():
    gc = GranianConfig(
        application_module="myapp.wsgi:application",
        static_path_expires=60,
    )
    args = gc.build_args()
    assert args.index("--static-path-expires") < args.index("--log-level")


# ─── OLApplicationK8sCeleryBeatConfig.application_name ────────────────────────


def test_celery_beat_config_default_application_name():
    config = OLApplicationK8sCeleryBeatConfig()
    assert config.application_name == "main.celery:app"


def test_celery_beat_config_custom_application_name():
    config = OLApplicationK8sCeleryBeatConfig(application_name="lms.celery:app")
    assert config.application_name == "lms.celery:app"


# ─── OLApplicationK8sKedaWebappScalingConfig ──────────────────────────────────


def test_keda_webapp_config_defaults():
    cfg = OLApplicationK8sKedaWebappScalingConfig(
        triggers=[{"type": "prometheus", "metadata": {"query": "up"}}]
    )
    assert cfg.scale_up_stabilization_seconds == 60
    assert cfg.scale_down_stabilization_seconds == 300
    assert cfg.polling_interval == 60
    assert cfg.cooldown_period == 300
    assert cfg.trigger_authentication_name is None


def test_keda_webapp_config_with_auth_ref():
    cfg = OLApplicationK8sKedaWebappScalingConfig(
        triggers=[{"type": "prometheus", "metadata": {"query": "up"}}],
        trigger_authentication_name="grafana-cloud-auth",
    )
    assert cfg.trigger_authentication_name == "grafana-cloud-auth"


def test_keda_webapp_config_custom_behavior():
    cfg = OLApplicationK8sKedaWebappScalingConfig(
        triggers=[{"type": "cpu", "metadata": {"type": "AverageValue", "value": "4"}}],
        scale_up_stabilization_seconds=30,
        scale_down_stabilization_seconds=600,
        scale_down_percent=5,
        polling_interval=30,
        cooldown_period=120,
    )
    assert cfg.scale_up_stabilization_seconds == 30
    assert cfg.scale_down_stabilization_seconds == 600
    assert cfg.scale_down_percent == 5
    assert cfg.polling_interval == 30
    assert cfg.cooldown_period == 120


# ─── OLApplicationK8sConfig model fields ──────────────────────────────────────


def test_worker_startup_rss_requires_a_memory_limit():
    with pytest.raises(ValidationError, match="no 'memory' entry"):
        _base_config(
            resource_limits={"cpu": "1"},
            granian_config=GranianConfig(worker_startup_rss=600),
        )


def test_worker_startup_rss_with_memory_limit_is_accepted():
    cfg = _base_config(
        resource_limits={"memory": "3Gi"},
        granian_config=GranianConfig(worker_startup_rss=600),
    )
    assert cfg.granian_config is not None
    assert cfg.granian_config.worker_startup_rss == 600


def test_app_config_webapp_keda_config_field():
    cfg = _base_config(
        webapp_keda_config=OLApplicationK8sKedaWebappScalingConfig(
            triggers=[
                {"type": "cpu", "metadata": {"type": "AverageValue", "value": "4"}}
            ]
        )
    )
    assert cfg.webapp_keda_config is not None


def test_app_config_extra_sidecar_containers_default_empty():
    cfg = _base_config()
    assert cfg.extra_sidecar_containers == []


def test_app_config_extra_init_containers_default_empty():
    cfg = _base_config()
    assert cfg.extra_init_containers == []


def test_app_config_pod_security_context_default_none():
    cfg = _base_config()
    assert cfg.pod_security_context is None


def test_app_config_extra_volumes_default_empty():
    cfg = _base_config()
    assert cfg.extra_volumes == []


def test_app_config_extra_volume_mounts_default_empty():
    cfg = _base_config()
    assert cfg.extra_volume_mounts == []


def test_app_config_extra_init_volume_mounts_default_empty():
    cfg = _base_config()
    assert cfg.extra_init_volume_mounts == []


def test_app_config_pod_security_context_accepts_args():
    ctx = kubernetes.core.v1.PodSecurityContextArgs(
        run_as_user=1000,
        run_as_group=1000,
        fs_group=1000,
    )
    cfg = _base_config(pod_security_context=ctx)
    assert cfg.pod_security_context is ctx


def test_app_config_extra_volumes_accepts_volume_list():
    vol = kubernetes.core.v1.VolumeArgs(
        name="my-config",
        config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(name="my-configmap"),
    )
    cfg = _base_config(extra_volumes=[vol])
    assert len(cfg.extra_volumes) == 1


def test_app_config_extra_sidecar_accepts_container_list():
    sidecar = kubernetes.core.v1.ContainerArgs(
        name="vector",
        image="timberio/vector:latest-alpine",
    )
    cfg = _base_config(extra_sidecar_containers=[sidecar])
    assert len(cfg.extra_sidecar_containers) == 1


def test_app_config_extra_init_containers_accepts_container_list():
    init = kubernetes.core.v1.ContainerArgs(
        name="mkdir",
        image="busybox",
        command=["mkdir", "-p", "/data/exports"],
    )
    cfg = _base_config(extra_init_containers=[init])
    assert len(cfg.extra_init_containers) == 1


def test_app_config_extra_volume_mounts_accepts_mount_list():
    mount = kubernetes.core.v1.VolumeMountArgs(
        name="my-config",
        mount_path="/config",
    )
    cfg = _base_config(extra_volume_mounts=[mount])
    assert len(cfg.extra_volume_mounts) == 1


def test_app_config_extra_init_volume_mounts_accepts_mount_list():
    mount = kubernetes.core.v1.VolumeMountArgs(
        name="edxapp-config",
        mount_path="/edx/etc",
    )
    cfg = _base_config(extra_init_volume_mounts=[mount])
    assert len(cfg.extra_init_volume_mounts) == 1


# ─── OLApplicationK8sCeleryWorkerConfig.application_name ─────────────────────


def test_celery_worker_config_default_application_name():
    cfg = OLApplicationK8sCeleryWorkerConfig(
        queue_name="default",
    )
    assert cfg.application_name == "main.celery:app"


def test_celery_worker_config_custom_application_name():
    cfg = OLApplicationK8sCeleryWorkerConfig(
        queue_name="default",
        application_name="lms.celery:app",
    )
    assert cfg.application_name == "lms.celery:app"


# ─── Composed scenario: edxapp-like config ────────────────────────────────────


def test_edxapp_like_config_composes_cleanly():
    """Simulate a realistic edxapp config to catch any Pydantic validation errors."""
    cfg = _base_config(
        application_name="lms",
        import_nginx_config=False,
        granian_config=GranianConfig(
            application_module="lms.wsgi:application",
            static_path_mounts=["/openedx/staticfiles"],
            port=8000,
        ),
        pod_security_context=kubernetes.core.v1.PodSecurityContextArgs(
            run_as_user=1000,
            run_as_group=1000,
            fs_group=1000,
        ),
        extra_volumes=[
            kubernetes.core.v1.VolumeArgs(
                name="edxapp-config",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
        ],
        extra_volume_mounts=[
            kubernetes.core.v1.VolumeMountArgs(
                name="edxapp-config",
                mount_path="/edx/etc",
            ),
        ],
        extra_init_containers=[
            kubernetes.core.v1.ContainerArgs(
                name="config-aggregator",
                image="busybox",
                command=["sh", "-c", "cat /secrets/* > /edx/etc/lms.env.yml"],
            ),
        ],
        extra_sidecar_containers=[
            kubernetes.core.v1.ContainerArgs(
                name="vector",
                image="timberio/vector:latest-alpine",
            ),
        ],
        webapp_keda_config=OLApplicationK8sKedaWebappScalingConfig(
            triggers=[
                {
                    "type": "prometheus",
                    "metadata": {
                        "serverAddress": "https://prometheus.example.com",
                        "query": "sum(rate(django_http_requests_total[1m]))",
                        "threshold": "100",
                    },
                }
            ],
            trigger_authentication_name="grafana-cloud-triggerauth",
        ),
        celery_beat_config=OLApplicationK8sCeleryBeatConfig(
            application_name="lms.celery:app",
        ),
    )

    # Verify all new fields are correctly set
    assert cfg.pod_security_context is not None
    assert len(cfg.extra_volumes) == 1
    assert len(cfg.extra_volume_mounts) == 1
    assert len(cfg.extra_init_containers) == 1
    assert len(cfg.extra_sidecar_containers) == 1
    assert cfg.webapp_keda_config is not None
    assert (
        cfg.webapp_keda_config.trigger_authentication_name
        == "grafana-cloud-triggerauth"
    )
    assert cfg.celery_beat_config is not None
    assert cfg.celery_beat_config.application_name == "lms.celery:app"
    assert cfg.granian_config is not None
    assert "/openedx/staticfiles" in cfg.granian_config.static_path_mounts


# ─── celery beat application_name integration ──────────────────────────────────


def test_celery_beat_uses_custom_application_name():
    """Verify beat config application_name replaces the hardcoded default."""
    beat_cfg = OLApplicationK8sCeleryBeatConfig(application_name="lms.celery:app")
    # Just verify the config is constructed properly; the actual deployment
    # creation would require a full stack setup. The data model test above
    # is sufficient for unit testing this path.
    assert beat_cfg.application_name == "lms.celery:app"
    assert beat_cfg.application_name != "main.celery:app"


# ─── Deployment pod template annotations ──────────────────────────────────────


@pulumi.runtime.test
def test_default_container_annotation_set_to_app_container():
    """Deployment pod template must point kubectl exec/logs at the app container."""
    cfg = _base_config(application_name="myapp")
    app = OLApplicationK8s(cfg)

    def check(annotations):
        assert annotations["kubectl.kubernetes.io/default-container"] == "myapp-app"

    return app.application_deployment.spec.template.metadata.annotations.apply(check)


@pulumi.runtime.test
def test_optional_env_from_secrets_are_marked_optional():
    """optional_env_from_secret_names follow the required secrets, as optional"""
    cfg = _base_config(
        application_name="myapp", optional_env_from_secret_names=["myapp-opik"]
    )
    app = OLApplicationK8s(cfg)

    def check(containers):
        app_container = next(c for c in containers if c["name"] == "myapp-app")
        assert [
            (source["secret_ref"]["name"], source["secret_ref"].get("optional"))
            for source in app_container["env_from"]
        ] == [("myapp-secret", None), ("myapp-opik", True)]

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_config_hash_annotation_absent_without_sources():
    """No config-hash annotation when there's nothing to hash."""
    cfg = _base_config(application_name="myapp")
    app = OLApplicationK8s(cfg)

    def check(annotations):
        assert "ol.mit.edu/config-hash" not in annotations

    return app.application_deployment.spec.template.metadata.annotations.apply(check)


@pulumi.runtime.test
def test_config_hash_annotation_present_with_config_hash_inputs():
    """config_hash_inputs must produce a config-hash annotation."""
    cfg = _base_config(
        application_name="myapp", config_hash_inputs={"secret-version": "1"}
    )
    app = OLApplicationK8s(cfg)

    def check(annotations):
        assert "ol.mit.edu/config-hash" in annotations
        assert len(annotations["ol.mit.edu/config-hash"]) == 64  # sha256 hex digest

    return app.application_deployment.spec.template.metadata.annotations.apply(check)


@pulumi.runtime.test
def test_config_hash_annotation_changes_with_input():
    """Changing a config_hash_inputs value must change the resulting hash."""
    app_a = OLApplicationK8s(
        _base_config(
            application_name="myapp-a", config_hash_inputs={"secret-version": "1"}
        )
    )
    app_b = OLApplicationK8s(
        _base_config(
            application_name="myapp-b", config_hash_inputs={"secret-version": "2"}
        )
    )

    def check(hashes):
        assert hashes[0] != hashes[1]

    return pulumi.Output.all(
        app_a.application_deployment.spec.template.metadata.annotations.apply(
            lambda a: a["ol.mit.edu/config-hash"]
        ),
        app_b.application_deployment.spec.template.metadata.annotations.apply(
            lambda a: a["ol.mit.edu/config-hash"]
        ),
    ).apply(check)


# ─── validate_no_duplicate_metrics_port ────────────────────────────────────────
# Gap 1: extra_container_ports conflicts


def test_extra_container_ports_named_metrics_raises():
    """Clashes: extra_container_ports name='metrics' vs auto-added granian port."""
    with pytest.raises(ValidationError, match="port named 'metrics'"):
        _base_config(
            granian_config=GranianConfig(application_module="app.wsgi:application"),
            extra_container_ports=[
                kubernetes.core.v1.ContainerPortArgs(
                    name="metrics", container_port=9090
                )
            ],
        )


def test_extra_container_ports_same_number_raises():
    """Clashes: extra_container_ports with same port number, different name."""
    with pytest.raises(ValidationError, match="container_port=9090"):
        _base_config(
            granian_config=GranianConfig(application_module="app.wsgi:application"),
            extra_container_ports=[
                kubernetes.core.v1.ContainerPortArgs(
                    name="prometheus", container_port=9090
                )
            ],
        )


def test_extra_container_ports_different_port_ok():
    """extra_container_ports with a different port number is fine."""
    cfg = _base_config(
        granian_config=GranianConfig(application_module="app.wsgi:application"),
        extra_container_ports=[
            kubernetes.core.v1.ContainerPortArgs(name="debug", container_port=5678)
        ],
    )
    assert len(cfg.extra_container_ports) == 1


def test_extra_container_ports_no_granian_ok():
    """extra_container_ports with any port is fine when granian_config is None."""
    cfg = _base_config(
        granian_config=None,
        extra_container_ports=[
            kubernetes.core.v1.ContainerPortArgs(name="metrics", container_port=9090)
        ],
    )
    assert len(cfg.extra_container_ports) == 1


def test_extra_container_ports_metrics_disabled_ok():
    """extra_container_ports with name='metrics' is fine when enable_metrics=False."""
    cfg = _base_config(
        granian_config=GranianConfig(
            application_module="app.wsgi:application", enable_metrics=False
        ),
        extra_container_ports=[
            kubernetes.core.v1.ContainerPortArgs(name="metrics", container_port=9090)
        ],
    )
    assert len(cfg.extra_container_ports) == 1


# Gap 2: extra_sidecar_containers conflicts


def test_sidecar_with_metrics_name_raises():
    """Clashes: sidecar port named 'metrics' duplicates the granian metrics port."""
    sidecar_with_metrics = kubernetes.core.v1.ContainerArgs(
        name="vector",
        image="timberio/vector:latest-alpine",
        ports=[
            kubernetes.core.v1.ContainerPortArgs(name="metrics", container_port=9090)
        ],
    )
    with pytest.raises(ValidationError, match="port named 'metrics'"):
        _base_config(
            granian_config=GranianConfig(application_module="app.wsgi:application"),
            extra_sidecar_containers=[sidecar_with_metrics],
        )


def test_sidecar_with_same_port_number_raises():
    """Clashes: sidecar container_port==metrics_port duplicates port across the pod."""
    sidecar_with_9090 = kubernetes.core.v1.ContainerArgs(
        name="exporter",
        image="prom/node-exporter:latest",
        ports=[
            kubernetes.core.v1.ContainerPortArgs(
                name="prom-metrics", container_port=9090
            )
        ],
    )
    with pytest.raises(ValidationError, match="container_port=9090"):
        _base_config(
            granian_config=GranianConfig(application_module="app.wsgi:application"),
            extra_sidecar_containers=[sidecar_with_9090],
        )


def test_sidecar_with_different_port_ok():
    """A sidecar with a different port number is fine."""
    sidecar = kubernetes.core.v1.ContainerArgs(
        name="vector",
        image="timberio/vector:latest-alpine",
        ports=[
            kubernetes.core.v1.ContainerPortArgs(name="vector-api", container_port=8686)
        ],
    )
    cfg = _base_config(
        granian_config=GranianConfig(application_module="app.wsgi:application"),
        extra_sidecar_containers=[sidecar],
    )
    assert len(cfg.extra_sidecar_containers) == 1


def test_sidecar_without_ports_ok():
    """The edxapp vector sidecar (no ports declared) must not trigger validation."""
    vector_sidecar = kubernetes.core.v1.ContainerArgs(
        name="vector",
        image="timberio/vector:0.34.1-alpine",
    )
    cfg = _base_config(
        granian_config=GranianConfig(
            application_module="lms.wsgi:application", port=8000
        ),
        extra_sidecar_containers=[vector_sidecar],
    )
    assert len(cfg.extra_sidecar_containers) == 1


# Gap 3: application_port == metrics_port


def test_application_port_equals_metrics_port_raises():
    """Clashes: application_port==metrics_port causes duplicate port numbers.

    Both ports land on the main container.
    """
    with pytest.raises(ValidationError, match="application_port=9090"):
        _base_config(
            granian_config=GranianConfig(
                application_module="app.wsgi:application", metrics_port=9090
            ),
            application_port=9090,
        )


def test_application_port_differs_from_metrics_port_ok():
    """application_port different from metrics_port is fine."""
    cfg = _base_config(
        granian_config=GranianConfig(
            application_module="app.wsgi:application", port=8000, metrics_port=9090
        ),
        application_port=8000,
    )
    assert cfg.application_port == 8000


def test_application_port_none_ok():
    """application_port=None never triggers the application_port==metrics_port check."""
    cfg = _base_config(
        granian_config=GranianConfig(
            application_module="app.wsgi:application", metrics_port=9090
        ),
        application_port=None,
    )
    assert cfg.application_port is None


# ─── Application port alignment ───────────────────────────────────────────────
#
# The Service port, the exported application_lb_service_port, the container
# port and the default probe ports all have to agree. They are computed in
# four different places, and when they disagree the symptom is a 502 on every
# request with nothing in the Pulumi diff to point at it -- the route resource
# does not change at all. Hence asserting on all four together.


# Under Pulumi mocks the resource inputs come back keyed by the Python argument
# names (liveness_probe, container_port) rather than the camelCase Kubernetes
# wire format, so these use snake_case throughout. Getting this wrong makes the
# "probe is absent" assertions below silently vacuous.
_PROBE_KEYS = ("liveness_probe", "readiness_probe", "startup_probe")


def _probe_ports(container) -> set[int]:
    """Ports the probes target, whichever action kind each one uses.

    Liveness is a tcp_socket action and the other two are http_get, so this
    reads whichever of the two the probe actually carries.
    """
    ports = set()
    for key in _PROBE_KEYS:
        action = container[key].get("http_get") or container[key]["tcp_socket"]
        ports.add(action["port"])
    return ports


def _app_container(containers, application_name="myapp"):
    return next(c for c in containers if c["name"] == f"{application_name}-app")


def test_default_probe_configs_follow_port():
    """The generated probes all target the port they were built for."""
    probes = default_probe_configs(9999)
    assert set(probes) == {"liveness_probe", "readiness_probe", "startup_probe"}
    assert probes["liveness_probe"].tcp_socket.port == 9999
    assert probes["readiness_probe"].http_get.port == 9999
    assert probes["startup_probe"].http_get.port == 9999


def test_default_probe_configs_paths_unchanged():
    """django-health-check endpoints, for the two probes that still speak HTTP."""
    probes = default_probe_configs(DEFAULT_WSGI_PORT)
    assert probes["readiness_probe"].http_get.path == "/health/readiness/"
    assert probes["startup_probe"].http_get.path == "/health/startup/"


def test_liveness_is_tcp_while_readiness_stays_http():
    """The probe split from granian discussion #663.

    An HTTP liveness request is served by the same bounded pool of Granian
    blocking threads as user traffic, so a merely-saturated pod fails liveness
    and is restarted -- shedding capacity from a service that is already
    overloaded. A TCP connect is answered by the listener instead, so it
    reports "the process is gone" rather than "the process is busy". Readiness
    stays on HTTP so a wedged pod is still pulled from the Service endpoints.
    """
    probes = default_probe_configs(DEFAULT_NGINX_PORT)
    assert probes["liveness_probe"].tcp_socket is not None
    assert probes["liveness_probe"].http_get is None
    assert probes["readiness_probe"].http_get is not None
    assert probes["readiness_probe"].tcp_socket is None


def test_readiness_failure_budget_tolerates_connection_contention():
    """Readiness shares Granian's connection budget with user traffic.

    A tight budget turns transient contact with the ``--backpressure`` ceiling
    into an empty EndpointSlice, because the cause is correlated across every
    replica. 6 failures at a 15s period is ~90s of sustained failure before a
    pod is evicted. See default_probe_configs and the xpro outage of 2026-08-31.
    """
    readiness = default_probe_configs(DEFAULT_WSGI_PORT)["readiness_probe"]
    assert readiness.period_seconds == 15
    assert readiness.failure_threshold == 6
    assert readiness.timeout_seconds == 5


@pulumi.runtime.test
def test_ports_align_without_nginx_sidecar():
    """No sidecar: container, probes and Service all land on DEFAULT_WSGI_PORT."""
    app = OLApplicationK8s(_base_config(application_name="noproxy"))
    assert app.application_lb_service_port == DEFAULT_WSGI_PORT

    def check(args):
        containers, service_ports = args
        container = _app_container(containers, "noproxy")
        assert container["ports"][0]["container_port"] == DEFAULT_WSGI_PORT
        assert _probe_ports(container) == {DEFAULT_WSGI_PORT}
        assert service_ports[0]["port"] == DEFAULT_WSGI_PORT
        assert service_ports[0]["target_port"] == DEFAULT_WSGI_PORT

    return pulumi.Output.all(
        app.application_deployment.spec.template.spec.containers,
        app.application_service.spec.ports,
    ).apply(check)


@pulumi.runtime.test
def test_ports_align_with_nginx_sidecar():
    """Sidecar on: the app container and probes stay on the nginx port.

    The regression guard for the six apps that still have a sidecar -- the
    probe-config refactor must not move them off 8071.
    """
    project_root = Path(tempfile.mkdtemp())
    (project_root / "files").mkdir()
    (project_root / "files" / "web.conf").write_text("server { listen 8071; }\n")

    app = OLApplicationK8s(
        _base_config(
            application_name="sidecarapp",
            project_root=project_root,
            import_nginx_config=True,
        )
    )
    assert app.application_lb_service_port == DEFAULT_NGINX_PORT

    def check(args):
        containers, service_ports = args
        container = _app_container(containers, "sidecarapp")
        assert container["ports"][0]["container_port"] == DEFAULT_NGINX_PORT
        assert _probe_ports(container) == {DEFAULT_NGINX_PORT}
        assert service_ports[0]["port"] == DEFAULT_NGINX_PORT

    return pulumi.Output.all(
        app.application_deployment.spec.template.spec.containers,
        app.application_service.spec.ports,
    ).apply(check)


@pulumi.runtime.test
def test_ports_align_with_explicit_application_port():
    """An explicit application_port drags the Service and the probes with it."""
    app = OLApplicationK8s(
        _base_config(application_name="customport", application_port=8123)
    )
    assert app.application_lb_service_port == 8123

    def check(args):
        containers, service_ports = args
        container = _app_container(containers, "customport")
        assert container["ports"][0]["container_port"] == 8123
        assert _probe_ports(container) == {8123}
        assert service_ports[0]["port"] == 8123

    return pulumi.Output.all(
        app.application_deployment.spec.template.spec.containers,
        app.application_service.spec.ports,
    ).apply(check)


@pulumi.runtime.test
def test_explicit_probe_configs_are_not_overridden():
    """A caller that supplies probes owns the port it names."""
    app = OLApplicationK8s(
        _base_config(
            application_name="ownprobes",
            probe_configs={
                "liveness_probe": kubernetes.core.v1.ProbeArgs(
                    http_get=kubernetes.core.v1.HTTPGetActionArgs(
                        path="/custom/", port=7777
                    )
                )
            },
        )
    )

    def check(containers):
        container = _app_container(containers, "ownprobes")
        assert container["liveness_probe"]["http_get"]["port"] == 7777
        assert container["liveness_probe"]["http_get"]["path"] == "/custom/"
        assert "readiness_probe" not in container
        assert "startup_probe" not in container

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_empty_probe_configs_disables_probes():
    """An explicit empty mapping means no probes, not 'give me the defaults'."""
    app = OLApplicationK8s(_base_config(application_name="noprobes", probe_configs={}))

    def check(containers):
        container = _app_container(containers, "noprobes")
        # _PROBE_KEYS is the same tuple the alignment tests above index with, so
        # a wrong spelling fails there rather than making this pass vacuously.
        assert not any(key in container for key in _PROBE_KEYS)

    return app.application_deployment.spec.template.spec.containers.apply(check)


# ─── container_security_context ───────────────────────────────────────────────

_HARDENED_CONTAINER_CONTEXT = kubernetes.core.v1.SecurityContextArgs(
    allow_privilege_escalation=False,
    read_only_root_filesystem=True,
    capabilities=kubernetes.core.v1.CapabilitiesArgs(drop=["ALL"]),
)


@pulumi.runtime.test
def test_container_security_context_absent_by_default():
    """Unset means no securityContext key at all, not an empty block."""
    app = OLApplicationK8s(_base_config(application_name="nocontext"))

    def check(containers):
        assert "security_context" not in _app_container(containers, "nocontext")

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_container_security_context_applied_to_app_container():
    app = OLApplicationK8s(
        _base_config(
            application_name="hardened",
            container_security_context=_HARDENED_CONTAINER_CONTEXT,
        )
    )

    def check(containers):
        context = _app_container(containers, "hardened")["security_context"]
        assert context["read_only_root_filesystem"] is True
        assert context["allow_privilege_escalation"] is False
        assert context["capabilities"]["drop"] == ["ALL"]

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_container_security_context_skips_nginx_sidecar():
    """Nginx needs a writable /var/cache/nginx, so it keeps the image's own context."""
    project_root = Path(tempfile.mkdtemp())
    (project_root / "files").mkdir()
    (project_root / "files" / "web.conf").write_text("server { listen 8071; }\n")

    app = OLApplicationK8s(
        _base_config(
            application_name="withnginx",
            project_root=project_root,
            import_nginx_config=True,
            container_security_context=_HARDENED_CONTAINER_CONTEXT,
        )
    )

    def check(containers):
        nginx = next(c for c in containers if c["name"] == "nginx")
        assert "security_context" not in nginx
        assert "security_context" in _app_container(containers, "withnginx")

    return app.application_deployment.spec.template.spec.containers.apply(check)


# ─── webapp preStop sleep ─────────────────────────────────────────────────────


@pulumi.runtime.test
def test_prestop_sleep_on_app_and_nginx_with_extended_grace_period():
    """Every container that accepts traffic sleeps, and the drain budget stays 30s."""
    project_root = Path(tempfile.mkdtemp())
    (project_root / "files").mkdir()
    (project_root / "files" / "web.conf").write_text("server { listen 8071; }\n")

    app = OLApplicationK8s(
        _base_config(
            application_name="prestop",
            project_root=project_root,
            import_nginx_config=True,
        )
    )

    def check(pod_spec):
        containers = pod_spec["containers"]
        nginx = next(c for c in containers if c["name"] == "nginx")
        for container in (nginx, _app_container(containers, "prestop")):
            assert container["lifecycle"]["pre_stop"]["sleep"]["seconds"] == 10
        assert pod_spec["termination_grace_period_seconds"] == 40

    return app.application_deployment.spec.template.spec.apply(check)


@pulumi.runtime.test
def test_prestop_sleep_on_sidecars_unless_they_set_their_own_lifecycle():
    """A log shipper must not stop while the app is still serving and writing logs."""
    own_lifecycle = kubernetes.core.v1.LifecycleArgs(
        pre_stop=kubernetes.core.v1.LifecycleHandlerArgs(
            sleep=kubernetes.core.v1.SleepActionArgs(seconds=25)
        )
    )
    app = OLApplicationK8s(
        _base_config(
            application_name="sidecars",
            extra_sidecar_containers=[
                kubernetes.core.v1.ContainerArgs(name="vector", image="vector:1"),
                kubernetes.core.v1.ContainerArgs(
                    name="custom", image="custom:1", lifecycle=own_lifecycle
                ),
            ],
        )
    )

    def check(containers):
        by_name = {c["name"]: c for c in containers}
        assert by_name["vector"]["image"] == "vector:1"
        assert by_name["vector"]["lifecycle"]["pre_stop"]["sleep"]["seconds"] == 10
        assert by_name["custom"]["lifecycle"]["pre_stop"]["sleep"]["seconds"] == 25

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_prestop_sleep_does_not_reach_celery_worker_pods():
    app = OLApplicationK8s(
        _base_config(
            application_name="prestopcelery",
            extra_sidecar_containers=[
                kubernetes.core.v1.ContainerArgs(name="vector", image="vector:1")
            ],
            celery_worker_configs=[
                OLApplicationK8sCeleryWorkerConfig(
                    application_name="prestopcelery",
                    worker_name="default",
                )
            ],
        )
    )

    def check(pod_spec):
        assert "termination_grace_period_seconds" not in pod_spec
        assert not any("lifecycle" in c for c in pod_spec["containers"])

    return app.celery_deployments[0].spec.template.spec.apply(check)


@pulumi.runtime.test
def test_prestop_sleep_zero_disables_hook_and_keeps_default_grace_period():
    app = OLApplicationK8s(
        _base_config(application_name="noprestop", webapp_prestop_sleep_seconds=0)
    )

    def check(pod_spec):
        assert "lifecycle" not in _app_container(pod_spec["containers"], "noprestop")
        assert "termination_grace_period_seconds" not in pod_spec

    return app.application_deployment.spec.template.spec.apply(check)


@pulumi.runtime.test
def test_container_security_context_applied_to_celery_worker():
    app = OLApplicationK8s(
        _base_config(
            application_name="hardenedcelery",
            container_security_context=_HARDENED_CONTAINER_CONTEXT,
            celery_worker_configs=[
                OLApplicationK8sCeleryWorkerConfig(
                    application_name="hardenedcelery",
                    worker_name="default",
                )
            ],
        )
    )

    def check(containers):
        worker = next(c for c in containers if c["name"] == "celery-worker")
        assert worker["security_context"]["read_only_root_filesystem"] is True

    return app.celery_deployments[0].spec.template.spec.containers.apply(check)


# ─── Granian webapp PodMonitor selector ───────────────────────────────────────


@pulumi.runtime.test
def test_pod_monitor_selector_excludes_security_group_labels():
    """The PodMonitor must not select on either pod-security-group label.

    Prometheus SD flattens a label name by replacing every non-alphanumeric
    character with ``_``, so ``ol.mit.edu/pod-security-group`` and
    ``ol.mit.edu/pod_security_group`` collapse to the same meta-label. Selecting
    on both emits two ``keep`` rules against that one meta-label demanding
    different values, the scrape pool resolves to zero targets, and the app goes
    silently unmonitored -- no ``up`` series and no error. mitxonline lost every
    granian_* metric this way.
    """
    app = OLApplicationK8s(
        _base_config(
            application_name="monitored",
            k8s_global_labels={
                "ol.mit.edu/application": "monitored",
                "ol.mit.edu/environment": "qa",
                "ol.mit.edu/pod_security_group": "monitored",
            },
            granian_config=GranianConfig(
                application_module="monitored.wsgi:application",
                enable_metrics=True,
            ),
        )
    )

    def check(spec):
        match_labels = spec["selector"]["matchLabels"]
        assert "ol.mit.edu/pod-security-group" not in match_labels
        assert "ol.mit.edu/pod_security_group" not in match_labels
        assert match_labels == {
            "ol.mit.edu/application": "monitored",
            "ol.mit.edu/component": "webapp",
        }

    return app.webapp_pod_monitor.spec.apply(check)


# ─── command_prefix ────────────────────────────────────────────────────────────


@pulumi.runtime.test
def test_command_prefix_absent_by_default_for_granian_app():
    """Without command_prefix the Granian command starts with 'granian'."""
    app = OLApplicationK8s(
        _base_config(
            application_name="unprefixed",
            granian_config=GranianConfig(application_module="myapp.wsgi:application"),
        )
    )

    def check(containers):
        container = _app_container(containers, "unprefixed")
        assert container["command"] == ["granian"]

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_command_prefix_prepended_for_granian_app():
    """command_prefix is prepended to the granian command."""
    app = OLApplicationK8s(
        _base_config(
            application_name="otel-granian",
            granian_config=GranianConfig(application_module="myapp.wsgi:application"),
            command_prefix=["opentelemetry-instrument"],
        )
    )

    def check(containers):
        container = _app_container(containers, "otel-granian")
        assert container["command"][0] == "opentelemetry-instrument"
        assert container["command"][1] == "granian"

    return app.application_deployment.spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_command_prefix_prepended_for_explicit_command():
    """command_prefix is prepended to an explicit application_cmd_array."""
    app = OLApplicationK8s(
        _base_config(
            application_name="otel-explicit",
            application_cmd_array=["celery"],
            application_arg_array=["worker"],
            command_prefix=["opentelemetry-instrument"],
        )
    )

    def check(containers):
        container = _app_container(containers, "otel-explicit")
        assert container["command"] == ["opentelemetry-instrument", "celery"]

    return app.application_deployment.spec.template.spec.containers.apply(check)


# ─── celery --max-memory-per-child ────────────────────────────────────────────


def _celery_worker_config(**overrides) -> OLApplicationK8sCeleryWorkerConfig:
    defaults: dict[str, Any] = {
        "application_name": "memcapped",
        "worker_name": "default",
    }
    defaults.update(overrides)
    return OLApplicationK8sCeleryWorkerConfig(**defaults)


@pulumi.runtime.test
def test_max_memory_per_child_omitted_by_default():
    """Existing OLApplicationK8s consumers must be unaffected.

    The flag changes when celery retires a pool child, so it has to stay opt-in
    rather than arriving with a default that silently reshapes every other
    application's worker recycling behaviour.
    """
    app = OLApplicationK8s(
        _base_config(
            application_name="memcapped",
            celery_worker_configs=[_celery_worker_config()],
        )
    )

    def check(containers):
        worker = next(c for c in containers if c["name"] == "celery-worker")
        assert "--max-memory-per-child" not in worker["command"]
        # the sibling recycle trigger stays unconditional
        assert "--max-tasks-per-child" in worker["command"]

    return app.celery_deployments[0].spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_max_memory_per_child_emitted_as_flag_and_value():
    app = OLApplicationK8s(
        _base_config(
            application_name="memcapped",
            celery_worker_configs=[
                _celery_worker_config(max_memory_per_child_kib=655360)
            ],
        )
    )

    def check(containers):
        command = next(c for c in containers if c["name"] == "celery-worker")["command"]
        # celery takes the value as a separate argv entry, not --flag=value
        assert command[command.index("--max-memory-per-child") + 1] == "655360"

    return app.celery_deployments[0].spec.template.spec.containers.apply(check)


@pulumi.runtime.test
def test_celery_worker_awaits_rollout_by_default():
    """Other applications' deploys must keep failing on a broken worker rollout."""
    app = OLApplicationK8s(
        _base_config(
            application_name="memcapped",
            celery_worker_configs=[_celery_worker_config()],
        )
    )

    def check(annotations):
        assert "pulumi.com/skipAwait" not in (annotations or {})

    return app.celery_deployments[0].metadata.annotations.apply(check)


@pulumi.runtime.test
def test_celery_worker_skip_rollout_await_sets_annotation():
    """The annotation goes on the Deployment metadata of only the opted-in worker.

    It must not land on the pod template, or setting the flag would roll the pods.
    """
    app = OLApplicationK8s(
        _base_config(
            application_name="memcapped",
            celery_worker_configs=[
                _celery_worker_config(worker_name="awaited"),
                _celery_worker_config(worker_name="skipped", skip_rollout_await=True),
            ],
        )
    )

    def check(args):
        awaited, skipped, skipped_pod = args
        # The flag is per worker, not per application.
        assert "pulumi.com/skipAwait" not in (awaited or {})
        assert skipped["pulumi.com/skipAwait"] == "true"
        assert "pulumi.com/skipAwait" not in (skipped_pod or {})

    return pulumi.Output.all(
        app.celery_deployments[0].metadata.annotations,
        app.celery_deployments[1].metadata.annotations,
        app.celery_deployments[1].spec.template.metadata.annotations,
    ).apply(check)


def test_max_memory_per_child_rejects_non_positive():
    with pytest.raises(ValidationError):
        _celery_worker_config(max_memory_per_child_kib=0)


@pulumi.runtime.test
def test_celery_worker_disables_gossip_but_keeps_events():
    """Gossip must stay off, and task events must stay on.

    Every worker that starts with gossip enabled declares a celeryev.<uuid>
    queue, and kombu's Redis transport never reclaims it: Channel.close()
    deletes only queues in _fanout_queues, which _queue_bind populates for
    fanout exchanges, and celery declares celeryev as a topic exchange. The
    orphan keeps receiving every event forever. 4,112 of them held 64.7 GiB on
    edxapp-redis-mitxonline-production on 2026-09-21.

    -E is asserted alongside it because the two are easy to conflate: gossip is
    the worker-side *consumer* of events, while -E is the *emitter* that leek
    reads. Dropping -E to stop the leak would blind monitoring instead.
    """
    app = OLApplicationK8s(
        _base_config(
            application_name="memcapped",
            celery_worker_configs=[_celery_worker_config()],
        )
    )

    def check(containers):
        command = next(c for c in containers if c["name"] == "celery-worker")["command"]
        assert "--without-gossip" in command
        assert "-E" in command

    return app.celery_deployments[0].spec.template.spec.containers.apply(check)
